"""A personal edit is a temporary download, independent of publishing and approval."""
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from pathlib import Path
from threading import Barrier

import pytest
from PIL import Image

from app import api, cut, edits, jobs, montage, pipeline
from app.models import Clip, ClipExport, Item, Member, Post, Profile, now
from tests.conftest import headers
from tests.test_montage_regression import _streams, ffmpeg
from tests.test_video_links import setup_route

LIST = "/api/app/edits"
EDITOR = 5012345678


@pytest.fixture
def clip(client, db, tmp_path):
    return queued_clip(db, tmp_path)


def queued_clip(db, tmp_path):
    ch = setup_route(db)
    db.add(Member(tg_id=EDITOR, role="editor", profiles=[ch.profile_id]))
    item = Item(channel_id=ch.id, source_vid="demo", status="done", title="Север")
    db.add(item)
    db.flush()
    video = tmp_path / "clip.mp4"
    video.write_bytes(b"source")
    clip = Clip(item_id=item.id, path=str(video), duration=2, size=video.stat().st_size)
    db.add(clip)
    db.flush()
    db.add(Post(clip_id=clip.id, channel_id=ch.id, account_id=ch.targets[0].id,
                status="scheduled", scheduled_at=now() + 3600, caption="Старая подпись"))
    db.commit()
    return clip


def path(clip):
    return f"/api/app/clips/{clip.id}/edit"


def plan(client, clip):
    src = client.get(path(clip), headers=headers(EDITOR)).json()
    return {"start_ms": 250, "end_ms": 1750, "cover_ms": 1500, "layout": "keep",
            "focus": 50, "mute": False, "stamp": src["stamp"]}


def submit(client, clip, **changes):
    body = {**plan(client, clip), **changes}
    res = client.post(path(clip), headers=headers(EDITOR), json=body)
    assert res.status_code == 202, res.text
    return res.json()


def detail(client, jid):
    res = client.get(f"{LIST}/{jid}", headers=headers(EDITOR))
    assert res.status_code == 200 and "no-store" in res.headers["cache-control"]
    return res.json()


def fake_render(src, work, **kwargs):
    assert src.read_bytes() == b"source"
    (work / "video.mp4").write_bytes(b"result")
    (work / "cover.jpg").write_bytes(b"cover")
    return {"width": 360, "height": 640, "duration": 1.5}


@ffmpeg
def test_real_export_playback_downloads_and_removal_leave_queue_untouched(client, clip, db, sent, tmp_path):
    src = Path(clip.path)
    montage.run(["-f", "lavfi", "-i", "color=blue:s=160x90:r=30:d=2",
                 "-f", "lavfi", "-i", "anullsrc=sample_rate=44100:d=2", *montage.FINAL, str(src)])
    original = src.read_bytes()
    post = db.query(Post).one()
    snapshot = {c.name: getattr(post, c.name) for c in Post.__table__.columns}
    settings = client.get(path(clip), headers=headers(EDITOR)).json()
    assert (settings["title"], settings["duration_ms"]) == ("Север", 2000)
    assert settings["min_ms"] == cut.MIN_MS and settings["max_ms"] == cut.MAX_MS
    assert client.get(settings["video"]).content == original
    queued = submit(client, clip)
    assert queued["status"] == "queued" and not queued["files"]
    jid = queued["id"]
    assert client.get(LIST, headers=headers(EDITOR)).json()["rows"][0]["id"] == jid
    assert client.get(api.sign("cutvideo", jid)).status_code == 404
    jobs.job_edits(db)
    ready = detail(client, jid)
    assert ready["status"] == "ready" and not ready["error"]
    assert ready["info"] == {"width": 160, "height": 90, "duration": pytest.approx(1.5, abs=.01)}
    assert submit(client, clip, focus=75)["id"] == jid  # focus is irrelevant to keep mode
    assert db.query(ClipExport).one().editor_id == EDITOR
    assert {f["kind"] for f in ready["files"]} == {"export", "cover"}
    for file in ready["files"]:
        url = file["url"]
        head = client.head(url)
        assert head.status_code == 200 and not head.content
        assert int(head.headers["content-length"]) == file["size"]
        assert file["name"] in head.headers["content-disposition"]
        assert head.headers["access-control-allow-origin"] == "https://web.telegram.org"
        full = client.get(url)
        assert full.status_code == 200 and len(full.content) == file["size"]
        part = client.get(url, headers={"Range": "bytes=10-49"})
        assert part.status_code == 206 and part.content == full.content[10:50]
        if file["kind"] == "cover":
            assert head.headers["content-type"] == "image/jpeg"
            with Image.open(BytesIO(full.content)) as im:
                assert im.format == "JPEG" and im.size == (160, 90)
                assert im.getpixel((40, 40))[2] > 200
        else:
            assert head.headers["content-type"] == "video/mp4"
            local = tmp_path / file["name"]
            local.write_bytes(full.content)
            streams = _streams(local)
            assert streams["video"]["codec_name"] == "h264" and streams["audio"]["codec_name"] == "aac"
            playback = client.get(ready["video"])
            assert playback.content == full.content and "content-disposition" not in playback.headers
            assert client.get(url.replace("/cutvideo/", "/cutcover/")).status_code == 403
    assert client.get(api.sign("cutvideo", jid, hours=-1)).status_code == 403
    assert client.delete(f"{LIST}/{jid}", headers=headers(EDITOR)).status_code == 200
    assert not edits._folder(jid).exists() and client.get(ready["video"]).status_code == 404
    assert client.get(f"{LIST}/{jid}", headers=headers(EDITOR)).status_code == 404
    db.refresh(post)
    assert {k: getattr(post, k) for k in snapshot} == snapshot
    assert src.read_bytes() == original and not sent
    assert db.query(Post).count() == db.query(Clip).count() == db.query(Item).count() == 1


