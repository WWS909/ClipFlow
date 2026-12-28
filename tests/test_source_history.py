"""Source details, per-part exports and explicit requeue from history."""

import pytest

from app.models import Account, Clip, Item, Member, Post, Profile, now
from tests.conftest import headers
from tests.test_video_links import SHORT, setup_route


def source(db, status="skipped"):
    channel = setup_route(db)
    item = Item(channel_id=channel.id, source_vid="6QSeE3C9soQ", url=SHORT, title="Travel",
                status=status, attempts=2, retry_at=now() + 60, error="previous attempt")
    db.add(item)
    db.commit()
    return channel, item, f"/api/app/items/{item.id}"


def test_history_respects_selected_profile_and_viewer_role(client, db):
    channel, item, path = source(db)
    other = Profile(name="Other")
    db.add(other)
    db.flush()
    db.add_all([Member(tg_id=302, role="viewer", profiles=[channel.profile_id]),
                Member(tg_id=303, role="editor", profiles=[other.id])])
    db.commit()
    for h in (headers(303), {**headers(), "X-Profile": str(other.id)}):
        assert client.get(path, headers=h).status_code == 404
        assert client.post(path, headers=h, json={"action": "retry"}).status_code == 404
    view = client.get(path, headers=headers(302)).json()
    assert view["id"] == item.id and view["title"] == item.title
    assert view["route"] is None and view["can_retry"] is False
    assert client.post(path, headers=headers(302), json={"action": "retry"}).status_code == 403
    db.refresh(item)
    assert item.status == "skipped"


def test_history_pages_by_part_and_downloads_without_a_post(client, db, tmp_path):
    channel, item, path = source(db, "done")
    second = Account(name="Archive", platform="youtube", profile_id=channel.profile_id)
    db.add(second)
    clips = {}
    # Deliberately reverse insertion order. Two posts on one part should
    # neither duplicate that part nor push the next one off its page.
    for part in range(11, 0, -1):
        video, cover = tmp_path / f"{part}.mp4", tmp_path / f"{part}.jpg"
        if part == 11:
            video.write_bytes(b"finished video")
            cover.write_bytes(b"cover")
        clip = Clip(item_id=item.id, part=part, parts=11, duration=3.5,
                    path=str(video), thumb=str(cover))
        clips[part] = clip
        db.add(clip)
    db.flush()
    first = Post(channel_id=channel.id, account_id=channel.targets[0].id,
                 clip_id=clips[1].id, status="approval")
    published = Post(channel_id=channel.id, account_id=second.id,
                     clip_id=clips[1].id, status="published")
    db.add_all([first, published])
    db.commit()

    page = client.get(path, headers=headers()).json()
    assert page["can_retry"] is False and page["has_more"] is True
    assert [c["part"] for c in page["clips"]] == list(range(1, 11))
    head = page["clips"][0]
    assert head["files"] == []
    assert {(p["id"], p["status"], p["account"], p["platform"]) for p in head["posts"]} == {
        (first.id, "approval", "TikTok Studio", "tiktok"),
        (published.id, "published", "YouTube Archive", "youtube"),
    }
    tail = client.get(path, params={"offset": 10}, headers=headers()).json()
    assert tail["has_more"] is False
    last, = tail["clips"]
    assert (last["id"], last["part"], last["parts"], last["duration"]) == (clips[11].id, 11, 11, 3.5)
    assert last["posts"] == []
    files = {f["kind"]: f for f in last["files"]}
    assert set(files) == {"export", "cover"}
    for kind, data in (("export", b"finished video"), ("cover", b"cover")):
        attachment = files[kind]
        response = client.get(attachment["url"])
        assert response.content == data and attachment["size"] == len(data)
        assert attachment["name"] in response.headers["content-disposition"]
    assert client.get(path, params={"offset": -1}, headers=headers()).status_code == 422


@pytest.mark.parametrize("reason", ["missing", "targets", "duration"])
def test_history_does_not_offer_unavailable_retry(client, db, tmp_path, reason):
    channel, item, path = source(db, "failed")
    if reason == "missing":
        item.url, item.raw_path = "", str(tmp_path / "deleted.mp4")
    elif reason == "targets":
        channel.targets = []
    elif reason == "duration":
        item.duration, channel.max_duration = 60.5, 60
    db.commit()
    view = client.get(path, headers=headers()).json()
    assert view["can_retry"] is False and view["retry_blocker"] == reason
    body = {"action": "retry", "expected_status": view["status"], "route": view["route"]}
    assert client.post(path, headers=headers(), json=body).status_code == 409


def test_manual_upload_removed_between_review_and_retry(client, db, tmp_path):
    _, item, path = source(db, "failed")
    raw = tmp_path / "uploaded.mp4"
    raw.write_bytes(b"original")
    item.url, item.raw_path = "", str(raw)
    db.commit()
    view = client.get(path, headers=headers()).json()
    assert view["can_retry"] is True
    raw.unlink()
    body = {"action": "retry", "expected_status": view["status"], "route": view["route"]}
    assert client.post(path, headers=headers(), json=body).status_code == 409
    db.refresh(item)
    assert item.status == "failed"


def test_viewer_sees_only_posts_for_accessible_accounts(client, db, tmp_path):
    channel, item, path = source(db, "done")
    other = Profile(name="Other")
    clip = Clip(item_id=item.id, path=str(tmp_path / "part.mp4"))
    db.add_all([other, clip, Member(tg_id=302, role="viewer", profiles=[channel.profile_id])])
    db.flush()
    moved = Account(name="Other profile", platform="youtube", profile_id=other.id)
    db.add(moved)
    db.flush()
    for account in [channel.targets[0], moved]:
        db.add(Post(channel_id=channel.id, clip_id=clip.id, account_id=account.id, status="published"))
    db.commit()
    assert len(client.get(path, headers=headers()).json()["clips"][0]["posts"]) == 2
    scoped = client.get(path, headers=headers(302)).json()
    assert [p["account"] for p in scoped["clips"][0]["posts"]] == ["TikTok Studio"]


def test_history_retry_checks_status_and_route_before_requeue(client, db):
    channel, item, path = source(db)
    view = client.get(path, headers=headers()).json()
    preview = client.post(f"/api/app/channels/{channel.id}/links", headers=headers(),
                          json={"urls": [SHORT]}).json()
    assert view["can_retry"] is True and view["status"] == "skipped"
    assert view["route"] == preview["route"]
    body = {"action": "retry", "expected_status": view["status"], "route": view["route"]}
    stale = {**body, "expected_status": "failed"}
    assert client.post(path, headers=headers(), json=stale).status_code == 409
    channel.targets = [Account(name="New", platform="youtube", profile_id=channel.profile_id)]
    db.commit()
    assert client.post(path, headers=headers(), json=body).status_code == 409
    db.refresh(item)
    assert item.status == "skipped" and item.attempts == 2

    body["route"] = client.get(path, headers=headers()).json()["route"]
    result = client.post(path, headers=headers(), json=body)
    assert result.is_success and result.json()["status"] == "new"
    db.refresh(item)
    assert (item.status, item.attempts, item.error, item.retry_at) == ("new", 0, "", 0)
    assert client.post(path, headers=headers(), json=body).status_code == 409
    assert db.query(Item).count() == 1 and db.query(Post).count() == 0
