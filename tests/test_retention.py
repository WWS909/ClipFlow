"""Card deadlines and actual cleanup must agree, even when the queue changes mid-scan."""

from pathlib import Path

import pytest
from sqlalchemy import event, text

from app import core, db as dbmod, montage, pipeline, retention, uploaders
from app.db import SessionLocal
from app.models import Clip, Item, Post
from tests.test_flow import make_channel

TS = 1_800_000_000
DAY = 86400
OLD = TS - 90 * DAY


@pytest.fixture
def source(db, tmp_path, monkeypatch):
    monkeypatch.setattr(pipeline, "now", lambda: TS)
    core.put(db, "keep_days", "2")
    channel, (account,) = make_channel(db, kind="manual")
    path = tmp_path / "original.mp4"
    path.write_bytes(b"original")
    item = Item(channel_id=channel.id, source_vid="example", status="done", raw_path=str(path),
                created_at=OLD, duration=20)
    db.add(item)
    db.commit()
    return item, channel, account, path


def add_part(db, source, part, **values):
    item, channel, account, path = source
    video = path.with_name(f"part-{part}.mp4")
    video.write_bytes(b"part")
    clip = Clip(item_id=item.id, part=part, path=str(video), created_at=OLD)
    db.add(clip)
    db.flush()
    post = Post(channel_id=channel.id, account_id=account.id, clip_id=clip.id, created_at=OLD, **values)
    db.add(post)
    db.commit()
    return post


@pytest.mark.parametrize("field", ["published_at", "scheduled_at", "tiktok_sent_at", "tiktok_checked_at"])
def test_same_cutoff_second_in_card_and_sweeper(db, source, monkeypatch, field):
    item, _, _, path = source
    add_part(db, source, 1, status="published", published_at=OLD)
    add_part(db, source, 2, status="failed", **{field: TS - 2 * DAY})
    assert pipeline.retention_info(db, item.id) == {"keep_days": 2, "after": TS + 1, "reason": "retention"}
    assert pipeline.cleanup(db) == 0 and path.exists()
    monkeypatch.setattr(pipeline, "now", lambda: TS + 1)
    assert pipeline.retention_info(db, item.id) == {"keep_days": 2, "after": TS + 1, "reason": "eligible"}
    assert pipeline.cleanup(db) == 3 and not path.exists()
    assert pipeline.retention_info(db, item.id + 1) is None


def test_review_overrides_queue_and_keeps_every_part_after_timeout(db, source):
    item, channel, _, path = source
    channel.enabled = False
    core.put(db, "paused", "1")
    queued = add_part(db, source, 1, status="scheduled", scheduled_at=OLD)
    failed = add_part(db, source, 2, status="failed", needs_review=True, tiktok_publish_id="pending",
                      tiktok_check_at=OLD, tiktok_check_until=TS - 1)
    assert pipeline.retention_info(db, item.id) == {"keep_days": 2, "after": 0, "reason": "review"}
    assert pipeline.cleanup(db) == 0
    failed.status = "skipped"
    db.commit()
    assert pipeline.retention_info(db, item.id) == {"keep_days": 2, "after": 0, "reason": "queue"}
    assert pipeline.cleanup(db) == 0 and path.exists()
    queued.status = "skipped"
    db.commit()
    assert pipeline.retention_info(db, item.id)["reason"] == "eligible"
    assert pipeline.cleanup(db) == 3


def test_active_inbox_check_has_no_fixed_deletion_date(db, source):
    item, *_ = source
    draft = add_part(db, source, 1, status="draft", tiktok_publish_id="submitted",
                     tiktok_check_at=TS - 1, tiktok_check_until=TS + 600)
    assert pipeline.retention_info(db, item.id)["reason"] == "review"
    assert pipeline.cleanup(db) == 0
    draft.tiktok_check_until = TS
    draft.tiktok_checked_at = TS
    db.commit()
    assert pipeline.retention_info(db, item.id)["after"] == TS + 2 * DAY + 1
    assert pipeline.cleanup(db) == 0


