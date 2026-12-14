"""TikTok Direct Post: approval belongs to one video on one destination."""

import pytest

from app import direct, pipeline, uploaders
from app.models import Clip, Item, now
from app.uploaders import tiktok_api
from tests.conftest import headers
from tests.test_flow import make_channel


@pytest.fixture()
def review(db, sent, tmp_path, monkeypatch):
    ch, (acc,) = make_channel(db, approval=False)
    acc.api = {"mode": "direct", "open_id": "identity", "access_token": "private"}
    acc.method = "api"
    item = Item(channel_id=ch.id, source_vid="direct", title="Video")
    db.add(item)
    db.flush()
    path = tmp_path / "clip.mp4"
    path.write_bytes(b"sample")
    clip = Clip(item_id=item.id, path=str(path), duration=15)
    db.add(clip)
    db.commit()
    (post,) = pipeline.make_posts(db, ch, item, [clip])
    assert post.status == "approval"
    monkeypatch.setattr(
        tiktok_api,
        "creator_info",
        lambda a: {
            "creator_nickname": "Example",
            "privacy_level_options": ["SELF_ONLY", "PUBLIC_TO_EVERYONE"],
            "duet_disabled": True,
            "max_video_post_duration_sec": 30,
        },
    )
    return post, f"/api/app/posts/{post.id}"


def approval(client, url):
    response = client.post(url + "/creator", headers=headers())
    assert response.status_code == 200 and "private" not in response.text
    assert response.json()["disabled"] == ["allow_duet"]
    return {
        "stamp": response.json()["stamp"],
        "privacy": "PUBLIC_TO_EVERYONE",
        "caption": "Reviewed",
        "consent": True,
        "at_once": True,
    }


def test_no_bulk_or_telegram_approval_for_direct(client, db, review):
    post, url = review
    assert client.post("/api/app/approve-all", headers=headers()).json()["approved"] == 0
    assert pipeline.approve_clip(db, post.clip_id, at_once=True) == []
    for action in ("now", "approve"):
        assert client.post(url, headers=headers(), json={"action": action}).status_code == 409
    db.refresh(post)
    assert post.status == "approval"


@pytest.mark.parametrize(
    "bad",
    [
        {"consent": False},
        {"privacy": ""},
        {"privacy": "FOLLOWER_OF_CREATOR"},
        {"disclosure": True},
        {"allow_duet": True},
        {"branded": True},
        {"branded": True, "disclosure": True, "privacy": "SELF_ONLY"},
        {"stamp": "stale"},
    ],
)
def test_rejects_bad_choices(client, db, review, bad):
    post, url = review
    result = client.post(url + "/direct", headers=headers(), json={**approval(client, url), **bad})
    assert result.status_code in (400, 409)
    db.refresh(post)
    assert post.status == "approval"


@pytest.mark.parametrize("change", ["caption", "account", "method"])
def test_changed_destination_or_caption_requires_review(client, db, review, monkeypatch, change):
    post, url = review
    assert client.post(url + "/direct", headers=headers(), json=approval(client, url)).is_success
    db.refresh(post)
    if change == "account":
        post.account.api = {**post.account.api, "open_id": "other"}
    elif change == "caption":
        post.caption = "Unreviewed"
    else:
        post.account.method = "web"
    db.commit()
    monkeypatch.setattr(uploaders, "publish", lambda *_: pytest.fail("unreviewed upload"))
    assert not pipeline.publish_post(db, post)
    assert post.status == ("failed" if change == "method" else "approval")


def test_approved_settings_reach_uploader(client, db, review, monkeypatch):
    post, url = review
    payload = {**approval(client, url), "allow_comments": True, "branded": True, "disclosure": True}
    assert client.post(url + "/direct", headers=headers(), json=payload).is_success
    db.refresh(post)
    assert direct.approved(post) and post.scheduled_at <= now()
    submitted = []

    def submit(account, job):
        submitted.append(job)
        return uploaders.Result(url="https://www.tiktok.com/video/123")

    monkeypatch.setattr(uploaders, "publish", submit)
    assert pipeline.publish_post(db, post)
    (job,) = submitted
    assert job.caption == payload["caption"] and job.duration == 15
    assert job.options["branded"] and job.options["allow_comments"] and not job.options["allow_duet"]


