"""The conveyor end to end with fake sources and uploaders, the API and the bot."""

import shutil
from pathlib import Path

import pytest

from app import channel_checks, core, jobs, montage, pipeline, profiles, sources, uploaders
from app.models import Account, Channel, ChannelTarget, Clip, Item, Member, Post, Profile, now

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


def test_telegram_can_retry_processing_once(client, db, sent, monkeypatch, tmp_path):
    from app import tg
    channel, _ = make_channel(db)
    profile = profiles.ensure_default(db)
    channel.profile_id = profile.id
    core.put(db, "group_id", "-10012345")
    raw = tmp_path / "source.mp4"
    raw.write_bytes(b"sample")
    item = Item(channel_id=channel.id, source_vid="sample", raw_path=str(raw))
    db.add(item)
    db.commit()

    def render_fails(*args, **kwargs):
        raise montage.MontageError("Render failed")

    monkeypatch.setattr(montage, "render", render_fails)
    pipeline.process_item(db, item)
    message = [payload for method, payload in sent if method == "sendMessage"][-1]
    button = message["reply_markup"]["inline_keyboard"][0][0]
    secret = {"X-Telegram-Bot-Api-Secret-Token": tg.webhook_secret()}
    callback = {"id": "click", "data": button["callback_data"], "from": {"id": 111},
                "message": {"chat": {"id": -10012345, "type": "supergroup"}, "message_id": 88}}
    for _ in range(2):
        assert client.post("/api/bot/webhook", headers=secret, json={"callback_query": callback}).is_success
    db.refresh(item)
    assert (item.status, item.attempts) == ("new", 0)
    assert sum("снова в очереди" in payload.get("text", "") for _, payload in sent) == 1


def test_uncertain_upload_requires_confirmation_before_retry(client, db, sent, monkeypatch, tmp_path):
    from app import tg
    channel, (account,) = make_channel(db)
    profile = profiles.ensure_default(db)
    channel.profile_id = profile.id
    core.put(db, "group_id", "-10012345")
    core.put(db, "lang", "ru")
    path = tmp_path / "clip.mp4"
    path.write_bytes(b"sample")
    item = Item(channel_id=channel.id, source_vid="sample")
    db.add(item)
    db.flush()
    clip = Clip(item_id=item.id, path=str(path))
    db.add(clip)
    db.flush()
    post = Post(channel_id=channel.id, account_id=account.id, clip_id=clip.id)
    db.add(post)
    db.commit()

    def uncertain_upload(*args):
        raise uploaders.UploadError("Lost upload confirmation", uncertain=True)

    monkeypatch.setattr(uploaders, "publish", uncertain_upload)
    monkeypatch.setattr(tg, "username", lambda: "clipflow_test_bot")
    assert not pipeline.publish_post(db, post)
    notify = [m for method, m in sent if method == "sendMessage"][-1]
    assert notify["reply_markup"]["inline_keyboard"][0][0]["url"].endswith(f"?start=post_{post.id}")
    url = f"/api/app/posts/{post.id}"
    assert client.get(url, headers=headers()).json()["needs_review"]
    for action in ("retry", "now", "reschedule"):
        assert client.post(url, headers=headers(), json={"action": action}).status_code == 409
    secret = {"X-Telegram-Bot-Api-Secret-Token": tg.webhook_secret()}
    callback = {"id": "retry", "data": f"rt:{post.id}", "from": {"id": 111},
                "message": {"chat": {"id": -10012345, "type": "supergroup"}, "message_id": 88}}
    client.post("/api/bot/webhook", headers=secret, json={"callback_query": callback})
    db.refresh(post)
    assert post.status == "failed"
    assert pipeline.already_on(db, account.id, item.source_vid, clip.part, item.id + 1)
    client.post("/api/bot/webhook", headers=secret, json={"message": {
        "message_id": 9, "chat": {"id": 111, "type": "private"}, "from": {"id": 111},
        "text": f"/start post_{post.id}"}})
    button = sent[-1][1]["reply_markup"]["inline_keyboard"][0][0]
    assert button["web_app"]["url"].endswith(f"?tab=queue&post={post.id}")
    result = client.post(url, headers=headers(), json={"action": "retry", "checked_platform": True})
    assert result.status_code == 200 and result.json()["status"] == "scheduled"


