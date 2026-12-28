"""Per-source retention shared by the Mini App and the file sweeper."""

from __future__ import annotations

from pathlib import Path

from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.orm import Session

from . import core
from .models import Clip, ClipExport, Item, Post

DAY = 86400
HOLDS = ("", "queue", "review", "processing")


def days(db: Session) -> int:
    return max(1, core.get_int(db, "keep_days", 7))


def _policy(db: Session, ts: int):
    """One row per item. An outstanding post protects *all* parts and the raw file."""
    review = or_(
        and_(Post.status == "failed", or_(Post.needs_review.is_(True),
                                           Post.error.ilike("%before retrying.%"))),
        and_(Post.status.in_(("failed", "draft")), Post.tiktok_publish_id != "",
             Post.tiktok_check_at > 0, Post.tiktok_check_until > ts),
    )
    # MAX resolves competing reasons in a stable order across all destinations.
    editing = select(ClipExport.id).where(
        ClipExport.clip_id == Clip.id, ClipExport.status.in_(("queued", "rendering")),
        ClipExport.expires_at > ts).correlate(Clip).exists()
    hold = case((or_(Item.status.not_in(("done", "failed", "skipped")), editing), 3),
                (review, 2), (Post.status.in_(("approval", "scheduled", "publishing")), 1),
                else_=0)
    greatest = func.max if db.get_bind().dialect.name == "sqlite" else func.greatest
    # SQLite's scalar MAX returns NULL if any argument is NULL. Items without
    # clips and clips without posts still have their own retention window.
    activity = greatest(Item.created_at, Item.retry_at, Item.last_attempt_at,
                        func.coalesce(Clip.created_at, 0),
                        func.coalesce(Post.created_at, 0), func.coalesce(Post.published_at, 0),
                        func.coalesce(Post.tiktok_sent_at, 0), func.coalesce(Post.tiktok_checked_at, 0),
                        case((Post.status == "failed", Post.scheduled_at), else_=0))
    return (select(Item.id, func.max(hold).label("hold"), func.max(activity).label("activity"))
            .outerjoin(Clip, Clip.item_id == Item.id).outerjoin(Post, Post.clip_id == Clip.id)
            .group_by(Item.id))


def info(db: Session, iid: int, ts: int) -> dict | None:
    row = db.execute(_policy(db, ts).where(Item.id == iid)).one_or_none()
    if row is None:
        return None
    keep = days(db)
    # The existing sweeper uses a strict cutoff, including the boundary second.
    after = 0 if row.hold else row.activity + keep * DAY + 1
    reason = HOLDS[row.hold] or ("eligible" if ts >= after else "retention")
    return {"keep_days": keep, "after": after, "reason": reason}


def _files(db: Session, ts: int, cutoff: int, ids: set[int] | None = None):
    policy = _policy(db, ts).where(Item.created_at < cutoff)
    if ids is not None:
        policy = policy.where(Item.id.in_(ids))
    rows = policy.subquery()
    return (select(Item.id, Item.raw_path, Clip.path, Clip.thumb)
            .join(rows, rows.c.id == Item.id).outerjoin(Clip, Clip.item_id == Item.id)
            .where(rows.c.hold == 0, rows.c.activity < cutoff)
            .order_by(Item.id).execution_options(yield_per=200))


def _remove_batch(db: Session, ids: set[int], ts: int, cutoff: int, discard) -> None:
    """Guard against a retry or a new destination added during the first scan."""
    # A separate, short transaction releases locks after this batch without
    # committing the caller's work or invalidating its streaming cursor.
    with Session(db.get_bind()) as guard:
        if guard.get_bind().dialect.name == "sqlite":
            guard.connection().exec_driver_sql("BEGIN IMMEDIATE")
        else:
            # Lock parent rows against new children, then existing posts against
            # retries. Skip sources already claimed by a processing worker.
            ids = set(guard.scalars(select(Item.id).where(Item.id.in_(ids))
                                    .order_by(Item.id).with_for_update(skip_locked=True)))
            if not ids:
                return
            guard.execute(select(Clip.id).where(Clip.item_id.in_(ids)).order_by(Clip.id)
                          .with_for_update()).all()
            guard.execute(select(Post.id).join(Clip, Clip.id == Post.clip_id)
                          .where(Clip.item_id.in_(ids)).order_by(Post.id).with_for_update(of=Post)).all()
        # Respect a longer retention period chosen while scanning the history.
        cutoff = min(cutoff, ts - days(guard) * DAY)
        if cutoff <= 0:
            return
        previous = None
        for iid, raw, video, cover in guard.execute(_files(guard, ts, cutoff, ids)):
            if previous != iid and raw:
                discard(Path(raw))
            previous = iid
            for path in (video, cover):
                if path:
                    discard(Path(path))


def sweep(db: Session, ts: int, cutoff: int, discard) -> None:
    """Visit history in bounded batches. Already removed media requires no locks."""
    if cutoff <= 0:
        return
    ids = set()
    previous = None
    for iid, raw, video, cover in db.execute(_files(db, ts, cutoff)):
        if iid == previous:
            continue
        try:
            if not any(path and Path(path).exists() for path in (raw, video, cover)):
                continue
        except OSError:
            pass  # Let the normal unlink path count and report the failure.
        ids.add(iid)
        previous = iid
        if len(ids) == 100:
            _remove_batch(db, ids, ts, cutoff, discard)
            ids.clear()
    if ids:
        _remove_batch(db, ids, ts, cutoff, discard)
