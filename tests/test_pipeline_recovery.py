"""Local queue failures and concurrent changes. No platform calls or real media."""

import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from app import core, montage, pipeline, scheduler, sources, uploaders
from app.db import SessionLocal
from app.models import Account, Channel, Clip, Item, Post, now
from tests.test_account_health import add_post
from tests.test_flow import make_channel


@pytest.fixture
def video(db, sent, tmp_path, monkeypatch):
    ch, (account,) = make_channel(db, approval=False, kind="manual")
    raw = tmp_path / "manual.mp4"
    raw.write_bytes(b"manual video")
    item = pipeline.add_manual(db, ch, raw)

    def render(_src, work, *args, **kwargs):
        outputs = []
        for part in (1, 2):
            path = work / f"result{part}.mp4"
            path.write_bytes(bytes([part]))
            outputs.append(montage.Output(path, part, 2, 4))
        return outputs

    def thumbnail(_src, path, _at):
        path.write_bytes(b"thumbnail")
        return path

    monkeypatch.setattr(montage, "probe", lambda _: montage.Media(720, 1280, 8, True))
    monkeypatch.setattr(montage, "render", render)
    monkeypatch.setattr(montage, "thumbnail", thumbnail)
    return ch, account, item


def test_two_manual_uploads_in_one_millisecond_keep_both_files(db, sent, tmp_path, monkeypatch):
    channel, _ = make_channel(db, kind="manual")
    monkeypatch.setattr(time, "time", lambda: 1800000000.123)
    paths = []
    for i in (1, 2):
        raw = tmp_path / "same.mp4"
        raw.write_bytes(bytes([i]))
        paths.append(Path(pipeline.add_manual(db, channel, raw).raw_path))
    assert [p.read_bytes() for p in paths] == [b"\x01", b"\x02"]


def test_manual_file_obeys_channel_duration_limit(db, video, monkeypatch):
    ch, _, item = video
    ch.max_duration = 5
    db.commit()
    monkeypatch.setattr(montage, "render", lambda *_: pytest.fail("long clip rendered"))
    assert not pipeline.process_item(db, item)
    assert (item.duration, item.status) == (8, "skipped")
    assert db.query(Post).count() == 0


def test_removed_manual_source_does_not_retry_empty_download(db, video, monkeypatch):
    _, _, item = video
    Path(item.raw_path).unlink()
    monkeypatch.setattr(sources, "download", lambda *_: pytest.fail("empty URL"))
    assert not pipeline.process_item(db, item)
    assert item.status == "failed" and "Upload" in item.error


@pytest.mark.parametrize("change", ["skip", "paused", "disabled", "downloading", "later"])
def test_stale_item_selection_cannot_start_work(db, video, change):
    ch, _, item = video
    assert pipeline.next_item(db) is item
    with SessionLocal() as other:
        current = other.get(Item, item.id)
        if change == "disabled":
            other.get(Channel, ch.id).enabled = False
        elif change == "paused":
            core.put(other, "paused", "1")
        elif change == "later":
            current.retry_at = now() + 300
        else:
            current.status = "skipped" if change == "skip" else "downloading"
        other.commit()
    assert pipeline.process_item(db, item) == []
    db.refresh(item)
    assert not item.attempts and db.query(Clip).count() == 0


def test_scheduling_failure_rolls_back_every_part_then_retries_once(db, video, monkeypatch):
    ch, _, item = video
    ch.schedule = {**ch.schedule, "gap": 15}
    db.commit()
    observed = []

    def interrupt(_db, post, _channel):
        with SessionLocal() as reader:
            observed.append((reader.get(Item, item.id).status, reader.query(Post).count(),
                             reader.query(Clip).count()))
        if post.clip.part == 2:
            raise OSError("Unable to book the second part")
        return now() + 600

    with monkeypatch.context() as patch:
        patch.setattr(pipeline, "next_post_slot", interrupt)
        assert pipeline.process_item(db, item) == []
    assert observed == [("processing", 0, 0)] * 2
    assert item.status == "new" and item.retry_at > now()
    assert not db.query(Clip).count() and not db.query(Post).count()
    assert not list(core.media_dir("clips", str(item.id)).iterdir())
    assert Path(item.raw_path).is_file()
    assert pipeline.retry_item(db, item, ("new",))
    assert len(pipeline.process_item(db, item)) == 2
    assert not pipeline.process_item(db, item)
    first, second = db.query(Post).order_by(Post.id).all()
    assert item.status == "done" and item.attempts == 1
    assert now() < first.scheduled_at <= second.scheduled_at - 900


def test_destination_and_approval_changes_during_render_take_effect(db, video, monkeypatch):
    ch, _, item = video
    render = montage.render

    def switch_targets(*args, **kwargs):
        with SessionLocal() as other:
            current = other.get(Channel, ch.id)
            current.targets = [Account(name="new", platform="youtube")]
            current.approval = True
            other.commit()
        return render(*args, **kwargs)

    monkeypatch.setattr(montage, "render", switch_targets)
    assert len(pipeline.process_item(db, item)) == 2
    assert [(p.account.name, p.status) for p in db.query(Post)] == [("new", "approval")] * 2