def test_tiktok_original_upload_survives_restart(client, db, sent, monkeypatch, tmp_path):
    from app.db import SessionLocal
    from app.uploaders import tiktok_api
    channel, (account,) = make_channel(db)
    account.method = "api"
    clip_path = tmp_path / "short.mp4"
    clip_path.write_bytes(b"sample")
    item = Item(channel_id=channel.id, source_vid="one")
    db.add(item)
    db.flush()
    clip = Clip(item_id=item.id, path=str(clip_path))
    db.add(clip)
    db.flush()
    post = Post(channel_id=channel.id, account_id=account.id, clip_id=clip.id)
    db.add(post)
    db.commit()
    submissions = []

    def interrupted(acc, job):
        submissions.append("original")
        job.on_tiktok_submit("tiktok-original")
        with SessionLocal() as detached:
            assert detached.get(Post, post.id).tiktok_publish_id == "tiktok-original"
        raise uploaders.UploadError("The connection dropped", uncertain=True)

    monkeypatch.setattr(uploaders, "publish", interrupted)
    assert not pipeline.publish_post(db, post)
    post.status = "publishing"
    db.commit()
    pipeline.recover(db)
    endpoint = f"/api/app/posts/{post.id}"
    assert client.get(endpoint, headers=headers()).json()["checking_tiktok"]
    assert client.post(endpoint, headers=headers(), json={
        "action": "retry", "checked_platform": True
    }).status_code == 409
    calls = []

    def status(acc, ident):
        calls.append(ident)
        return {"status": "SEND_TO_USER_INBOX"}

    monkeypatch.setattr(tiktok_api, "publish_status", status)
    pipeline.reconcile_tiktok(db)
    assert post.status == "draft" and not post.needs_review
    assert calls == ["tiktok-original"] and submissions == ["original"]


def test_manual_tiktok_check_fetches_existing_upload_and_throttles(client, db, sent, monkeypatch):
    from app.uploaders import tiktok_api
    channel, (account,) = make_channel(db)
    account.method = "api"
    item = Item(channel_id=channel.id, source_vid="manual-check")
    db.add(item)
    db.flush()
    clip = Clip(item_id=item.id, path="/test")
    db.add(clip)
    db.flush()
    ts = now()
    post = Post(channel_id=channel.id, account_id=account.id, clip_id=clip.id, status="draft",
                tiktok_publish_id="original", tiktok_check_at=ts + 1200, tiktok_check_until=ts + 3600,
                tiktok_sent_at=ts, published_at=ts)
    db.add(post)
    db.commit()
    calls = []

    def fetch(acc, ident):
        assert acc.id == account.id
        calls.append(ident)
        if len(calls) == 1:
            return {"status": "SEND_TO_USER_INBOX"}
        return {"status": "PUBLISH_COMPLETE", "publicaly_available_post_id": [123]}

    monkeypatch.setattr(pipeline, "now", lambda: ts)
    monkeypatch.setattr(tiktok_api, "publish_status", fetch)
    monkeypatch.setattr(uploaders, "publish", lambda *_: pytest.fail("status check tried to upload"))
    url = f"/api/app/posts/{post.id}"
    assert client.get(url, headers=headers()).json()["can_check_tiktok"]
    endpoint = url + "/check-tiktok"
    response = client.post(endpoint, headers=headers()).json()
    assert response["result"] == "inbox" and response["post"]["status"] == "draft"
    assert client.post(endpoint, headers=headers()).json()["result"] == "wait"
    assert calls == ["original"]
    monkeypatch.setattr(pipeline, "now", lambda: ts + pipeline.TIKTOK_MANUAL_CHECK_DELAY)
    response = client.post(endpoint, headers=headers()).json()
    assert response["result"] == response["post"]["status"] == "published"
    assert response["post"]["url"].endswith("/123")
    assert not response["post"]["can_check_tiktok"]
    assert calls == ["original", "original"]


def test_tiktok_published_draft_moves_to_history_without_counting_a_second_upload(db, sent, monkeypatch):
    from app.uploaders import tiktok_api
    channel, (account,) = make_channel(db)
    account.method = "api"
    account.options = {"per_day": 1}
    item = Item(channel_id=channel.id, source_vid="draft")
    db.add(item)
    db.flush()
    clip = Clip(item_id=item.id, path="/test")
    db.add(clip)
    db.flush()
    yesterday = now() - 2 * 86400
    post = Post(channel_id=channel.id, account_id=account.id, clip_id=clip.id, status="draft",
                tiktok_publish_id="original-draft", published_at=yesterday)
    db.add(post)
    db.commit()
    pipeline.recover(db)
    assert post.tiktok_sent_at == yesterday
    monkeypatch.setattr(tiktok_api, "publish_status", lambda acc, ident: {
        "status": "PUBLISH_COMPLETE", "publicaly_available_post_id": [123],
    } if ident == "original-draft" and acc.id == account.id else pytest.fail("wrong draft"))
    pipeline.reconcile_tiktok(db)
    assert post.status == "published" and post.remote_url.endswith("/123")
    assert post.tiktok_sent_at == yesterday and post.published_at > yesterday
    assert post.tiktok_check_at == 0
    assert pipeline.posting_limit_until(db, channel, account) == 0