def test_validation_and_stale_or_missing_source(client, clip, db):
    body = plan(client, clip)
    for changes in ({"end_ms": 200}, {"end_ms": 2051}, {"end_ms": 1249, "cover_ms": 500},
                    {"start_ms": 1035, "end_ms": 2035}, {"cover_ms": 1751}, {"start_ms": -1}, {"end_ms": "1500"}, {"layout": "invalid"},
                    {"focus": 101}, {"mute": "false"}, {"stamp": ""}, {"extra": 1}):
        res = client.post(path(clip), json={**body, **changes}, headers=headers(EDITOR))
        assert res.status_code == 422, changes
    clip.duration = 300
    db.commit()
    assert client.post(path(clip), headers=headers(EDITOR), json={**body, "end_ms": 180251}).status_code == 422
    src = Path(clip.path)
    src.write_bytes(b"replaced source")
    assert client.post(path(clip), json=body, headers=headers(EDITOR)).status_code == 409
    src.unlink()
    assert client.get(path(clip), headers=headers(EDITOR)).status_code == 410
    assert client.post(path(clip), json=body, headers=headers(EDITOR)).status_code == 410
    assert db.query(ClipExport).count() == 0


def test_short_clip_and_inclusive_cover_at_exclusive_end(client, clip, db):
    clip.duration = .6
    db.commit()
    assert submit(client, clip, start_ms=0, end_ms=600, cover_ms=600)["status"] == "queued"


def test_simultaneous_submission_and_per_clip_limit(client, clip, db, monkeypatch):
    body = plan(client, clip)
    gate = Barrier(2, timeout=10)
    original = edits._clip

    def meet(*args, **kwargs):
        gate.wait()
        return original(*args, **kwargs)

    def send(_):
        return client.post(path(clip), json=body, headers=headers(EDITOR))

    with monkeypatch.context() as patch:
        patch.setattr(edits, "_clip", meet)
        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = pool.map(send, range(2))
    assert first.status_code == second.status_code == 202
    assert first.json()["id"] == second.json()["id"] and db.query(ClipExport).count() == 1
    submit(client, clip, layout="fill", focus=25)
    submit(client, clip, layout="fill", focus=75)
    assert client.post(path(clip), json={**body, "mute": True}, headers=headers(EDITOR)).status_code == 429
    assert submit(client, clip)["id"] == first.json()["id"]


