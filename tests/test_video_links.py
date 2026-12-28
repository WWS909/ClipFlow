"""Batch imports without live platform accounts or network requests."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from sqlalchemy import select

from app import bot, core, pipeline, profiles, sources, video_links
from app.db import SessionLocal
from app.models import Account, Channel, Item, Member, Profile
from tests.conftest import headers

SHORT = "https://www.youtube.com/shorts/6QSeE3C9soQ?si=ref"
WATCH = "https://youtube.com/watch?list=1&v=6QSeE3C9soQ"
TT = "https://www.tiktok.com/@travel/video/7499999999999999999?_t=ref"


@pytest.mark.parametrize("bad", [
    "https://youtube.com/@someone", "http://www.tiktok.com/@handle",
    "https://youtu.be.elephant.test/6QSeE3C9soQ", "https://www.tiktok.com/video/foo",
    "https://[", "video.mp4", WATCH + "&v=12345678901", WATCH + " " + TT,
    "https://youtu.be/invalid", "https://youtube.com/playlist?list=abc",
])
def test_not_video_links(bad):
    assert video_links.parse(bad) is None


def test_share_links():
    assert video_links.parse("https://youtu.be/6QSeE3C9soQ?t=8").vid == video_links.parse(SHORT).vid
    assert video_links.parse(TT).url == TT.partition("?")[0]
    code = video_links.parse("https://vt.tiktok.com/Zs123/?test")
    assert code.vid == video_links.parse("https://vm.tiktok.com/Zs123/").vid
    assert code.vid == video_links.parse("https://www.tiktok.com/t/Zs123/").vid


def setup_route(db):
    first = profiles.ensure_default(db)
    account = Account(name="Studio", profile_id=first.id, method="api", platform="tiktok",
                      api={"mode": "direct"})
    ch = Channel(name="Короткие видео", source_kind="manual", approval=False,
                 profile_id=first.id, targets=[account])
    db.add(ch)
    db.commit()
    return ch


def test_preview_confirm_and_repeat(client, db):
    ch = setup_route(db)
    path = f"/api/app/channels/{ch.id}/links"
    urls = [WATCH, SHORT, TT, "https://example.org"]
    preview = client.post(path, headers=headers(), json={"urls": urls}).json()
    assert [r["status"] for r in preview["rows"]] == ["ready", "repeat", "ready", "invalid"]
    assert preview["route"]["targets"][0]["confirm"] is True
    assert db.query(Item).count() == 0
    # New feed results while the editor is reviewing must be preserved.
    existing = pipeline.add_url(db, ch, SHORT)
    body = {"urls": urls, "route": preview["route"]}
    saved = client.post(path, headers=headers(), json=body).json()
    assert [r["status"] for r in saved["rows"]] == ["exists", "repeat", "added", "invalid"]
    again = client.post(path, headers=headers(), json=body).json()
    assert [r["status"] for r in again["rows"]] == ["exists", "repeat", "exists", "invalid"]
    assert db.query(Item).count() == 2
    assert pipeline.add_url(db, ch, WATCH).id == existing.id
    assert client.post(path, headers=headers(), json={"urls": [TT] * 31}).status_code == 422
    assert client.post(path, headers=headers(), json={"urls": []}).status_code == 422


def test_import_refuses_route_changes_and_other_profiles(client, db):
    ch = setup_route(db)
    other = Profile(name="Private")
    db.add(other)
    db.flush()
    db.add_all([Member(tg_id=42, role="viewer"), Member(tg_id=43, role="editor", profiles=[other.id])])
    db.commit()
    path = f"/api/app/channels/{ch.id}/links"
    body = {"urls": [SHORT]}
    assert client.post(path, headers=headers(42), json=body).status_code == 403
    assert client.post(path, headers=headers(43), json=body).status_code == 404
    assert client.post(path, headers={**headers(), "X-Profile": str(other.id)}, json=body).status_code == 404
    body["route"] = client.post(path, headers=headers(), json=body).json()["route"]
    ch.targets = []
    db.commit()
    assert client.post(path, headers=headers(), json=body).status_code == 409
    assert not db.scalar(select(Item))


def test_two_editors_one_import(db):
    ch = setup_route(db)
    barrier = Barrier(2)
    def add(_):
        with SessionLocal() as session:
            barrier.wait(timeout=10)
            return video_links.batch(session, ch.id, [SHORT, TT], save=True)
    with ThreadPoolExecutor(max_workers=2) as pool:
        rows = list(pool.map(add, range(2)))
    assert sum(row["status"] == "added" for batch in rows for row in batch) == 2
    assert db.query(Item).count() == 2


def test_repeated_feed_entries_and_manual_link(db, sent, monkeypatch):
    ch = setup_route(db)
    ch.source_kind = "youtube"
    ch.source_id = "UC" + "x" * 22
    db.commit()
    found = sources.Found(vid="6QSeE3C9soQ", url=SHORT, title="News")
    monkeypatch.setattr(sources, "poll_youtube", lambda *args: [found, found])
    assert pipeline.poll_channel(db, ch) == 1
    assert pipeline.add_url(db, ch, WATCH).title == "News"
    assert db.query(Item).count() == 1


def test_bot_batch_is_explicit_and_scoped(db, sent):
    ch = setup_route(db)
    other = Profile(name="Hidden")
    db.add(other)
    db.flush()
    db.add_all([Member(tg_id=333, role="editor", profiles=[ch.profile_id]),
                Channel(name="Hidden", profile_id=other.id, source_kind="manual")])
    db.commit()
    core.put(db, "lang", "ru")
    msg = {"message_id": 31, "from": {"id": 333}, "chat": {"type": "private", "id": 333}}
    bot.on_message({**msg, "text": " ".join([WATCH] * 31)})
    assert "30" in sent[-1][1]["text"]
    bot.on_message({**msg, "text": f"Мои ролики ({WATCH}), {SHORT}\n{TT}.\nhttps://example.org"})
    buttons = sent[-1][1]["reply_markup"]["inline_keyboard"]
    assert len(buttons) == 1 and buttons[0][0]["text"] == ch.name
    assert not db.scalar(select(Item))
    cq = {"id": "tap", "from": msg["from"], "message": msg, "data": buttons[0][0]["callback_data"]}
    bot.on_callback(cq)
    result = sent[-1][1]["text"]
    assert "Добавлено · 2" in result and "Повторов · 1" in result and "Неверных ссылок · 1" in result
    bot.on_callback(cq)
    assert db.query(Item).count() == 2


def test_shared_mobile_formats_are_canonical():
    urls = video_links.from_message(f"{SHORT},{WATCH};{TT}")
    assert urls == [SHORT, WATCH, TT]
    expected = "https://www.tiktok.com/share/video/7499999999999999999"
    for part in ["video/7499999999999999999", "v/7499999999999999999.html", "embed/7499999999999999999"]:
        assert video_links.parse("https://m.tiktok.com/" + part).url == expected
    assert video_links.parse(expected).vid == video_links.parse(TT).vid


def test_paginated_bot_offers_do_not_lose_links(db, sent):
    ch = setup_route(db)
    for i in range(14):
        db.add(Channel(profile_id=ch.profile_id, name="Route", source_kind="manual", targets=ch.targets))
    db.commit()
    msg = {"message_id": 9, "from": {"id": 111}, "chat": {"type": "private", "id": 111}}
    bot.on_message({**msg, "text": SHORT})
    rows = sent[-1][1]["reply_markup"]["inline_keyboard"]
    assert len(rows) == 13 and rows[1][0]["text"] != rows[2][0]["text"]
    cq = {"id": "tap", "from": msg["from"], "message": msg, "data": rows[-1][0]["callback_data"]}
    bot.on_callback(cq)
    assert sent[-1][0] == "editMessageReplyMarkup"
    rows = sent[-1][1]["reply_markup"]["inline_keyboard"]
    assert len(rows) == 4
    bot.on_callback({**cq, "data": rows[1][0]["callback_data"]})
    assert db.query(Item).one().channel_id == int(rows[1][0]["callback_data"].split(":")[1])


def test_route_changes_require_new_preview(client, db):
    ch = setup_route(db)
    url = f"/api/app/channels/{ch.id}/links"
    body = {"urls": [SHORT]}
    for key, updated in [("max_duration", 20), ("schedule", {"windows": ["07:00-22:00"]}),
                         ("options", {"visibility": "private"})]:
        route = client.post(url, headers=headers(), json=body).json()["route"]
        setattr(ch, key, updated)
        db.commit()
        assert client.post(url, headers=headers(), json={**body, "route": route}).status_code == 409
        assert not db.scalar(select(Item))