def test_reschedule_chooses_slot_after_full_account_day(client, db, sent):
    channel, (account,) = make_channel(db)
    account.options = {"per_day": 1}
    item = Item(channel_id=channel.id, source_vid="move")
    db.add(item)
    db.flush()
    clip = Clip(item_id=item.id, path="/test")
    db.add(clip)
    db.flush()
    booked = now() + 86400
    other_item = Item(channel_id=channel.id, source_vid="booked")
    db.add(other_item)
    db.flush()
    other_clip = Clip(item_id=other_item.id, path="/test")
    db.add(other_clip)
    db.flush()
    post = Post(channel_id=channel.id, account_id=account.id, clip_id=clip.id, scheduled_at=now())
    db.add_all([post, Post(channel_id=channel.id, account_id=account.id, clip_id=other_clip.id,
                           scheduled_at=booked)])
    db.commit()
    endpoint = f"/api/app/posts/{post.id}"
    next_slot = client.get(endpoint + f"/slot?not_before={booked}", headers=headers())
    assert next_slot.status_code == 200
    assert next_slot.json()["at"] > booked
    stale = client.post(endpoint, headers=headers(), json={
        "action": "reschedule", "at": booked, "expected_at": booked,
    })
    assert stale.status_code == 409
    moved = client.post(endpoint, headers=headers(), json={
        "action": "reschedule", "at": booked, "expected_at": next_slot.json()["at"],
    })
    assert moved.status_code == 200 and moved.json()["scheduled_at"] == next_slot.json()["at"]


def test_platform_templates_render_separate_captions_for_approval(client, db, sent, tmp_path):
    channel, (tiktok, youtube) = make_channel(db, accounts=2)
    youtube.platform = "youtube"
    db.commit()
    saved = client.put(f"/api/app/channels/{channel.id}", headers=headers(), json={
        "name": channel.name, "source_kind": "manual", "targets": [tiktok.id, youtube.id],
        "platform_captions": {"tiktok": "TikTok {title}", "youtube_title": "YT {title}",
                              "youtube_description": "Description {title}"},
    })
    assert saved.status_code == 200
    db.refresh(channel)
    item = Item(channel_id=channel.id, source_vid="sample", title="My clip", status="done")
    db.add(item)
    db.flush()
    path = tmp_path / "sample.mp4"
    path.write_bytes(b"test")
    clip = Clip(item_id=item.id, path=str(path))
    db.add(clip)
    db.commit()
    posts = pipeline.make_posts(db, channel, item, [clip])
    by_platform = {p.account.platform: (p.youtube_heading, p.caption) for p in posts}
    assert by_platform == {"tiktok": ("", "TikTok My clip"),
                           "youtube": ("YT My clip", "Description My clip")}
    message = [payload for method, payload in sent if method == "sendVideo"][-1]
    assert all(value in message["caption"] for value in ("TikTok My clip", "YT My clip", "Description My clip"))


