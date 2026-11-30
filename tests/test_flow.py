"""The conveyor end to end with fake sources and uploaders, the API and the bot."""

import shutil
from pathlib import Path

import pytest

from app import core, montage, pipeline, sources, uploaders
from app.models import Account, Channel, ChannelTarget, Clip, Item, Post, now

from .conftest import headers


@pytest.fixture(scope="session")
def sample(tmp_path_factory):
    d = tmp_path_factory.mktemp("media")
    return montage.test_video(d / "sample.mp4", 8)


def make_channel(db, approval=True, kind="youtube", accounts=1):
    accs = []
    for i in range(accounts):
        a = Account(platform="tiktok", name=f"acc{i}", status="ok")
        db.add(a)
        accs.append(a)
    db.commit()
    ch = Channel(name="Test", source_kind=kind, source_ref="@x", source_id="UC" + "x" * 22,
                 approval=approval, schedule={"windows": ["00:00-24:00"], "per_day": 0, "gap": 0, "jitter": 0},
                 since=0, hashtags="vpn")
    db.add(ch)
    db.commit()
    for a in accs:
        db.add(ChannelTarget(channel_id=ch.id, account_id=a.id))
    db.commit()
    db.refresh(ch)
    return ch, accs


def fake_poll(monkeypatch, vids):
    monkeypatch.setattr(sources, "poll_youtube", lambda cid, since, only: [
        sources.Found(vid=v, url=f"https://youtube.com/shorts/{v}", title=f"Видео {v} #shorts",
                      published_at=now()) for v in vids])


def fake_download(monkeypatch, sample):
    def dl(url, out_dir, name):
        out_dir.mkdir(parents=True, exist_ok=True)
        dest = out_dir / f"{name}.mp4"
        shutil.copy(sample, dest)
        return dest, {"title": "", "duration": 8}
    monkeypatch.setattr(sources, "download", dl)


def test_poll_dedupes(db, sent, monkeypatch):
    ch, _ = make_channel(db)
    fake_poll(monkeypatch, ["a1", "a2"])
    assert pipeline.poll_channel(db, ch) == 2
    assert pipeline.poll_channel(db, ch) == 0           # same videos again: nothing new
    fake_poll(monkeypatch, ["a2", "a3"])
    assert pipeline.poll_channel(db, ch) == 1
    assert db.query(Item).count() == 3


def test_source_error_is_recorded_once(db, sent, monkeypatch):
    ch, _ = make_channel(db)

    def boom(*a):
        raise sources.SourceError("YouTube feed: HTTP 404")
    monkeypatch.setattr(sources, "poll_youtube", boom)
    pipeline.poll_channel(db, ch)
    pipeline.poll_channel(db, ch)
    assert ch.poll_error == "YouTube feed: HTTP 404"
    assert sum(1 for e in db.query(core.Event).all() if "source error" in e.text) == 1


def test_process_with_approval_and_publish(db, sent, monkeypatch, sample):
    ch, (acc,) = make_channel(db, approval=True)
    fake_poll(monkeypatch, ["v1"])
    fake_download(monkeypatch, sample)
    pipeline.poll_channel(db, ch)
    item = pipeline.next_item(db)
    clips = pipeline.process_item(db, item)
    assert item.status == "done" and len(clips) == 1 and Path(clips[0].path).exists()
    post = db.query(Post).one()
    assert post.status == "approval"
    assert post.caption == "Видео v1\n\n#vpn"                 # "#shorts" removed, hashtags added
    assert any(m == "sendVideo" for m, _ in sent)              # the clip went to the owner
    assert ch.topic_id == 0                                     # no group: no topics

    pipeline.approve_clip(db, clips[0].id, at_once=True)
    assert post.status == "scheduled" and post.scheduled_at <= now()

    calls = []
    monkeypatch.setattr(uploaders, "publish", lambda a, job: calls.append(job) or uploaders.Result(
        url="https://www.tiktok.com/@x/video/1"))
    due = pipeline.due_posts(db)
    assert due == [post]
    assert pipeline.publish_post(db, post)
    assert post.status == "published" and post.remote_url.endswith("/1")
    assert calls[0].caption == post.caption