def test_reject_long_video_before_upload(client, db, review):
    post, url = review
    post.clip.duration = 40
    db.commit()
    assert client.post(url + "/creator", headers=headers()).status_code == 409


@pytest.mark.parametrize(
    "reason",
    [
        "spam_risk",
        "spam_risk_text",
        "auth_removed",
        "spam_risk_user_banned_from_posting",
        "file_format_check_failed",
    ],
)
def test_final_rejections_are_never_auto_replayed(tmp_path, monkeypatch, reason):
    path = tmp_path / "video.mp4"
    path.write_bytes(b"v")
    monkeypatch.setattr(tiktok_api, "_access_token", lambda _: "token")
    monkeypatch.setattr(tiktok_api, "_upload_file", lambda *_: None)
    monkeypatch.setattr(tiktok_api.time, "sleep", lambda *_: None)

    def respond(token, url, data):
        if "/init/" in url:
            return {"publish_id": "original", "upload_url": "https://example.test/"}
        return {"status": "FAILED", "fail_reason": reason}

    monkeypatch.setattr(tiktok_api, "_post", respond)
    with pytest.raises(uploaders.UploadError) as err:
        tiktok_api.publish(type("Account", (), {"api": {}})(), uploaders.Job(path, "title"))
    assert not err.value.retry


def test_chunk_size_never_exceeds_file_size():
    assert tiktok_api.chunk_plan(7000000) == (7000000, 1)


def test_pull_from_url_signed_range_and_status(client, db, tmp_path, monkeypatch):
    from app import core
    from tests.test_account_health import add_post

    ch, (acc,) = make_channel(db)
    acc.api = {"mode": "inbox"}
    acc.method = "api"
    path = tmp_path / "short.mp4"
    path.write_bytes(b"0123456789")
    post = add_post(db, ch, acc, path)
    core.put(db, "tiktok_pull", "1")
    monkeypatch.setattr(tiktok_api, "_access_token", lambda a: "token")
    monkeypatch.setattr(tiktok_api.time, "sleep", lambda *_: None)
    monkeypatch.setattr(tiktok_api, "_upload_file", lambda *_: pytest.fail("unexpected file upload"))
    requests = []

    def submit(token, url, payload):
        if "/init/" in url:
            requests.append(payload["source_info"])
            return {"publish_id": "pull1"}
        return {"status": "SEND_TO_USER_INBOX"}

    monkeypatch.setattr(tiktok_api, "_post", submit)
    assert pipeline.publish_post(db, post)
    assert post.status == "draft" and post.tiktok_publish_id == "pull1"
    (source,) = requests
    assert source["source"] == "PULL_FROM_URL"
    link = source["video_url"]
    assert link.startswith("https://relay.test/media/clip/")
    assert client.head(link).headers["content-length"] == "10"
    assert client.get(link, headers={"Range": "bytes=2-4"}).content == b"234"
    assert client.get(link + "x").status_code == 403


def test_pull_missing_response_cannot_trigger_repeat(tmp_path, monkeypatch):
    path = tmp_path / "short.mp4"
    path.write_bytes(b"video")
    monkeypatch.setattr(tiktok_api, "_access_token", lambda _: "token")

    def timeout(*_):
        raise uploaders.UploadError("Timeout")

    monkeypatch.setattr(tiktok_api, "_post", timeout)
    with pytest.raises(uploaders.UploadError) as err:
        tiktok_api.publish(
            type("Account", (), {"api": {}})(), uploaders.Job(path, "", pull_url="https://relay.test/x")
        )
    assert not err.value.retry and err.value.uncertain