def test_channel_check_sends_only_to_topic_then_approved_inbox(client, db, sent, monkeypatch, sample):
    from app.uploaders import tiktok_api
    channel, (account,) = make_channel(db, approval=False)
    account.method = "api"
    account.api = {"mode": "direct", "access_token": "test"}
    account.options = {"per_day": 1}
    channel.topic_id = 40
    channel.enabled = False
    db.commit()
    core.put(db, "group_id", "-10012345")
    core.put(db, "paused", "1")
    fake_download(monkeypatch, sample)
    sent_to_tiktok = []

    def draft(acc, job, *, inbox_only=False):
        assert acc.id == account.id and job.path.stat().st_size > 0
        sent_to_tiktok.append(inbox_only)
        return uploaders.Result(draft=True)

    monkeypatch.setattr(tiktok_api, "publish", draft)
    base = f"/api/app/channels/{channel.id}/check"
    req = {"id": "a" * 32, "url": "https://www.youtube.com/shorts/AAAAAAAAAAA?feature=share"}
    started = client.post(base, headers=headers(), json=req)
    assert started.status_code == 202 and started.json()["stage"] == "queued"
    assert client.post(base, headers=headers(), json=req).json()["id"] == req["id"]
    approve = f"{base}/{req['id']}/approve"
    assert client.post(approve, headers=headers(), json={"account_id": account.id}).status_code == 409
    jobs.job_work(db)
    result = client.get(base, headers=headers()).json()
    assert result["check"]["stage"] == "ready"
    video = next(payload for method, payload in sent if method == "sendVideo")
    assert video["chat_id"] == -10012345 and video["message_thread_id"] == 40
    assert result["check"]["telegram_url"].startswith("https://t.me/c/12345/40/")
    jobs.job_publish(db)
    assert sent_to_tiktok == []
    for _ in range(2):
        assert client.post(approve, headers=headers(), json={"account_id": account.id}).status_code == 202
    jobs.job_publish(db)
    jobs.job_publish(db)
    assert client.get(base, headers=headers()).json()["check"]["stage"] == "done"
    assert sent_to_tiktok == [True]
    assert core.get(db, "paused") == "1" and channel.enabled is False
    assert db.query(Post).count() == db.query(Item).count() == 0
    assert pipeline.posting_limit_until(db, channel, account) > now()


def test_channel_check_records_download_failure(client, db, sent, monkeypatch):
    channel, _ = make_channel(db)
    core.put(db, "group_id", "-10012345")
    base = f"/api/app/channels/{channel.id}/check"
    req = {"id": "b" * 32, "url": "https://host.test/shorts/AAAAAAAAAAA"}
    assert client.post(base, headers=headers(), json=req).status_code == 400
    req["url"] = "https://youtube.com/shorts/AAAAAAAAAAA"
    assert client.post(base, headers=headers(), json=req).status_code == 202

    def unavailable(*args):
        raise sources.SourceError("Video unavailable")

    monkeypatch.setattr(sources, "download", unavailable)
    channel_checks.prepare_next(db)
    check = client.get(base, headers=headers()).json()["check"]
    assert (check["stage"], check["failed_at"], check["error"]) == ("failed", "download", "Video unavailable")
    assert not any(method == "sendVideo" for method, _ in sent)


def test_preset_preview_renders_selected_source_and_respects_profile_scope(client, db, tmp_path, sample):
    primary = profiles.ensure_default(db)
    other = Profile(name="Private")
    db.add(other)
    db.flush()
    db.add(Member(tg_id=222, role="editor", profiles=[primary.id]))
    own = Channel(name="My channel", profile_id=primary.id, source_kind="manual")
    private = Channel(name="Other channel", profile_id=other.id, source_kind="manual")
    db.add_all([own, private])
    db.flush()
    source = Item(channel_id=own.id, source_vid="my-short", title="My Short", raw_path=str(sample))
    hidden = Item(channel_id=private.id, source_vid="other-short", title="Other Short", raw_path=str(sample))
    deleted = Item(channel_id=own.id, source_vid="old-short", title="Old Short", raw_path=str(tmp_path / "gone.mp4"))
    db.add_all([source, hidden, deleted])
    db.commit()
    h = headers(222)
    sources = client.get("/api/app/presets/preview-sources", headers=h).json()
    assert sources == [{"id": source.id, "title": source.title, "channel": own.name}]
    endpoint = "/api/app/presets/preview"
    assert client.post(endpoint, headers=h, json={"item_id": hidden.id}).status_code == 404
    assert client.post(endpoint, headers=h, json={"item_id": deleted.id}).status_code == 404

    preview = client.post(endpoint, headers=h, json={
        "item_id": source.id, "settings": {"trim_start": 2, "format": "keep"}
    })
    assert preview.status_code == 200, preview.text
    file = client.get(preview.json()["url"])
    assert file.status_code == 200
    result = tmp_path / "preview.mp4"
    result.write_bytes(file.content)
    assert montage.probe(result).duration == pytest.approx(montage.probe(sample).duration - 2, abs=.2)
    assert db.query(Post).count() == 0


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
    post.scheduled_at = now() - 1
    db.commit()
    pipeline.publish_post(db, post)
    db.refresh(acc)
    assert acc.status == "expired" and post.status == "scheduled"
    post.scheduled_at = now() - 1
    db.commit()
    assert pipeline.due_posts(db) == []                         # the account waits for a new sign-in

    acc.status = "ok"
    post.attempts = 2
    post.scheduled_at = now() - 1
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


