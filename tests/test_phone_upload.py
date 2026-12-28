"""Queueing local files is safe to retry independently of processing."""
import asyncio
import hashlib
import io
import json
import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest
from fastapi import HTTPException, UploadFile
from sqlalchemy import select

from app import api, core, montage, phone_upload, pipeline
from app.db import SessionLocal
from app.models import Channel, Event, Item, Member, Profile
from tests.conftest import headers
from tests.test_montage_regression import ffmpeg
from tests.test_video_links import setup_route

KEY = "fe10" * 8


def prepare(client, db, *, max_duration=0):
    ch = setup_route(db)
    ch.max_duration = max_duration
    db.commit()
    url = f"/api/app/channels/{ch.id}/upload"
    data = client.get(url, headers=headers()).json()
    assert data["max_mb"] == api.MAX_UPLOAD_MB and data["max_duration"] == max_duration
    assert data["route"]["targets"][0]["confirm"]
    return ch, url, {"route": json.dumps(data["route"]), "upload_id": KEY}


def upload(client, url, form, content=b"abc", *, uid=111):
    return client.post(url, headers=headers(uid), files={"file": ("Тест.mp4", content, "video/mp4")},
                       data=form)


def no_media():
    for folder in ("incoming", "raw"):
        assert not any(p.is_file() for p in core.media_dir(folder).rglob("*"))


def fake_media(_path):
    return montage.Media(160, 90, 2, False)


@ffmpeg
def test_phone_video_to_approval_and_retry_after_schedule_change(client, db, monkeypatch, tmp_path):
    ch, url, form = prepare(client, db, max_duration=10)
    original = tmp_path / "short.mp4"
    montage.run(["-f", "lavfi", "-i", "testsrc2=size=160x90:rate=30:duration=1.5", str(original)])
    body = original.read_bytes()
    response = upload(client, url, form, body)
    assert response.status_code == 200
    row = response.json()
    assert row["created"] and row["title"] == "Тест" and row["duration"] == pytest.approx(1.5)
    item = db.get(Item, row["id"])
    assert re.fullmatch(r"m\d{39}", item.source_vid)
    assert Path(item.raw_path).read_bytes() == body
    assert item.source_sha256 == hashlib.sha256(body).hexdigest()

    monkeypatch.setattr(montage, "VW", 90)
    monkeypatch.setattr(montage, "VH", 160)
    clip, = pipeline.process_item(db, item)
    assert clip.item_id == item.id and item.status == "done"
    post, = client.get("/api/app/posts", headers=headers()).json()
    assert post["status"] == "approval" and post["clip_id"] == clip.id
    ch.max_duration = 1
    db.commit()
    again = upload(client, url, {**form, "upload_id": KEY.upper(), "title": "Ignored"}, body).json()
    assert not again["created"] and again["id"] == item.id and again["status"] == "done"
    assert db.query(Item).count() == 1 and again["title"] == "Тест"
    assert len(list(core.media_dir("raw", str(ch.id)).iterdir())) == 1
    assert not list(core.media_dir("incoming").iterdir())


@pytest.mark.parametrize("different", [False, True])
def test_parallel_retry_saves_one_source_and_never_overwrites(client, db, monkeypatch, different):
    ch, url, form = prepare(client, db)
    gate = Barrier(2)

    def simultaneous(path):
        gate.wait(timeout=10)
        return fake_media(path)

    monkeypatch.setattr(montage, "probe", simultaneous)
    bodies = [b"1" * 1048583, b"2" * 1048583 if different else b"1" * 1048583]
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(lambda data: upload(client, url, form, data), bodies))
    winner, = [i for i, r in enumerate(responses) if r.json().get("created")]
    other = responses[1 - winner]
    if different:
        assert other.status_code == 409 and other.json()["detail"] == "upload_conflict"
    else:
        assert other.status_code == 200 and other.json() == {**responses[winner].json(), "created": False}
    item, = db.scalars(select(Item)).all()
    assert item.source_sha256 == hashlib.sha256(bodies[winner]).hexdigest()
    assert Path(item.raw_path).read_bytes() == bodies[winner]
    assert len(list(core.media_dir("raw", str(ch.id)).iterdir())) == 1
    assert not list(core.media_dir("incoming").iterdir())
    assert db.query(Event).filter(Event.channel_id == ch.id).count() == 1


@pytest.mark.parametrize("change, status, detail", [
    ("schedule", 409, "route"), ("targets", 409, "targets"), ("delete", 404, ""),
    ("revoke", 403, ""), ("profile", 404, ""), ("recipient", 404, ""),
])
def test_changes_while_probing_cancel_the_upload(client, db, monkeypatch, change, status, detail):
    ch, url, form = prepare(client, db)
    other = Profile(name="Private")
    db.add_all([other, Member(tg_id=42, role="editor", profiles=[ch.profile_id])])
    db.commit()
    cid = ch.id

    def change_settings(path):
        with SessionLocal() as session:
            channel = session.get(Channel, cid)
            if change == "schedule":
                channel.schedule = {"per_day": 9}
            elif change == "targets":
                channel.targets = []
            elif change == "delete":
                session.delete(channel)
            elif change == "revoke":
                session.delete(session.get(Member, 42))
            elif change == "profile":
                session.get(Member, 42).profiles = [other.id]
            else:
                channel.targets[0].profile_id = other.id
            session.commit()
        return fake_media(path)

    monkeypatch.setattr(montage, "probe", change_settings)
    response = upload(client, url, form, uid=42)
    assert response.status_code == status, response.text
    if detail:
        assert response.json()["detail"] == detail
    assert not db.scalar(select(Item))
    no_media()


