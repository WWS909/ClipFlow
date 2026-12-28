"""Read-only weekly agenda. Days follow the scheduler's zone, including clock changes."""
from __future__ import annotations

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session, contains_eager, load_only

from . import core, direct, pipeline, safety, scheduler
from .models import Account, Channel, Clip, Item, Post, now

PLANNED = ("scheduled", "publishing", "failed")
SENT = ("published", "draft")
LATE_AFTER = 5 * 60


def local_timestamp(value: str, zone: ZoneInfo) -> int:
    """Reject nonexistent / ambiguous wall times instead of silently shifting the request."""
    local = datetime.strptime(value, "%Y-%m-%dT%H:%M")
    if not 1970 <= local.year <= 2100:
        raise ValueError("Date out of range")
    stamp = int(local.replace(tzinfo=zone).timestamp())
    if (datetime.fromtimestamp(stamp, zone).replace(tzinfo=None) != local
            or local.replace(tzinfo=zone, fold=1).timestamp() != stamp):
        raise ValueError("Invalid or repeated hour")
    return stamp


def wait_reason(enabled: bool, account: Account | None, earlier: bool) -> str:
    if not enabled:
        return "channel_paused"
    if account and account.paused:
        return "account_paused"
    if account and safety.cooling(account):
        return "cooldown"
    if account and account.status in pipeline.UNAVAILABLE_ACCOUNTS:
        return "checking" if account.status == "checking" else "account_check"
    return "previous_part" if earlier else ""


def week(db: Session, day: date | None, filters: list, offset: int, limit: int) -> dict:
    zone, stamp = core.tz(db), now()
    today = datetime.fromtimestamp(stamp, zone).date()
    selected = day or today
    monday = selected - timedelta(days=selected.weekday())
    dates = [monday + timedelta(days=i) for i in range(8)]
    starts = [scheduler.day_start(d, zone) for d in dates]
    days = [{"date": d.isoformat(), "total": 0, "counts": {}, "late": 0} for d in dates[:7]]
    # Once sent, count a post only on the actual publication / draft date.
    at = case((Post.status.in_(SENT), Post.published_at), else_=Post.scheduled_at)
    late = (Post.status == "scheduled") & (Post.scheduled_at <= stamp - LATE_AFTER)

    def matching(*cols):
        return (select(*cols).select_from(Post)
                .join(Channel, Channel.id == Post.channel_id)
                .join(Account, Account.id == Post.account_id)
                .join(Clip, Clip.id == Post.clip_id)
                .join(Item, Item.id == Clip.item_id)
                .where(*filters))

    def within(start, end):
        return ((Post.status.in_(PLANNED) & (Post.scheduled_at >= start) & (Post.scheduled_at < end))
                | (Post.status.in_(SENT) & (Post.published_at >= start) & (Post.published_at < end)))

    # Use local midnight boundaries in SQL. No per-day requests or truncation at a page limit.
    bucket = case(*[(at < bound, i) for i, bound in enumerate(starts[1:])]).label("day_index")
    summary = matching(bucket, Post.status, func.count(), func.sum(case((late, 1), else_=0))).where(
        at > 0, within(starts[0], starts[7])).group_by("day_index", Post.status)
    for index, status, count, overdue in db.execute(summary):
        days[index]["counts"][status] = count
        days[index]["total"] += count
        days[index]["late"] += overdue

    oldest = db.scalar(matching(func.min(Post.scheduled_at)).where(late, Post.scheduled_at > 0))
    index = selected.weekday()
    page = (matching(Post, Channel.name, Channel.enabled, Item.title, at, pipeline.waiting_for_part())
            .options(load_only(Post.id, Post.status, Post.account_id, Post.clip_id, Post.caption,
                               Post.youtube_heading, Post.error, Post.needs_review, Post.direct_options,
                               Post.tiktok_publish_id, Post.tiktok_check_at),
                     contains_eager(Post.account).load_only(
                         Account.id, Account.platform, Account.method, Account.api, Account.handle,
                         Account.name, Account.paused, Account.status, Account.cooldown_until),
                     contains_eager(Post.clip).load_only(Clip.id, Clip.part, Clip.parts))
            .where(at > 0, within(starts[index], starts[index + 1]))
            .order_by(at, Post.id).offset(offset).limit(limit))
    posts = []
    for p, channel, enabled, title, ts, earlier in db.execute(page):
        scheduled = p.status == "scheduled"
        posts.append({
            "id": p.id, "status": p.status, "at": ts, "channel": channel,
            "account": pipeline._account_label(p.account), "part": p.clip.part, "parts": p.clip.parts,
            "title": title or p.youtube_heading or p.caption.split("\n", 1)[0][:160],
            "late": scheduled and ts <= stamp - LATE_AFTER,
            "wait": wait_reason(enabled, p.account, earlier) if scheduled else "",
            "review": scheduled and direct.enabled(p.account) and not direct.approved(p),
            "needs_review": p.status == "failed" and pipeline.post_needs_review(p),
        })
    return {"days": days, "date": selected.isoformat(), "today": today.isoformat(),
            "oldest_late": datetime.fromtimestamp(oldest, zone).date().isoformat() if oldest else "",
            "tz": zone.key, "paused": core.get(db, "paused") == "1", "posts": posts}