def test_editor_ownership_profile_boundaries_and_revoked_access(client, clip, db, monkeypatch):
    other = Profile(name="Другая студия")
    db.add(other)
    db.flush()
    db.add_all([Member(tg_id=203, role="viewer"), Member(tg_id=204, role="editor", profiles=[other.id])])
    db.commit()
    body = plan(client, clip)
    jid = submit(client, clip)["id"]
    for h, expected in (({}, 401), (headers(203), 403), (headers(204), 404),
                        ({**headers(), "X-Profile": str(other.id)}, 404)):
        assert client.get(path(clip), headers=h).status_code == expected
        assert client.post(path(clip), headers=h, json=body).status_code == expected
    assert client.get(LIST, headers=headers(203)).status_code == 403
    assert client.get(LIST, headers=headers()).json()["rows"] == []
    assert client.get(f"{LIST}/{jid}", headers=headers()).status_code == 404
    assert client.delete(f"{LIST}/{jid}", headers=headers()).status_code == 404
    monkeypatch.setattr(cut, "render", fake_render)
    jobs.job_edits(db)
    ready = detail(client, jid)
    link = ready["files"][0]["url"]
    assert client.get(link).content == b"result"
    member = db.get(Member, EDITOR)
    member.profiles = [other.id]
    db.commit()
    assert client.get(LIST, headers=headers(EDITOR)).json()["rows"] == []
    assert client.get(f"{LIST}/{jid}", headers=headers(EDITOR)).status_code == 404
    assert client.get(link).status_code == client.head(ready["video"]).status_code == 404


@pytest.mark.parametrize("change", ["access", "missing", "render", "storage"])
def test_failure_leaves_no_files_and_can_retry(client, clip, db, monkeypatch, change):
    jid = submit(client, clip)["id"]
    calls = []

    def interrupted(src, work, **kwargs):
        calls.append(src)
        (work / "video.mp4").write_bytes(b"partial")
        if change == "storage":
            raise OSError("disk full")
        raise cut.CutError("render")

    monkeypatch.setattr(cut, "render", interrupted)
    member = db.get(Member, EDITOR)
    if change == "access":
        member.role = "viewer"
        db.commit()
    if change == "missing":
        Path(clip.path).write_bytes(b"replaced source")
    jobs.job_edits(db)
    if change == "access":
        member.role = "editor"
        db.commit()
    failed = detail(client, jid)
    assert failed["status"] == "failed" and failed["error"] == change and not failed["files"]
    assert bool(calls) == (change in ("storage", "render"))
    assert not edits._folder(jid).exists()
    assert submit(client, clip)["id"] != jid


def test_cancel_during_render_never_leaves_a_download(client, clip, db, monkeypatch):
    jid = submit(client, clip)["id"]
    events = []

    def cancel(src, work, **kwargs):
        events.append(detail(client, jid)["status"])
        events.append(client.delete(f"{LIST}/{jid}", headers=headers(EDITOR)).status_code)
        events.append(work.is_dir())
        return fake_render(src, work)

    monkeypatch.setattr(cut, "render", cancel)
    jobs.job_edits(db)
    assert events == ["rendering", 200, True]
    assert db.get(ClipExport, jid) is None and not edits._folder(jid).exists()
    assert client.get(api.sign("cutvideo", jid)).status_code == 404


def test_restart_with_partial_file_and_worker_contention(client, clip, db, monkeypatch):
    jid = submit(client, clip)["id"]
    folder = edits._folder(jid)
    folder.mkdir(parents=True)
    (folder / "video.mp4").write_bytes(b"partial")
    db.get(ClipExport, jid).status = "rendering"
    db.commit()
    edits.recover(db)

    def check_fresh(src, work, **kwargs):
        assert list(work.iterdir()) == []
        return fake_render(src, work)

    monkeypatch.setattr(cut, "render", check_fresh)
    with jobs._locks["work"]:
        jobs.job_edits(db)
    assert detail(client, jid)["status"] == "queued"
    jobs.job_edits(db)
    ready = detail(client, jid)
    assert ready["status"] == "ready" and client.get(ready["video"]).content == b"result"