def test_one_telegram_error_does_not_lose_parts_or_trigger_a_second_render(db, video, monkeypatch):
    ch, _, item = video
    ch.approval = True
    db.commit()
    seen = []

    def fail_first(_db, _ch, clip):
        with SessionLocal() as reader:
            seen.append((clip.part, reader.get(Item, item.id).status, reader.query(Post).count()))
        if clip.part == 1:
            raise OSError("Telegram unavailable")

    monkeypatch.setattr(pipeline, "ask_approval", fail_first)
    assert len(pipeline.process_item(db, item)) == 2
    assert seen == [(1, "done", 2), (2, "done", 2)]
    assert not pipeline.process_item(db, item)
    assert (db.query(Clip).count(), db.query(Post).count()) == (2, 2)


def test_full_schedule_never_means_publish_immediately(db, video, monkeypatch):
    _, _, item = video

    def full(*args, **kwargs):
        assert kwargs["strict"]
        return 0

    with monkeypatch.context() as patch:
        patch.setattr(scheduler, "next_slot", full)
        clips = pipeline.process_item(db, item)
        assert pipeline.approve_clip(db, clips[0].id) == []
        assert all(p.status == "approval" and p.error for p in db.query(Post))
        assert not pipeline.due_posts(db)
    first, = pipeline.approve_clip(db, clips[0].id)
    assert first.status == "scheduled" and first.scheduled_at > now() and not first.error


def test_legacy_unassigned_post_needs_approval_on_restart(db, sent):
    ch, (acc,) = make_channel(db, approval=False)
    unassigned = add_post(db, ch, acc)
    planned = add_post(db, ch, acc, scheduled_at=now() + 300)
    pipeline.recover(db)
    assert unassigned.status == "approval" and unassigned.error
    assert planned.status == "scheduled"
    assert not pipeline.due_posts(db)


@pytest.mark.parametrize("change", ["paused", "account", "channel", "heading"])
def test_last_second_changes_prevent_upload(db, video, monkeypatch, change):
    ch, acc, item = video
    post = add_post(db, ch, acc, item.raw_path)

    def change_while_evaluating_limits(*_):
        with SessionLocal() as other:
            if change == "account":
                other.get(Account, acc.id).paused = True
            elif change == "channel":
                other.get(Channel, ch.id).enabled = False
            elif change == "heading":
                other.get(Post, post.id).youtube_heading = "Revised title"
            else:
                core.put(other, "paused", "1")
            other.commit()
        return False

    monkeypatch.setattr(pipeline, "defer_for_posting_limits", change_while_evaluating_limits)
    monkeypatch.setattr(uploaders, "publish", lambda *_: pytest.fail("stale reservation"))
    assert not pipeline.publish_post(db, post)
    db.refresh(post)
    assert post.status == "scheduled" and post.attempts == 0


def test_duplicate_rows_for_one_manual_clip_are_not_published_twice(db, video, monkeypatch):
    ch, acc, item = video
    clip = Clip(item_id=item.id, path=item.raw_path)
    db.add(clip)
    db.flush()
    posted, duplicate = [Post(channel_id=ch.id, account_id=acc.id, clip_id=clip.id) for _ in range(2)]
    posted.status = "draft"
    db.add_all([posted, duplicate])
    db.commit()
    monkeypatch.setattr(uploaders, "publish", lambda *_: pytest.fail("duplicate upload"))
    assert not pipeline.publish_post(db, duplicate)
    assert duplicate.status == "skipped" and not duplicate.attempts


def test_retry_cannot_race_tiktok_reconciliation(db, video):
    ch, acc, item = video
    post = add_post(db, ch, acc, item.raw_path, status="failed", needs_review=True)
    assert not pipeline.schedule_post(db, post, at=now())
    with SessionLocal() as other:
        current = other.get(Post, post.id)
        current.tiktok_publish_id = "original"
        current.tiktok_check_at = now()
        current.tiktok_check_until = now() + 3600
        other.commit()
    assert not pipeline.schedule_post(db, post, at=now(), checked=True)
    db.refresh(post)
    assert not pipeline.schedule_post(db, post, at=now(), checked=True)
    assert post.status == "failed" and post.needs_review


@pytest.mark.parametrize("error", [uploaders.UploadError("Network"), uploaders.SessionExpired()])
def test_retry_waits_for_window_and_does_not_collide_with_existing_slot(db, video, monkeypatch, error):
    ch, acc, item = video
    ts = int(datetime(2026, 12, 28, 20, 52, tzinfo=timezone.utc).timestamp())
    booked = int(datetime(2026, 12, 29, 9, tzinfo=timezone.utc).timestamp())
    monkeypatch.setattr(pipeline, "now", lambda: ts)
    ch.schedule = {"windows": ["09:00-21:00"], "per_day": 0, "gap": 30, "jitter": 0}
    core.put(db, "timezone", "UTC")
    post = add_post(db, ch, acc, item.raw_path, scheduled_at=ts)
    add_post(db, ch, acc, item.raw_path, scheduled_at=booked)

    def temporary(*_):
        raise error

    monkeypatch.setattr(uploaders, "publish", temporary)
    assert not pipeline.publish_post(db, post)
    assert post.status == "scheduled" and post.scheduled_at == booked + 1800