def test_publish_failures_and_expired_sign_in(db, sent, monkeypatch, sample):
    ch, (acc,) = make_channel(db, approval=False)
    item = pipeline.add_manual(db, ch, Path(shutil.copy(sample, Path(sample).parent / "m.mp4")), title="ручное")
    pipeline.process_item(db, item)
    post = db.query(Post).one()
    assert post.status == "scheduled"
    post.scheduled_at = now() - 1
    db.commit()

    def flaky(a, job):
        raise uploaders.UploadError("selector changed")
    monkeypatch.setattr(uploaders, "publish", flaky)
    pipeline.publish_post(db, post)
    assert post.status == "scheduled" and post.attempts == 1 and post.scheduled_at > now()

    def expired(a, job):
        raise uploaders.SessionExpired("TikTok asks to sign in again")
    monkeypatch.setattr(uploaders, "publish", expired)
    pipeline.publish_post(db, post)
    db.refresh(acc)
    assert acc.status == "expired" and post.status == "scheduled"
    post.scheduled_at = now() - 1
    db.commit()
    assert pipeline.due_posts(db) == []                         # the account waits for a new sign-in

    acc.status = "ok"
    post.attempts = 2
    db.commit()
    monkeypatch.setattr(uploaders, "publish", flaky)
    pipeline.publish_post(db, post)
    assert post.status == "failed"                              # third try: given up and reported


def test_draft_counts_towards_daily_limit_for_queue_already_loaded(db, sent, monkeypatch, sample):
    ch, (acc,) = make_channel(db, approval=False)
    acc.options = {"per_day": 1}
    for vid in ("short1", "short2"):
        item = Item(channel_id=ch.id, source_vid=vid, title=vid, status="done")
        db.add(item)
        db.flush()
        clip = Clip(item_id=item.id, part=1, parts=1, path=str(sample))
        db.add(clip)
        db.flush()
        post = Post(clip_id=clip.id, channel_id=ch.id, account_id=acc.id,
                    status="scheduled", scheduled_at=now() - 1)
        db.add(post)
    db.commit()
    calls = []
    monkeypatch.setattr(uploaders, "publish", lambda *args: calls.append(args) or uploaders.Result(draft=True))
    first, second = pipeline.due_posts(db)
    assert pipeline.publish_post(db, first)
    assert first.status == "draft"
    assert not pipeline.publish_post(db, second)
    assert second.status == "scheduled" and second.scheduled_at > now()
    assert len(calls) == 1


def test_rechecks_account_pause_before_publishing(db, sent, monkeypatch, sample):
    ch, (acc,) = make_channel(db, approval=False)
    item = Item(channel_id=ch.id, source_vid="short", title="Short", status="done")
    db.add(item)
    db.flush()
    clip = Clip(item_id=item.id, part=1, parts=1, path=str(sample))
    db.add(clip)
    db.flush()
    post = Post(clip_id=clip.id, channel_id=ch.id, account_id=acc.id,
                status="scheduled", scheduled_at=now() - 1)
    db.add(post)
    db.commit()
    (queued,) = pipeline.due_posts(db)
    acc.paused = True
    db.commit()
    monkeypatch.setattr(uploaders, "publish", lambda *args: pytest.fail("paused account tried to post"))
    assert not pipeline.publish_post(db, queued)
    assert queued.status == "scheduled" and queued.attempts == 0


def test_parts_go_out_in_order(db, sent, monkeypatch, sample):
    ch, (acc,) = make_channel(db, approval=False)
    item = Item(channel_id=ch.id, source_vid="p", title="t", status="done")
    db.add(item)
    db.commit()
    clips = []
    for part in (1, 2, 3):
        c = Clip(item_id=item.id, part=part, parts=3, path=str(sample))
        db.add(c)
        clips.append(c)
    db.commit()
    ch.schedule = {"windows": ["00:00-24:00"], "per_day": 0, "gap": 30, "jitter": 0}
    db.commit()
    pipeline.make_posts(db, ch, item, clips)
    times = [p.scheduled_at for p in db.query(Post).order_by(Post.id).all()]
    assert times == sorted(times) and times[1] - times[0] >= 1800


# ---------------------------------------------------------------- API
def test_roles(client, db):
    assert client.get("/api/app/me").status_code == 401
    assert client.get("/api/app/me", headers=headers(5)).status_code == 403
    db.add(core.Setting(key="x", value="1"))
    from app.models import Member
    db.add(Member(tg_id=222, role="viewer"))
    db.commit()
    assert client.get("/api/app/home", headers=headers(222)).status_code == 200
    r = client.post("/api/app/channels", headers=headers(222), json={"source_kind": "manual"})
    assert r.status_code == 403


