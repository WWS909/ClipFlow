"""Profiles, the duplicate guard, account caps, banner variants, statistics, bot commands."""

import shutil
from pathlib import Path

import pytest

from app import montage, pipeline, profiles, sources, stats
from app.models import Account, Channel, ChannelTarget, Clip, Item, Member, Post, Profile, now

from .conftest import headers


def hp(profile_id=0, uid=111):
    h = headers(uid)
    h["X-Profile"] = str(profile_id)
    return h


def test_profiles_scope_everything(client, db):
    base = client.get("/api/app/profiles", headers=hp()).json()
    assert len(base) == 1                                   # the default profile exists
    a = base[0]["id"]
    b = client.post("/api/app/profiles", headers=hp(), json={"name": "Музыка", "hashtags": "#beat"}).json()["id"]
    acc_a = client.post("/api/app/accounts", headers=hp(a), json={"platform": "tiktok", "name": "A"}).json()
    acc_b = client.post("/api/app/accounts", headers=hp(b), json={"platform": "youtube", "name": "B"}).json()
    client.post("/api/app/channels", headers=hp(b), json={"name": "beats", "source_kind": "manual",
                                                          "targets": [acc_b["id"]]})
    assert [x["name"] for x in client.get("/api/app/accounts", headers=hp(a)).json()] == ["A"]
    assert [x["name"] for x in client.get("/api/app/accounts", headers=hp(b)).json()] == ["B"]
    assert len(client.get("/api/app/accounts", headers=hp(0)).json()) == 2   # all profiles
    assert client.get("/api/app/channels", headers=hp(a)).json() == []
    assert len(client.get("/api/app/presets", headers=hp(b)).json()) == 1    # a new profile gets a preset

    # a member limited to profile B sees nothing of A
    db.add(Member(tg_id=333, role="editor", profiles=[b]))
    db.commit()
    assert [x["name"] for x in client.get("/api/app/accounts", headers=hp(0, 333)).json()] == ["B"]
    assert client.get("/api/app/accounts", headers=hp(a, 333)).status_code == 403
    assert client.put(f"/api/app/accounts/{acc_a['id']}", headers=hp(0, 333),
                      json={"platform": "tiktok"}).status_code in (403, 404)

    # moving and deleting
    assert client.delete(f"/api/app/profiles/{b}", headers=hp()).status_code == 400  # not empty
    assert client.post(f"/api/app/accounts/{acc_b['id']}/move", headers=hp(),
                       json={"profile_id": a}).status_code == 200
    ch = client.get("/api/app/channels", headers=hp(b)).json()[0]
    client.delete(f"/api/app/channels/{ch['id']}", headers=hp())
    assert client.delete(f"/api/app/profiles/{b}", headers=hp()).status_code == 200
    assert client.delete(f"/api/app/profiles/{a}", headers=hp()).status_code == 400  # the last one stays


def test_group_per_profile(db, sent):
    from app import tg
    first = profiles.ensure_default(db)
    other = Profile(name="Второй", group_id=-100500)
    db.add(other)
    db.commit()
    ch1 = Channel(name="общий", source_kind="manual", profile_id=first.id)
    ch2 = Channel(name="свой", source_kind="manual", profile_id=other.id)
    db.add_all([ch1, ch2])
    db.commit()
    from app import core
    core.put(db, "group_id", "-100100")
    assert tg.group_id(db, first.id) == -100100 and tg.group_id(db, other.id) == -100500
    assert tg.topic_name(db, ch1) == "Основной · общий"       # shared group: the profile is named
    assert tg.topic_name(db, ch2) == "свой"
    tg.to_channel(db, ch2, "привет")
    assert sent[-1][1]["chat_id"] == -100500


def test_setup_asks_which_profile(client, db, sent):
    from app import tg
    profiles.ensure_default(db)
    db.add(Profile(name="Второй"))
    db.commit()
    secret = {"X-Telegram-Bot-Api-Secret-Token": tg.webhook_secret()}

    def call(method, payload=None, files=None, timeout=30):
        sent.append((method, payload or {}))
        if method == "getChat":
            return {"ok": True, "result": {"is_forum": True}}
        if method == "getChatMember":
            return {"ok": True, "result": {"status": "administrator", "can_manage_topics": True}}
        if method == "createForumTopic":
            return {"ok": True, "result": {"message_thread_id": 77}}
        return {"ok": True, "result": {"message_id": 1, "id": 999, "username": "relay_bot"}}
    import app.tg
    app.tg.call = call
    client.post("/api/bot/webhook", headers=secret, json={"message": {
        "message_id": 3, "chat": {"id": -500, "type": "supergroup"}, "from": {"id": 111}, "text": "/setup"}})
    pick = [p for m, p in sent if m == "sendMessage"][-1]
    buttons = [b["callback_data"] for row in pick["reply_markup"]["inline_keyboard"] for b in row]
    assert buttons[-1] == "pg:0" and len(buttons) == 3
    second = db.query(Profile).filter_by(name="Второй").one()
    client.post("/api/bot/webhook", headers=secret, json={"callback_query": {
        "id": "x", "from": {"id": 111}, "data": f"pg:{second.id}",
        "message": {"message_id": 9, "chat": {"id": -500, "title": "Группа"}}}})
    db.refresh(second)
    assert second.group_id == -500 and second.errors_topic == 77