def test_login_loss_after_submission_does_not_schedule_fresh_upload(db, video, monkeypatch):
    ch, acc, item = video
    acc.method = "api"
    post = add_post(db, ch, acc, item.raw_path)

    def interrupted(_account, job):
        job.on_tiktok_submit("saved")
        raise uploaders.SessionExpired()

    monkeypatch.setattr(uploaders, "publish", interrupted)
    assert not pipeline.publish_post(db, post)
    assert acc.status == "expired"
    assert post.status == "failed" and post.needs_review
    assert pipeline.checking_tiktok(post) and post.tiktok_publish_id == "saved"
    assert not pipeline.schedule_post(db, post, checked=True)


def test_no_retry_slot_keeps_error_for_the_operator(db, video, monkeypatch):
    ch, acc, item = video
    post = add_post(db, ch, acc, item.raw_path, scheduled_at=now() - 1)

    def temporary(*_):
        raise uploaders.UploadError("Connection dropped")

    monkeypatch.setattr(uploaders, "publish", temporary)
    monkeypatch.setattr(scheduler, "next_slot", lambda *args, **kwargs: 0)
    assert not pipeline.publish_post(db, post)
    assert post.status == "failed" and "Connection dropped" in post.error
    assert not pipeline.due_posts(db)


@pytest.mark.parametrize("new_api", [
    {"open_id": "creator", "mode": "direct"},
    {"open_id": "different-creator", "mode": "inbox"},
])
def test_destination_switch_while_claiming_requires_new_review(db, video, monkeypatch, new_api):
    ch, acc, item = video
    acc.method = "api"
    acc.api = {"open_id": "creator", "mode": "inbox"}
    post = add_post(db, ch, acc, item.raw_path, scheduled_at=now() - 1)

    def change_destination(*_):
        with SessionLocal() as other:
            other.get(Account, acc.id).api = new_api
            other.commit()
        return False

    monkeypatch.setattr(pipeline, "defer_for_posting_limits", change_destination)
    monkeypatch.setattr(uploaders, "publish", lambda *_: pytest.fail("unapproved destination"))
    assert not pipeline.publish_post(db, post)
    assert post.status == "approval" and post.tg_message
    assert not post.scheduled_at and not post.attempts and not post.direct_options


def test_removed_destination_cannot_receive_legacy_queue_entries_or_failed_retries(db, video, monkeypatch):
    ch, acc, item = video
    scheduled = add_post(db, ch, acc, item.raw_path)
    failed = add_post(db, ch, acc, item.raw_path, status="failed")
    with SessionLocal() as other:
        other.get(Channel, ch.id).targets = []
        other.commit()
    monkeypatch.setattr(uploaders, "publish", lambda *_: pytest.fail("removed destination"))
    assert not pipeline.schedule_post(db, failed, at=now(), restart=True)
    assert not pipeline.publish_post(db, scheduled)
    assert scheduled.status == "skipped" and not scheduled.attempts
    assert failed.status == "failed"


def test_destination_removal_after_preflight_cancels_claim(db, video, monkeypatch):
    ch, acc, item = video
    post = add_post(db, ch, acc, item.raw_path)

    def remove_during_checks(*_):
        with SessionLocal() as other:
            other.get(Channel, ch.id).targets = []
            other.commit()
        return False

    monkeypatch.setattr(pipeline, "defer_for_posting_limits", remove_during_checks)
    monkeypatch.setattr(uploaders, "publish", lambda *_: pytest.fail("stale destination"))
    assert not pipeline.publish_post(db, post)
    assert not post.attempts
    assert not pipeline.publish_post(db, post)
    assert post.status == "skipped"


def test_manual_retry_rechecks_destination_after_booking(db, video, monkeypatch):
    ch, acc, item = video
    post = add_post(db, ch, acc, item.raw_path, status="failed")

    def change_during_booking(*_):
        with SessionLocal() as other:
            other.get(Channel, ch.id).targets = []
            other.commit()
        return now() + 1200

    monkeypatch.setattr(pipeline, "next_post_slot", change_during_booking)
    assert pipeline.schedule_post(db, post, restart=True) == 0
    db.refresh(post)
    assert post.status == "failed"


@pytest.mark.parametrize("uncertain", [False, True])
def test_destination_removed_during_upload_keeps_failure_without_retry(db, video, monkeypatch, uncertain):
    ch, acc, item = video
    post = add_post(db, ch, acc, item.raw_path)

    def remove_during_upload(*_):
        with SessionLocal() as other:
            other.get(Channel, ch.id).targets = []
            other.commit()
        raise uploaders.UploadError("Network failure", uncertain=uncertain)

    monkeypatch.setattr(uploaders, "publish", remove_during_upload)
    assert not pipeline.publish_post(db, post)
    assert post.status == "failed" and post.needs_review is uncertain
    assert "Network failure" in post.error
    assert not pipeline.schedule_post(db, post, at=now(), checked=True)