@pytest.mark.parametrize("failure", ["failed", "skipped"])
def test_long_wait_before_terminal_processing_outcome_preserves_manual_file(db, source, sent, monkeypatch, failure):
    item, channel, _, path = source
    item.status = "new"
    if failure == "skipped":
        channel.max_duration = 5
    db.commit()

    def fail(*args, **kwargs):
        raise montage.MontageError("invalid input")

    monkeypatch.setattr(montage, "render", fail)
    assert pipeline.retention_info(db, item.id) == {"keep_days": 2, "after": 0, "reason": "processing"}
    assert not pipeline.process_item(db, item)
    assert item.status == failure
    assert item.last_attempt_at == TS and item.retry_at == 0
    assert pipeline.retention_info(db, item.id) == {
        "keep_days": 2, "after": TS + 2 * DAY + 1, "reason": "retention"}
    assert pipeline.cleanup(db) == 0 and path.exists()
    assert pipeline.retry_item(db, item, (failure,))
    assert (item.status, item.attempts, item.retry_at) == ("new", 0, 0)
    assert pipeline.next_item(db).id == item.id
    assert pipeline.retention_info(db, item.id)["after"] == 0


@pytest.mark.parametrize("change", ["retry", "approval", "keep_days"])
def test_cleanup_rechecks_pending_batch_after_editor_change(db, source, monkeypatch, change):
    item, *_rest, path = source
    if change == "retry":
        item.status = "failed"
        db.commit()
    remove = retention._remove_batch

    def before_removal(session, ids, *args):
        with SessionLocal() as editor:
            if change == "retry":
                assert pipeline.retry_item(editor, editor.get(Item, item.id))
            elif change == "approval":
                add_part(editor, source, 1, status="approval")
            else:
                core.put(editor, "keep_days", "91")
        remove(session, ids, *args)

    monkeypatch.setattr(retention, "_remove_batch", before_removal)
    assert pipeline.cleanup(db) == 0
    assert path.is_file()


def test_bulk_cleanup_bounds_queries_and_does_not_lock_missing_media(db, source, tmp_path):
    item, *_ = source
    records = []
    for number in range(205):
        path = tmp_path / f"{number}.mp4"
        path.touch()
        records.append(Item(channel_id=item.channel_id, source_vid=str(number), status="done",
                            raw_path=str(path), created_at=OLD))
    db.add_all(records)
    db.commit()
    statements = []

    def count(conn, cursor, sql, *args):
        statements.append(sql)

    engine = db.get_bind()
    event.listen(engine, "before_cursor_execute", count)
    try:
        assert pipeline.cleanup(db) == 206
        assert len(statements) <= 24
        statements.clear()
        assert pipeline.cleanup(db) == 0
        assert len(statements) <= 2
    finally:
        event.remove(engine, "before_cursor_execute", count)
    assert not any(Path(record.raw_path).exists() for record in records)


def test_terminal_upload_failure_gets_full_window_after_months_paused(db, source, monkeypatch, sent):
    item, *_ = source
    post = add_part(db, source, 1, status="scheduled", scheduled_at=OLD)

    def fail(*args):
        raise uploaders.UploadError("Video rejected", retry=False)

    monkeypatch.setattr(uploaders, "publish", fail)
    assert not pipeline.publish_post(db, post)
    db.refresh(item)
    assert item.last_attempt_at == TS and item.retry_at == 0
    assert post.status == "failed" and not post.needs_review and post.scheduled_at == OLD
    assert pipeline.retention_info(db, item.id)["after"] == TS + 2 * DAY + 1
    assert pipeline.cleanup(db) == 0
    monkeypatch.setattr(pipeline, "now", lambda: TS + 2 * DAY + 1)
    assert pipeline.cleanup(db) == 2


def test_existing_retry_is_unchanged_through_upgrade_and_restart(db, source):
    item, *_ = source
    item.status = "new"
    item.retry_at = TS + 300
    item.attempts = 1
    db.commit()
    db.execute(text("ALTER TABLE items DROP COLUMN last_attempt_at"))
    db.commit()
    dbmod.create_all()
    dbmod.create_all()
    db.refresh(item)
    assert item.last_attempt_at == 0 and item.retry_at == TS + 300 and item.attempts == 1
    assert pipeline.retention_info(db, item.id)["reason"] == "processing"
    assert pipeline.next_item(db) is None
    assert pipeline.cleanup(db) == 0