def test_channel_crud_and_queue_actions(client, db, sample):
    h = headers()
    acc = client.post("/api/app/accounts", headers=h, json={"platform": "tiktok", "name": "a"}).json()
    r = client.post("/api/app/channels", headers=h, json={
        "name": "Ручной", "source_kind": "manual", "targets": [acc["id"]], "approval": True,
        "schedule": {"windows": ["10:00-12:00"], "per_day": 2, "gap": 60, "jitter": 5}})
    assert r.status_code == 200, r.text
    ch = r.json()
    assert ch["targets"] == [acc["id"]] and ch["schedule"]["windows"] == ["10:00-12:00"]
    assert client.post("/api/app/channels", headers=h, json={"source_kind": "youtube"}).status_code == 400

    with open(sample, "rb") as f:
        r = client.post(f"/api/app/channels/{ch['id']}/upload", headers=h,
                        files={"file": ("clip.mp4", f, "video/mp4")}, data={"title": "Загружено"})
    assert r.status_code == 200 and r.json()["title"] == "Загружено"
    item = db.get(Item, r.json()["id"])
    pipeline.process_item(db, item)
    post = client.get("/api/app/posts?status=approval", headers=h).json()[0]
    assert post["video"].startswith("/media/clip/") and client.get(post["video"]).status_code == 200
    assert client.get(post["video"].replace("s=", "s=0")).status_code == 403

    r = client.post(f"/api/app/posts/{post['id']}", headers=h, json={"action": "caption", "caption": "Новая"})
    assert r.json()["caption"] == "Новая"
    r = client.post(f"/api/app/posts/{post['id']}", headers=h, json={"action": "approve"})
    assert r.json()["status"] == "scheduled"
    assert client.delete(f"/api/app/channels/{ch['id']}", headers=h).status_code == 200


def test_preset_and_asset_upload(client, tmp_path):
    from PIL import Image
    png = tmp_path / "b.png"
    Image.new("RGBA", (400, 200), (255, 0, 0, 255)).save(png)
    h = headers()
    with open(png, "rb") as f:
        a = client.post("/api/app/assets", headers=h, files={"file": ("b.png", f, "image/png")}).json()
    assert a["kind"] == "image" and a["width"] == 400
    p = client.post("/api/app/presets", headers=h, json={"name": "Баннер", "settings": {
        "banner": {"enabled": True, "asset_id": a["id"], "duration": 1}}}).json()
    assert p["settings"]["banner"]["asset_id"] == a["id"]
    r = client.post("/api/app/presets/preview", headers=h, json={"settings": p["settings"], "seconds": 6})
    assert r.status_code == 200, r.text
    assert client.get(r.json()["url"]).status_code == 200


# ---------------------------------------------------------------- bot
def test_webhook_start_and_approval_buttons(client, db, sent, sample):
    from app import tg
    bad = client.post("/api/bot/webhook", json={})
    assert bad.status_code == 403
    secret = {"X-Telegram-Bot-Api-Secret-Token": tg.webhook_secret()}
    client.post("/api/bot/webhook", headers=secret, json={"message": {
        "message_id": 1, "chat": {"id": 5, "type": "private"}, "from": {"id": 5}, "text": "/start"}})
    assert "5" in sent[-1][1]["text"]                           # strangers see their id

    ch, (acc,) = make_channel(db, approval=True)
    item = pipeline.add_manual(db, ch, Path(shutil.copy(sample, Path(sample).parent / "b.mp4")))
    clip = pipeline.process_item(db, item)[0]
    client.post("/api/bot/webhook", headers=secret, json={"callback_query": {
        "id": "q", "from": {"id": 111}, "data": f"an:{clip.id}",
        "message": {"message_id": 7, "chat": {"id": 111}, "caption": "x"}}})
    post = db.query(Post).one()
    db.refresh(post)
    assert post.status == "scheduled"

    client.post("/api/bot/webhook", headers=secret, json={"callback_query": {
        "id": "q2", "from": {"id": 5}, "data": f"as:{clip.id}", "message": {"chat": {"id": 5}}}})
    db.refresh(post)
    assert post.status == "scheduled"                           # a stranger cannot skip it


def test_new_account_gets_recent_videos(client, db, sample):
    h = headers()
    a1 = client.post("/api/app/accounts", headers=h, json={"platform": "tiktok", "name": "a1"}).json()
    ch = client.post("/api/app/channels", headers=h, json={"name": "c", "source_kind": "manual", "approval": False,
                                                           "targets": [a1["id"]]}).json()
    item = pipeline.add_manual(db, db.get(Channel, ch["id"]), Path(shutil.copy(sample, Path(sample).parent / "n.mp4")))
    pipeline.process_item(db, item)
    assert db.query(Post).count() == 1
    a2 = client.post("/api/app/accounts", headers=h, json={"platform": "youtube", "name": "a2"}).json()
    body = dict(ch, targets=[a1["id"], a2["id"]])
    assert client.put(f"/api/app/channels/{ch['id']}", headers=h, json=body).status_code == 200
    assert sorted(p.account_id for p in db.query(Post).all()) == [a1["id"], a2["id"]]
    client.put(f"/api/app/channels/{ch['id']}", headers=h, json=body)
    assert db.query(Post).count() == 2                          # saving again adds nothing


def test_rotated_phone_video_is_upright(tmp_path):
    src = montage.test_video(tmp_path / "flat.mp4", 2, horizontal=True)
    rot = tmp_path / "rot.mp4"
    montage.run(["-display_rotation", "90", "-i", str(src), "-c", "copy", str(rot)])
    m = montage.probe(rot)
    assert m.height > m.width                                    # sideways storage, upright picture
