"""Retention is per source video, including all parts and destinations."""

import os

import pytest

from app import core, jobs, pipeline
from app.models import Clip, Item, Post
from tests.test_flow import make_channel

DAY = 86400
TS = 1_800_000_000
OLD = TS - 30 * DAY


@pytest.fixture()
def media(db, tmp_path, monkeypatch):
    monkeypatch.setattr(pipeline, "now", lambda: TS)
    core.put(db, "keep_days", "2")
    channel, accounts = make_channel(db, accounts=2)

    def create(name, **values):
        path = tmp_path / name
        path.write_bytes(b"source")
        item = Item(channel_id=channel.id, source_vid=name, status="done", raw_path=str(path),
                    created_at=OLD)
        db.add(item)
        db.flush()
        files = [path]
        for part in (1, 2):
            clip_path = tmp_path / f"{name}-{part}.mp4"
            thumb = clip_path.with_suffix(".jpg")
            clip_path.touch()
            thumb.touch()
            files.extend((clip_path, thumb))
            clip = Clip(item_id=item.id, path=str(clip_path), thumb=str(thumb), part=part,
                        parts=2, created_at=OLD)
            db.add(clip)
            db.flush()
            for account in accounts:
                data = {"status": "published", "created_at": OLD}
                if part == 2 and account == accounts[1]:
                    data.update(values)
                post = Post(channel_id=channel.id, clip_id=clip.id, account_id=account.id, **data)
                db.add(post)
        db.commit()
        return post, files

    return create


@pytest.mark.parametrize("state", [
    {"status": "approval"}, {"status": "scheduled"}, {"status": "publishing"},
    {"status": "failed", "needs_review": True},
    {"status": "failed", "error": "Check the platform BEFORE RETRYING."},
])
def test_one_unsettled_post_protects_all_parts_until_skipped(db, media, state):
    post, files = media("active", **state)
    _, others = media("ordinary", status="failed", error="failed", scheduled_at=OLD)
    assert pipeline.cleanup(db) == len(others)
    assert all(p.exists() for p in files) and not any(p.exists() for p in others)
    post.status = "skipped"
    db.commit()
    assert pipeline.cleanup(db) == len(files)
    assert not any(p.exists() for p in files)
    assert pipeline.cleanup(db) == 0
    assert db.query(Post).count() == 8 and db.query(Item).count() == 2


@pytest.mark.parametrize("status", ["failed", "draft"])
def test_tiktok_reconciliation_has_time_to_complete(db, media, status):
    post, files = media("waiting", status=status, tiktok_publish_id="upload-1",
                        tiktok_check_at=TS - 1, tiktok_check_until=TS + 1)
    assert pipeline.cleanup(db) == 0
    post.tiktok_check_until = TS
    db.commit()
    assert pipeline.cleanup(db) == len(files)


def test_recent_work_on_old_items_gets_a_finite_retention_window(db, media, monkeypatch):
    media("failed", status="failed", scheduled_at=TS - 10)
    media("confirmed", published_at=TS - 10)
    media("checked", status="failed", tiktok_checked_at=TS - 10)
    post, _ = media("render")
    post.clip.created_at = TS - 10
    db.commit()
    assert pipeline.cleanup(db) == 0
    monkeypatch.setattr(pipeline, "now", lambda: TS + 2 * DAY)
    assert pipeline.cleanup(db) == 20


def test_cleanup_handles_raw_only_and_unremovable_files(db, media, tmp_path, caplog):
    post, files = media("old")
    raw = tmp_path / "raw-only"
    raw.touch()
    blocked = tmp_path / "directory"
    blocked.mkdir()
    db.add_all([Item(channel_id=post.channel_id, source_vid="source", status="failed",
                     created_at=OLD, raw_path=str(raw)),
                Item(channel_id=post.channel_id, source_vid="invalid", status="failed",
                     created_at=OLD, raw_path=str(blocked))])
    db.commit()
    expired = core.debug_dir() / "old.png"
    recent = core.debug_dir() / "recent.png"
    for shot, ts in ((expired, OLD), (recent, TS)):
        shot.touch()
        os.utime(shot, (ts, ts))
    files[-1].unlink()
    jobs.job_cleanup(db)
    assert blocked.is_dir() and not raw.exists() and not any(p.exists() for p in files)
    assert recent.is_file() and not expired.exists()
    assert "could not remove 1" in caplog.text