def test_upload_input_and_old_clients(client, db, monkeypatch):
    ch, url, form = prepare(client, db, max_duration=1)
    monkeypatch.setattr(montage, "probe", fake_media)
    assert upload(client, url, form).json()["detail"] == "duration"
    assert upload(client, url, {"upload_id": ""}).status_code == 422
    assert upload(client, url, {"upload_id": "", "route": ""}).status_code == 422
    for bad in ("", "abc", "f" * 31, "x" * 32):
        bad_id = upload(client, url, {**form, "upload_id": bad})
        assert bad_id.status_code == 422 and bad_id.json()["detail"] == "upload_id"
    for bad in ("", "null", "}", "[]", '{"channel":99999}'):
        assert upload(client, url, {**form, "route": bad}).json()["detail"] == "route"
    with monkeypatch.context() as m:
        m.setattr(api, "MAX_UPLOAD_MB", 1)
        too_big = upload(client, url, form, b"x" * 1048577)
        assert too_big.status_code == 413 and too_big.json()["detail"] == "too_large"
    no_media()
    assert not db.scalar(select(Item))
    # Mobile apps predating the queue still submit just the title and file.
    old = upload(client, url, {"title": "Old client"}).json()
    assert "created" not in old and old["title"] == "Old client"
    assert old["channel_id"] == ch.id


def test_lost_response_receipt_is_scoped_to_editor_and_channel(client, db, monkeypatch):
    ch, url, form = prepare(client, db)
    other = setup_route(db)
    hidden = Profile(name="Hidden")
    db.add(hidden)
    db.flush()
    db.add_all([Member(tg_id=41, role="viewer"), Member(tg_id=42, role="editor"),
                Member(tg_id=43, role="editor", profiles=[hidden.id])])
    db.commit()
    monkeypatch.setattr(montage, "probe", fake_media)
    endpoint = f"{url}/{KEY}"
    assert client.get(endpoint, headers=headers()).json() == {"item": None}
    assert client.get(f"{url}/xyz", headers=headers()).status_code == 422
    accepted = upload(client, url, form).json()
    response = client.get(endpoint, headers=headers()).json()
    assert response["item"]["id"] == accepted["id"]
    assert not {"source_vid", "source_sha256", "raw_path"} & response["item"].keys()
    assert client.get(f"/api/app/channels/{other.id}/upload/{KEY}", headers=headers()).json() == {"item": None}
    assert client.get(endpoint, headers=headers(41)).status_code == 403
    assert client.get(endpoint, headers=headers(42)).json() == {"item": None}
    assert client.get(endpoint, headers=headers(43)).status_code == 404
    assert client.get(endpoint, headers={**headers(), "X-Profile": str(hidden.id)}).status_code == 404
    assert upload(client, url, form, b"changed").json()["detail"] == "upload_conflict"
    assert db.query(Item).count() == 1
    assert not list(core.media_dir("incoming").iterdir())
    # A receipt must not resurrect the source if storage retention has expired.
    item = db.get(Item, accepted["id"])
    Path(item.raw_path).unlink()
    item.status = "done"
    db.commit()
    assert client.get(endpoint, headers=headers()).json()["item"]["status"] == "done"
    assert upload(client, url, form).json()["created"] is False
    assert not list(core.media_dir("raw", str(ch.id)).iterdir())


def test_unreadable_video_does_not_leave_files(client, db):
    _, url, form = prepare(client, db)
    for invalid in (b"", b"broken video"):
        response = upload(client, url, form, invalid)
        assert response.status_code == 400 and response.json()["detail"] == "invalid_video"
    assert not db.scalar(select(Item))
    no_media()


@pytest.mark.parametrize("cancel", [False, True])
def test_partial_bytes_removed_on_disconnect_or_stream_limit(client, db, monkeypatch, cancel):
    ch, _, form = prepare(client, db)
    monkeypatch.setattr(api, "MAX_UPLOAD_MB", 1)
    file = UploadFile(io.BytesIO(b"unused"), filename="test.mp4")  # No declared size.
    user = {"id": 111, "_role": "owner"}
    chunk = b"x" * 1048576

    async def read(_limit):
        if not file.file.tell():
            file.file.seek(1)
            return chunk
        assert next(core.media_dir("incoming").iterdir()).stat().st_size == len(chunk)
        if cancel:
            raise asyncio.CancelledError()
        return b"x"

    monkeypatch.setattr(file, "read", read)
    with pytest.raises(asyncio.CancelledError if cancel else HTTPException) as failure:
        asyncio.run(phone_upload.save(db, user, ch.id, file, "", KEY, form["route"]))
    if not cancel:
        assert failure.value.status_code == 413 and failure.value.detail == "too_large"
    assert not db.scalar(select(Item))
    no_media()


@pytest.mark.parametrize("saved", [False, True])
def test_storage_cleanup_handles_lost_commit_result(client, db, monkeypatch, saved):
    ch, url, form = prepare(client, db)
    monkeypatch.setattr(montage, "probe", fake_media)
    commit = SessionLocal.class_.commit

    def fail_commit(session):
        if saved:
            commit(session)
        raise OSError("connection closed")

    with monkeypatch.context() as m:
        m.setattr(SessionLocal.class_, "commit", fail_commit)
        response = upload(client, url, form)
        assert response.status_code == 507 and response.json()["detail"] == "storage"
    if not saved:
        no_media()
    again = upload(client, url, form).json()
    assert again["created"] is not saved
    item, = db.scalars(select(Item)).all()
    assert item.id == again["id"] and Path(item.raw_path).read_bytes() == b"abc"
    assert len(list(core.media_dir("raw", str(ch.id)).iterdir())) == 1
    assert not list(core.media_dir("incoming").iterdir())