@pytest.mark.parametrize("persisted", [True, False])
def test_commit_failure_removes_only_uncommitted_outputs(client, clip, db, monkeypatch, persisted):
    jid = submit(client, clip)["id"]
    monkeypatch.setattr(cut, "render", fake_render)
    commit = db.commit
    calls = 0

    def fail_once():
        nonlocal calls
        calls += 1
        if calls == 2:
            if persisted:
                commit()
            raise OSError("database connection interrupted")
        commit()

    monkeypatch.setattr(db, "commit", fail_once)
    with pytest.raises(OSError):
        jobs.job_edits(db)
    job = detail(client, jid)
    assert job["status"] == ("ready" if persisted else "failed")
    assert edits._folder(jid).exists() == persisted
    if persisted:
        assert client.get(job["video"]).content == b"result"


def test_source_retention_expiry_and_cleanup_are_independent(client, clip, db, monkeypatch):
    old = now() - 60 * 86400
    clip.created_at = clip.item.created_at = old
    db.query(Post).delete()
    db.commit()
    src = Path(clip.path)
    iid = clip.item_id
    jid = submit(client, clip)["id"]
    assert pipeline.retention_info(db, iid)["reason"] == "processing"
    assert pipeline.cleanup(db) == 0 and src.is_file()
    monkeypatch.setattr(cut, "render", fake_render)
    jobs.job_edits(db)
    ready = detail(client, jid)
    assert pipeline.cleanup(db) == 1 and not src.is_file()
    assert client.get(ready["video"]).content == b"result"
    monkeypatch.setattr(edits, "now", lambda: ready["expires_at"])
    assert client.get(f"{LIST}/{jid}", headers=headers(EDITOR)).status_code == 404
    assert client.head(ready["video"]).status_code == 404
    assert client.get(LIST, headers=headers(EDITOR)).json()["rows"] == []
    orphan = edits._folder("a" * 32)
    orphan.mkdir()
    unrelated = orphan.parent / "unrelated"
    unrelated.mkdir()
    jobs.job_cleanup(db)
    assert not edits._folder(jid).exists() and not orphan.exists() and unrelated.is_dir()
    assert not db.query(ClipExport).count()


def test_list_stable_pages_and_filter_by_clip(client, clip, db):
    second = Clip(item_id=clip.item_id, path=clip.path, duration=2)
    db.add(second)
    db.flush()
    stamp = now()
    # Same creation second for every row. Sorting solely by time can make a
    # row appear twice between pages or hide it entirely.
    for index in range(12):
        db.add(ClipExport(id=f"{index:032x}", editor_id=EDITOR, clip_id=clip.id if index < 11 else second.id,
                          settings={}, source_stamp="stamp", status="failed",
                          created_at=stamp, expires_at=stamp + 100))
    db.commit()
    h = headers(EDITOR)
    head = client.get(LIST, params={"clip": clip.id}, headers=h).json()
    tail = client.get(LIST, params={"clip": clip.id, "offset": 10}, headers=h).json()
    assert len(head["rows"]) == 10 and head["more"] and not tail["more"]
    assert [int(r["id"], 16) for r in head["rows"] + tail["rows"]] == list(range(10, -1, -1))
    assert client.get(LIST, headers=h).json()["rows"][0]["clip_id"] == second.id
    assert client.get(LIST, params={"offset": -1}, headers=h).status_code == 422


def test_incomplete_ready_download_can_be_replaced_and_retry_cancelled(client, clip, db, monkeypatch):
    monkeypatch.setattr(cut, "render", fake_render)
    jid = submit(client, clip)["id"]
    jobs.job_edits(db)
    original = detail(client, jid)
    (edits._folder(jid) / "cover.jpg").unlink()
    failed = detail(client, jid)
    assert failed["status"] == "failed" and failed["error"] == "missing"
    assert not failed["files"] and client.get(original["files"][1]["url"]).status_code == 404
    again = submit(client, clip)
    assert again["id"] != jid and again["status"] == "queued"
    assert client.delete(f"{LIST}/{again['id']}", headers=headers(EDITOR)).status_code == 200
    jobs.job_edits(db)
    assert not edits._folder(again["id"]).exists()
    assert db.query(ClipExport).one().id == jid
