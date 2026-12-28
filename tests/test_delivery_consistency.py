"""Delivery checks use synthetic timestamps, a local file and no real platforms."""
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime, timezone
from threading import Barrier, Event

import pytest

from app import core, pipeline, scheduler, uploaders
from app.db import SessionLocal
from app.models import Account, Channel, ChannelCheck, Clip, Post
from tests.test_account_health import add_post
from tests.test_flow import make_channel

DAY = 86400
MIDDAY = int(datetime(2026, 12, 28, 12, tzinfo=timezone.utc).timestamp())


@pytest.fixture()
def route(db, sent, monkeypatch, tmp_path):
    ch, (acc,) = make_channel(db, approval=False)
    core.put(db, "timezone", "UTC")
    clip = tmp_path / "post.mp4"
    clip.write_bytes(b"sample")
    monkeypatch.setattr(pipeline, "now", lambda: MIDDAY)
    monkeypatch.setattr(uploaders, "publish", lambda *_: pytest.fail("unexpected send"))
    return ch, acc, clip


def test_restart_rebooks_missed_window_around_future_reservation(db, route):
    ch, acc, file = route
    ch.schedule = {**ch.schedule, "windows": ["09:00-11:30"], "gap": 30}
    opening = MIDDAY + 21 * 3600
    missed = add_post(db, ch, acc, file, scheduled_at=MIDDAY - 3600)
    reserved = add_post(db, ch, acc, file, scheduled_at=opening)
    pipeline.recover(db)
    assert pipeline.due_posts(db) == [missed]
    assert not pipeline.publish_post(db, missed)
    assert missed.scheduled_at == opening + 1800 and missed.attempts == 0
    assert reserved.scheduled_at == opening and not pipeline.due_posts(db)


@pytest.mark.parametrize("elapsed", [0, 299, 300, 3600])
def test_user_now_has_a_short_window_even_after_restart(db, route, monkeypatch, elapsed):
    ch, acc, file = route
    ch.schedule = {**ch.schedule, "windows": ["14:00-16:00"]}
    post = add_post(db, ch, acc, file, status="approval")
    assert pipeline.schedule_post(db, post, at=MIDDAY)
    monkeypatch.setattr(pipeline, "now", lambda: MIDDAY + elapsed)
    pipeline.recover(db)
    if elapsed < 300:
        monkeypatch.setattr(uploaders, "publish", lambda *_: uploaders.Result())
        assert pipeline.publish_post(db, post)
        assert post.status == "published" and post.immediate_until == 0
    else:
        assert not pipeline.publish_post(db, post)
        assert post.status == "scheduled" and post.scheduled_at == MIDDAY + 7200
        assert not post.immediate_until and not post.attempts


def test_now_cannot_override_a_new_rolling_limit(db, route):
    ch, acc, file = route
    ch.schedule = {**ch.schedule, "windows": ["14:00-16:00"]}
    post = add_post(db, ch, acc, file, status="approval")
    assert pipeline.schedule_post(db, post, at=MIDDAY)
    acc.options = {"per_day": 1}
    add_post(db, ch, acc, file, status="draft", published_at=MIDDAY - 960)
    assert not pipeline.publish_post(db, post)
    assert post.scheduled_at == MIDDAY + DAY + 7200 and not post.immediate_until


def test_source_delay_added_after_booking_is_honoured(db, route):
    ch, acc, file = route
    post = add_post(db, ch, acc, file, scheduled_at=MIDDAY)
    post.clip.item.published_at = MIDDAY - 45 * 60
    ch.schedule = {**ch.schedule, "delay": 120}
    db.commit()
    assert not pipeline.publish_post(db, post)
    assert post.scheduled_at == MIDDAY + 75 * 60


def test_upload_retry_reads_new_channel_hours_and_expires_now(db, route, monkeypatch):
    ch, acc, file = route
    post = add_post(db, ch, acc, file, status="approval")
    assert pipeline.schedule_post(db, post, at=MIDDAY)

    def temporary_failure(*_):
        with SessionLocal() as other:
            other.get(Channel, ch.id).schedule = {**ch.schedule, "windows": ["20:00-22:00"]}
            other.commit()
        raise uploaders.UploadError("Temporary failure")

    monkeypatch.setattr(uploaders, "publish", temporary_failure)
    assert not pipeline.publish_post(db, post)
    assert post.scheduled_at == MIDDAY + 8 * 3600 and post.attempts == 1
    assert not post.immediate_until


