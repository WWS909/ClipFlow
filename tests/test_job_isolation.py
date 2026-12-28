"""A failed step should not starve another channel or poison its DB transaction."""
import pytest
from sqlalchemy import text

from app import core, db as dbmod, jobs, pipeline, uploaders
from app.models import Channel, Post, now
from tests.test_account_health import add_post
from tests.test_flow import make_channel


def test_failed_result_save_releases_account_and_keeps_an_unknown_upload(db, sent, monkeypatch, tmp_path):
    ch, (a, b) = make_channel(db, approval=False, accounts=2)
    file = tmp_path / "clip.mp4"
    file.write_bytes(b"local")
    unknown = add_post(db, ch, a, file, scheduled_at=now()-600)
    other = add_post(db, ch, b, file, scheduled_at=now()-500)
    def send(acc, job):
        if acc.id == a.id:
            job.on_tiktok_submit("pending-42")
        return uploaders.Result()
    record = pipeline.record_publication
    def fail_first(session, row, result):
        if row.id == unknown.id:
            raise IOError("simulated outage after delivery")
        record(session, row, result)
    monkeypatch.setattr(uploaders, "publish", send)
    monkeypatch.setattr(pipeline, "record_publication", fail_first)
    jobs._run(jobs.job_publish)
    db.expire_all()
    assert jobs.CURRENT["publish"] == ""
    assert f"Post #{unknown.id}" in jobs.STATE["job_publish"]["error"]
    assert unknown.status == "failed" and unknown.needs_review
    assert unknown.tiktok_publish_id == "pending-42" and pipeline.checking_tiktok(unknown)
    assert other.status == "published"
    assert not pipeline.due_posts(db)


def test_saved_delivery_survives_failure_in_notification(db, sent, monkeypatch, tmp_path):
    ch, (acc,) = make_channel(db, approval=False)
    file = tmp_path / "clip.mp4"
    file.write_bytes(b"sample")
    row = add_post(db, ch, acc, file, scheduled_at=now()-600)
    def fail(*args, **kwargs):
        raise RuntimeError("notification failed")
    monkeypatch.setattr(uploaders, "publish", lambda *_: uploaders.Result(url="https://example.org/demo"))
    monkeypatch.setattr(core, "event", fail)
    with pytest.raises(RuntimeError, match="notification failed"):
        pipeline.publish_post(db, row)
    db.refresh(row)
    assert row.status == "published" and not row.needs_review
    assert row.remote_url == "https://example.org/demo"
    assert not pipeline.publish_post(db, row)


def test_status_failure_does_not_cancel_queue_or_test_draft(db, sent, monkeypatch, tmp_path):
    ch, (acc,) = make_channel(db, approval=False)
    path = tmp_path / "clip.mp4"
    path.write_bytes(b"demo")
    post = add_post(db, ch, acc, path, scheduled_at=now()-600)
    called = []
    def bad(session):
        session.execute(text("UPDATE posts SET status='skipped'"))
        raise RuntimeError("internal status service exception")
    monkeypatch.setattr(pipeline, "reconcile_tiktok", bad)
    monkeypatch.setattr(jobs.channel_checks, "send_next", lambda _: called.append("checked"))
    monkeypatch.setattr(uploaders, "publish", lambda *_: uploaders.Result())
    jobs._run(jobs.job_publish)
    assert called == ["checked"] and "TikTok status" in jobs.STATE["job_publish"]["error"]
    db.refresh(post)
    assert post.status == "published"
    monkeypatch.setattr(pipeline, "reconcile_tiktok", lambda _: None)
    jobs._run(jobs.job_publish)
    assert not jobs.STATE["job_publish"]["error"]


def test_poll_exception_preserves_other_channels_and_honours_intervals(db, monkeypatch):
    channels = [Channel(source_kind="youtube", name=name) for name in ["One", "Two", "Three"]]
    db.add_all(channels)
    db.commit()
    calls = []
    def poll(session, channel):
        calls.append(channel.id)
        if channel.id == channels[0].id:
            channel.name = "Unsaved"
            raise RuntimeError("private details")
        channel.polled_at = now()
        session.commit()
        return 1
    monkeypatch.setattr(pipeline, "poll_channel", poll)
    assert pipeline.poll_due(db) == 2
    db.refresh(channels[0])
    assert channels[0].name == "One"
    assert "RuntimeError" in channels[0].poll_error and "private" not in channels[0].poll_error
    assert pipeline.poll_due(db) == 0 and len(calls) == 3


def test_account_checks_continue_after_failed_step(db, monkeypatch):
    _, accounts = make_channel(db, accounts=3)
    accounts[-1].paused = True
    db.commit()
    ids = []
    def check(session, account):
        ids.append(account.id)
        if len(ids) == 1:
            raise ValueError("private")
    monkeypatch.setattr(jobs, "check_account", check)
    jobs._run(jobs.job_accounts)
    assert set(ids) == {a.id for a in accounts[:2]}
    assert "ValueError" in jobs.STATE["job_accounts"]["error"]
    assert "private" not in jobs.STATE["job_accounts"]["error"]


def test_immediate_column_upgrade_preserves_old_booking(db):
    ch, (acc,) = make_channel(db)
    stamp = now()+86400
    booking = add_post(db, ch, acc, scheduled_at=stamp)
    db.execute(text("ALTER TABLE posts DROP COLUMN immediate_until"))
    db.commit()
    dbmod.create_all()
    dbmod.create_all()
    db.refresh(booking)
    assert booking.scheduled_at == stamp and booking.immediate_until == 0
    assert db.query(Post).count() == 1