def test_due_parts_wait_for_previous_part_even_if_rescheduled(client, db, sent, monkeypatch, sample):
    channel, (account,) = make_channel(db, approval=False)
    channel.topic_id = 31
    core.put(db, "group_id", "-10012345")
    item = Item(channel_id=channel.id, source_vid="split",
                url="https://youtube.com/shorts/Z1234567890")
    db.add(item)
    db.flush()
    clips = [Clip(item_id=item.id, part=i, parts=2, path=str(sample)) for i in (1, 2)]
    db.add_all(clips)
    db.flush()
    first, second = [Post(channel_id=channel.id, account_id=account.id, clip_id=c.id) for c in clips]
    db.add_all([first, second])
    first.scheduled_at = now() + 600
    db.commit()
    assert pipeline.due_posts(db) == []
    assert not pipeline.publish_post(db, second)
    endpoint = f"/api/app/posts/{second.id}"
    details = client.get(endpoint, headers=headers()).json()
    assert details["wait"] == "previous_part"
    assert details["source_url"] == item.url
    assert details["telegram_url"] == "https://t.me/c/12345/31"
    first.status = "failed"
    db.commit()
    assert pipeline.due_posts(db) == []
    first.status = "skipped"
    db.commit()
    monkeypatch.setattr(uploaders, "publish", lambda *_: uploaders.Result(draft=True))
    assert pipeline.due_posts(db) == [second]
    assert pipeline.publish_post(db, second)
    assert not pipeline.publish_post(db, second)
    assert second.attempts == 1


def test_queue_pagination_and_bulk_approval_stay_inside_channel(client, db, sent):
    a, (account, other_account) = make_channel(db, accounts=2)
    b, _ = make_channel(db)
    post_ids = {}
    for channel in (a, a, b):
        source_id = len(post_ids.get(channel.id, []))
        item = Item(channel_id=channel.id, source_vid=f"item-{source_id}", title=f"Ролик {source_id}")
        db.add(item)
        db.flush()
        clip = Clip(item_id=item.id, path="/test")
        db.add(clip)
        db.flush()
        destination = other_account if source_id == 1 else account
        post = Post(channel_id=channel.id, account_id=destination.id, clip_id=clip.id, status="approval",
                    caption="100% complete" if source_id == 1 else "Draft")
        db.add(post)
        db.flush()
        post_ids.setdefault(channel.id, []).append(post.id)
    db.commit()
    url = f"/api/app/posts?status=approval&channel={a.id}&limit=1"
    assert [client.get(url + f"&offset={offset}", headers=headers()).json()[0]["id"]
            for offset in range(2)] == post_ids[a.id]
    assert client.get(f"/api/app/items?channel={a.id}&limit=1&offset=1", headers=headers()).json()[0]["channel_id"] == a.id
    results = client.get("/api/app/posts", headers=headers(),
                         params={"channel": a.id, "search": "%"}).json()
    assert [row["id"] for row in results] == [post_ids[a.id][1]]
    results = client.get("/api/app/posts", headers=headers(),
                         params={"channel": a.id, "account": other_account.id, "status": "approval"}).json()
    assert [row["id"] for row in results] == [post_ids[a.id][1]]
    results = client.get("/api/app/items", headers=headers(),
                         params={"channel": a.id, "search": "ролик 0"}).json()
    assert [row["title"] for row in results] == ["Ролик 0"]
    approved = client.post(f"/api/app/approve-all?channel={a.id}", headers=headers())
    assert approved.json() == {"approved": 2}
    db.expire_all()
    assert db.get(Post, post_ids[b.id][0]).status == "approval"


def test_stale_reschedule_does_not_replace_publishing_state(db, sent):
    from app.db import SessionLocal
    channel, (account,) = make_channel(db)
    item = Item(channel_id=channel.id, source_vid="concurrent")
    db.add(item)
    db.flush()
    clip = Clip(item_id=item.id, path="/test")
    db.add(clip)
    db.flush()
    post = Post(channel_id=channel.id, clip_id=clip.id, account_id=account.id, status="scheduled")
    db.add(post)
    db.commit()
    with SessionLocal() as worker:
        current = worker.get(Post, post.id)
        current.status = "publishing"
        current.attempts = 1
        worker.commit()
    assert pipeline.schedule_post(db, post, at=now() + 600, restart=True) == 0
    db.refresh(post)
    assert (post.status, post.attempts) == ("publishing", 1)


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