def test_duplicate_guard_and_account_cap(db, sent, tmp_path):
    src = montage.test_video(tmp_path / "s.mp4", 3)
    acc = Account(platform="tiktok", name="a", options={"per_day": 1})
    db.add(acc)
    db.commit()
    chans = []
    for name in ("один", "два"):
        ch = Channel(name=name, source_kind="youtube", approval=False,
                     schedule={"windows": ["00:00-24:00"], "per_day": 5, "gap": 0, "jitter": 0})
        db.add(ch)
        db.commit()
        db.add(ChannelTarget(channel_id=ch.id, account_id=acc.id))
        db.commit()
        db.refresh(ch)
        chans.append(ch)
    made = []
    for ch in chans:                         # the same YouTube video reaches the account twice
        item = Item(channel_id=ch.id, source_vid="SAMEVIDEO01", title="t", status="done")
        db.add(item)
        db.commit()
        clip = Clip(item_id=item.id, path=str(src))
        db.add(clip)
        db.commit()
        made += pipeline.make_posts(db, ch, item, [clip])
    assert len(made) == 1                    # not repeated on the same account

    other = Item(channel_id=chans[0].id, source_vid="OTHERVIDEO1", title="t2", status="done")
    db.add(other)
    db.commit()
    clip2 = Clip(item_id=other.id, path=str(src))
    db.add(clip2)
    db.commit()
    p2 = pipeline.make_posts(db, chans[0], other, [clip2])[0]
    from datetime import datetime
    from app import core
    d1 = datetime.fromtimestamp(made[0].scheduled_at, core.tz(db)).date()
    d2 = datetime.fromtimestamp(p2.scheduled_at, core.tz(db)).date()
    assert d2 > d1                           # the account allows one post a day


def test_banner_variants_take_turns():
    cfg = {"asset_id": 1, "variants": [5, 6, 7]}
    assert [montage.pick_banner(cfg, s) for s in range(6)] == [5, 6, 7, 5, 6, 7]
    assert montage.pick_banner({"asset_id": 1, "variants": []}, 3) == 1


def test_stats_refresh_summary_and_report(db, sent, monkeypatch, tmp_path):
    profiles.ensure_default(db)
    acc = Account(platform="tiktok", name="a")
    ch = Channel(name="c", source_kind="manual")
    db.add_all([acc, ch])
    db.commit()
    item = Item(channel_id=ch.id, source_vid="x", title="Видео", status="done")
    db.add(item)
    db.commit()
    for i, banner in enumerate((10, 11)):
        clip = Clip(item_id=item.id, path="/nope", banner_asset=banner)
        db.add(clip)
        db.commit()
        db.add(Post(clip_id=clip.id, channel_id=ch.id, account_id=acc.id, status="published",
                    published_at=now() - 3600, remote_url=f"https://www.tiktok.com/@a/video/{i}"))
    db.commit()
    views = iter([1200, 300])
    monkeypatch.setattr(sources, "video_info", lambda url: {"view_count": next(views), "like_count": 5})
    assert stats.refresh(db, pause=0) == 2
    s = stats.summary(db, 7)
    assert s["total"]["views"] == 1500 and s["total"]["posts"] == 2
    assert [b["id"] for b in s["banners"]] == [10, 11]       # the better banner first
    assert sum(d["views"] for d in s["by_day"]) == 1500
    assert stats.daily_report(db, force=True) == 1            # to the owner: no group
    assert "Вышло: 2" in sent[-1][1]["text"]


def test_bot_status_and_links(client, db, sent):
    from app import tg
    secret = {"X-Telegram-Bot-Api-Secret-Token": tg.webhook_secret()}
    ch = Channel(name="ручной", source_kind="manual")
    db.add(ch)
    db.commit()
    msg = {"message_id": 1, "chat": {"id": 111, "type": "private"}, "from": {"id": 111}}
    client.post("/api/bot/webhook", headers=secret, json={"message": {**msg, "text": "/status"}})
    assert "ShortsRelay" in sent[-1][1]["text"]
    client.post("/api/bot/webhook", headers=secret, json={"message": {
        **msg, "text": "глянь https://www.youtube.com/shorts/AAAAAAAAAAA"}})
    btn = sent[-1][1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    client.post("/api/bot/webhook", headers=secret, json={"callback_query": {
        "id": "q", "from": {"id": 111}, "data": btn, "message": {"message_id": 5, "chat": {"id": 111}}}})
    item = db.query(Item).one()
    assert item.source_vid == "AAAAAAAAAAA" and item.channel_id == ch.id
    client.post("/api/bot/webhook", headers=secret, json={"message": {**msg, "text": "/pause"}})
    from app import core
    assert core.get(db, "paused") == "1"