def test_deferral_exhaustion_requires_approval_and_never_falls_through(db, route, monkeypatch):
    ch, acc, file = route
    ch.schedule = {**ch.schedule, "windows": ["08:00-11:00"]}
    post = add_post(db, ch, acc, file, scheduled_at=MIDDAY - 7200)
    monkeypatch.setattr(scheduler, "next_slot", lambda *_a, **_k: 0)
    assert not pipeline.publish_post(db, post)
    assert post.status == "approval" and not post.scheduled_at and post.error and post.tg_message
    assert not pipeline.due_posts(db)


@pytest.mark.parametrize("kind", ["draft", "check"])
def test_planning_reads_earlier_submissions_when_gap_exceeds_two_days(db, route, kind):
    ch, acc, file = route
    ch.schedule = {**ch.schedule, "gap": 4 * 1440}
    stamp = MIDDAY - 3 * DAY + 8
    if kind == "check":
        db.add(ChannelCheck(id="b" * 32, channel_id=ch.id, started_by=111, url="demo",
                            account_id=acc.id, stage="done", sent_at=stamp))
    else:
        add_post(db, ch, acc, file, status="draft", published_at=stamp)
    post = add_post(db, ch, acc, file, status="approval")
    assert pipeline.next_post_slot(db, post) == MIDDAY + DAY + 60


def test_retry_with_missing_slot_recovered_to_approval(db, route):
    ch, acc, file = route
    post = add_post(db, ch, acc, file, attempts=1, scheduled_at=0)
    pipeline.recover(db)
    assert post.status == "approval" and post.error and not pipeline.due_posts(db)


@pytest.mark.parametrize("state", ["approval", "scheduled", "failed"])
def test_unresolved_remote_id_survives_timeout_until_checked(db, route, state):
    ch, acc, file = route
    acc.method = "api"
    post = add_post(db, ch, acc, file, status=state, scheduled_at=MIDDAY,
                    tiktok_publish_id="original", tiktok_check_at=MIDDAY - 300,
                    tiktok_check_until=MIDDAY - 20)
    pipeline.recover(db)
    assert post.status == "failed" and post.needs_review and not pipeline.checking_tiktok(post)
    assert not pipeline.schedule_post(db, post, at=MIDDAY)
    assert pipeline.schedule_post(db, post, at=MIDDAY, checked=True)
    pipeline.recover(db)
    assert post.status == "scheduled" and not post.needs_review and post.tiktok_check_at == 0


def test_active_upload_blocks_only_its_own_account(db, route, monkeypatch):
    ch, acc, file = route
    other = Account(name="Other", platform="youtube")
    ch.targets.append(other)
    db.commit()
    first = add_post(db, ch, acc, file, status="publishing")
    waiting = add_post(db, ch, acc, file, scheduled_at=MIDDAY)
    free = add_post(db, ch, other, file, scheduled_at=MIDDAY)
    assert pipeline.due_posts(db) == [free]
    assert not pipeline.publish_post(db, waiting) and waiting.attempts == 0
    first.status = "draft"
    first.published_at = MIDDAY
    db.commit()
    monkeypatch.setattr(uploaders, "publish", lambda *_: uploaders.Result())
    assert pipeline.publish_post(db, waiting)


def test_late_duplicate_completion_does_not_trigger_second_delivery(db, route, monkeypatch):
    ch, acc, file = route
    first = add_post(db, ch, acc, file, scheduled_at=MIDDAY)
    another = Post(channel_id=ch.id, account_id=acc.id, clip_id=first.clip_id, scheduled_at=MIDDAY)
    db.add(another)
    db.commit()

    def complete_in_another_worker(*_):
        with SessionLocal() as other:
            earlier = other.get(Post, first.id)
            earlier.status, earlier.published_at = "published", MIDDAY
            other.commit()
        return False

    monkeypatch.setattr(pipeline, "defer_for_posting_limits", complete_in_another_worker)
    assert not pipeline.publish_post(db, another)
    assert not pipeline.publish_post(db, another)
    assert another.status == "skipped" and another.attempts == 0


def test_later_part_rebooks_after_previous_part_holds_it_past_closing(db, route):
    ch, acc, file = route
    ch.schedule = {**ch.schedule, "windows": ["09:00-12:00"]}
    first = add_post(db, ch, acc, file, status="failed")
    first.clip.parts = 2
    later_clip = Clip(item_id=first.clip.item_id, part=2, parts=2, path=str(file))
    later = Post(channel_id=ch.id, account_id=acc.id, clip=later_clip, scheduled_at=MIDDAY - 600)
    db.add(later)
    db.commit()
    assert not pipeline.due_posts(db)
    first.status = "published"
    first.published_at = MIDDAY - 30
    db.commit()
    assert pipeline.due_posts(db) == [later]
    assert not pipeline.publish_post(db, later)
    assert later.scheduled_at == MIDDAY + 21 * 3600 and later.attempts == 0


def test_pause_preserves_pending_slot_until_resume(db, route):
    ch, acc, file = route
    ch.schedule = {**ch.schedule, "windows": ["08:00-10:00"]}
    post = add_post(db, ch, acc, file, scheduled_at=MIDDAY - 4 * 3600)
    core.put(db, "paused", "1")
    assert not pipeline.due_posts(db)
    assert not pipeline.publish_post(db, post)
    assert post.scheduled_at == MIDDAY - 4 * 3600 and not post.attempts
    core.put(db, "paused", "0")
    assert not pipeline.publish_post(db, post)
    assert post.scheduled_at == MIDDAY + 20 * 3600


def test_window_change_during_claim_does_not_spend_an_attempt(db, route, monkeypatch):
    ch, acc, file = route
    post = add_post(db, ch, acc, file, attempts=1, scheduled_at=MIDDAY)

    def change_window(*_):
        with SessionLocal() as other:
            other.get(Channel, ch.id).schedule = {**ch.schedule, "windows": ["19:00-21:00"]}
            other.commit()
        return False

    monkeypatch.setattr(pipeline, "defer_for_posting_limits", change_window)
    assert not pipeline.publish_post(db, post)
    assert post.scheduled_at == MIDDAY + 7 * 3600 and post.status == "scheduled" and post.attempts == 1


def test_concurrent_workers_reserve_only_one_video_per_account(db, route, monkeypatch):
    ch, acc, file = route
    posts = [add_post(db, ch, acc, file, scheduled_at=MIDDAY) for _ in range(2)]
    ready = Barrier(2)
    release = Event()
    calls = []

    def workers_ready(*_):
        ready.wait(timeout=10)
        return False

    def upload(account, job):
        calls.append(account.id)
        assert release.wait(timeout=15)
        return uploaders.Result()

    def run(post_id):
        with SessionLocal() as worker:
            return pipeline.publish_post(worker, worker.get(Post, post_id))

    monkeypatch.setattr(pipeline, "defer_for_posting_limits", workers_ready)
    monkeypatch.setattr(uploaders, "publish", upload)
    with ThreadPoolExecutor(max_workers=2) as pool:
        tasks = [pool.submit(run, p.id) for p in posts]
        try:
            done, _ = wait(tasks, timeout=12, return_when=FIRST_COMPLETED)
            assert len(done) == 1 and not done.pop().result()
        finally:
            release.set()
    assert sorted(t.result() for t in tasks) == [False, True]
    assert calls == [acc.id]
    db.expire_all()
    assert sorted((p.status, p.attempts) for p in posts) == [("published", 1), ("scheduled", 0)]


def test_two_single_approvals_reserve_distinct_times(db, route):
    ch, acc, file = route
    ch.schedule = {"windows": [], "per_day": 0, "gap": 45, "jitter": 0}
    db.commit()
    ids = [add_post(db, ch, acc, file, status="approval").id for _ in range(2)]
    start = Barrier(2)

    def approve(pid):
        with SessionLocal() as session:
            row = session.get(Post, pid)
            start.wait(timeout=10)
            return pipeline.schedule_post(session, row)

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(approve, ids)) == [MIDDAY + 60, MIDDAY + 46 * 60]


def test_booking_rechecks_a_competing_reservation(db, route, monkeypatch):
    ch, acc, file = route
    ch.schedule = {"windows": [], "per_day": 0, "gap": 30, "jitter": 0}
    db.commit()
    original = add_post(db, ch, acc, file, status="failed")
    other = add_post(db, ch, acc, file, status="approval")
    real = pipeline.next_post_slot
    choices = []

    def calculate(*args, **kwargs):
        slot = real(*args, **kwargs)
        choices.append(slot)
        if len(choices) == 1 and db.get_bind().dialect.name == "sqlite":
            # A separate writer can commit during the optimistic first read.
            with SessionLocal() as session:
                row = session.get(Post, other.id)
                row.status = "scheduled"
                row.scheduled_at = slot
                session.commit()
        return slot

    if db.get_bind().dialect.name == "postgresql":
        # PostgreSQL serializes the read and write with a transaction lock.
        other.status, other.scheduled_at = "scheduled", MIDDAY + 60
        db.commit()
    monkeypatch.setattr(pipeline, "next_post_slot", calculate)
    assert pipeline.schedule_post(db, original, restart=True) == MIDDAY + 31 * 60
    if db.get_bind().dialect.name == "sqlite":
        assert choices == [MIDDAY + 60, MIDDAY + 31 * 60]
