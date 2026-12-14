"""
Numbers of published posts and the daily report.

Views, likes and comments are read from the public page of every published
post through yt-dlp — the same for TikTok and YouTube, no keys. Fresh posts
are read every few hours, older ones twice a day, for three weeks.

The summary groups them by day, channel, account and banner variant (the
A/B test from the montage preset). Once a day, at the chosen hour, the
owners (or each profile's group) get a short report.
"""

from __future__ import annotations

import json
import time
from collections import defaultdict
from datetime import datetime, timedelta

from sqlalchemy import case, func, or_, select, update
from sqlalchemy.orm import Session

from . import core, sources, tg
from .models import Account, Asset, Channel, Item, Post, Profile, now

FRESH, OLD, KEEP = 2 * 3600, 12 * 3600, 21 * 86400


def due(db: Session, limit: int = 25, *, profile_ids: list[int] | None = None,
        force: bool = False) -> list[Post]:
    t = now()
    attempted = case((Post.stats_attempt_at > 0, Post.stats_attempt_at), else_=Post.stats_at)
    q = select(Post).where(Post.status == "published", Post.remote_url != "",
                           Post.published_at > t - KEEP)
    if profile_ids is not None:
        q = q.join(Channel).where(Channel.profile_id.in_(profile_ids))
    if force:
        q = q.where(attempted <= t - 300)
    else:
        q = q.where(or_(attempted <= t - OLD,
                        (Post.published_at > t - 2 * 86400) & (attempted <= t - FRESH)))
    return list(db.scalars(q.order_by(attempted, Post.id).limit(limit)))


def _count(value) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, str) and value.isascii() and value.isdigit() and len(value) <= 18:
        return int(value)
    return None


def refresh(db: Session, limit: int = 25, pause: float = 2.0, *,
            profile_ids: list[int] | None = None, force: bool = False) -> int:
    done = 0
    for p in due(db, limit, profile_ids=profile_ids, force=force):
        ts = now()
        claim = db.execute(update(Post).where(
            Post.id == p.id, Post.status == "published", Post.stats_attempt_at == p.stats_attempt_at
        ).values(stats_attempt_at=ts))
        db.commit()
        if not claim.rowcount:
            continue
        try:
            info = sources.video_info(p.remote_url)
            if info.get("availability") in ("private", "unlisted", "subscriber_only", "premium_only"):
                p.track_reach = False
            views = _count(info.get("view_count"))
            if views is not None:
                p.views, p.stats_at = views, ts
                if p.day_views < 0 and 86400 <= ts - p.published_at < 36 * 3600:
                    p.day_views = views
                for field in ("like", "comment"):
                    value = _count(info.get(field + "_count"))
                    if value is not None:
                        setattr(p, field + "s", value)
                done += 1
        except sources.SourceError:
            pass  # Preserve the last successful observation.
        db.commit()
        if pause:
            time.sleep(pause)
    from . import safety
    safety.check_reach(db, profile_ids)
    return done


def _day(ts: int, tz) -> str:
    return datetime.fromtimestamp(ts, tz).strftime("%Y-%m-%d")


def summary(db: Session, days: int = 7, profile_ids: list[int] | None = None) -> dict:
    tz = core.tz(db)
    since = now() - days * 86400
    q = select(Post, Channel).join(Channel, Post.channel_id == Channel.id).where(
        Post.status == "published", Post.published_at >= since)
    if profile_ids is not None:
        q = q.where(Channel.profile_id.in_(profile_ids))
    rows = db.execute(q).all()
    by_day = defaultdict(lambda: {"posts": 0, "views": 0})
    start = datetime.fromtimestamp(since, tz).date()
    for i in range(days + 1):
        by_day[(start + timedelta(days=i)).strftime("%Y-%m-%d")]
    by_channel = defaultdict(lambda: {"posts": 0, "views": 0, "likes": 0})
    by_account = defaultdict(lambda: {"posts": 0, "views": 0, "likes": 0})
    by_banner = defaultdict(lambda: {"posts": 0, "views": 0})
    names_ch, names_acc = {}, {}
    total = {"posts": 0, "views": 0, "likes": 0, "comments": 0}
    for post, ch in rows:
        d = by_day[_day(post.published_at, tz)]
        d["posts"] += 1
        d["views"] += post.views
        for bucket, key in ((by_channel, ch.id), (by_account, post.account_id)):
            bucket[key]["posts"] += 1
            bucket[key]["views"] += post.views
            bucket[key]["likes"] += post.likes
        names_ch[ch.id] = ch.name
        clip = post.clip
        if clip is not None and clip.banner_asset:
            by_banner[clip.banner_asset]["posts"] += 1
            by_banner[clip.banner_asset]["views"] += post.views
        total["posts"] += 1
        total["views"] += post.views
        total["likes"] += post.likes
        total["comments"] += post.comments
    for acc in db.scalars(select(Account).where(Account.id.in_(list(by_account) or [0]))).all():
        names_acc[acc.id] = f"{'TikTok' if acc.platform == 'tiktok' else 'YouTube'} {acc.handle or acc.name}"
    banners = {a.id: a.name for a in db.scalars(select(Asset).where(Asset.id.in_(list(by_banner) or [0]))).all()}
    top = sorted(rows, key=lambda r: r[0].views, reverse=True)[:5]

    def item_title(post: Post) -> str:
        clip = post.clip
        item = db.get(Item, clip.item_id) if clip else None
        return (item.title if item else "") or post.caption.split("\n")[0]
    return {
        "days": days, "total": total,
        "by_day": [{"day": k, **v} for k, v in sorted(by_day.items()) if k >= start.strftime("%Y-%m-%d")],
        "channels": sorted(({"id": k, "name": names_ch.get(k, "?"), **v} for k, v in by_channel.items()),
                           key=lambda x: -x["views"]),
        "accounts": sorted(({"id": k, "name": names_acc.get(k, "?"), **v} for k, v in by_account.items()),
                           key=lambda x: -x["views"]),
        "banners": sorted(({"id": k, "name": banners.get(k, f"#{k}"), "posts": v["posts"],
                            "avg_views": round(v["views"] / v["posts"]) if v["posts"] else 0}
                           for k, v in by_banner.items()), key=lambda x: -x["avg_views"]),
        "top": [{"id": p.id, "title": item_title(p), "views": p.views, "likes": p.likes, "url": p.remote_url}
                for p, _c in top],
    }


# ------------------------------------------------------------------ the daily report
def _numbers(db: Session, profile_ids: list[int] | None, shared: bool = False) -> dict:
    """shared: this report also covers channels not yet given a profile."""
    t = now()
    scope = Channel.profile_id.in_(profile_ids or [0])
    if shared:
        scope = scope | Channel.profile_id.is_(None)

    def count(*where) -> int:
        q = select(func.count(Post.id)).join(Channel, Post.channel_id == Channel.id).where(*where)
        if profile_ids is not None:
            q = q.where(scope)
        return db.scalar(q) or 0
    views_q = select(func.coalesce(func.sum(Post.views), 0)).join(Channel, Post.channel_id == Channel.id) \
        .where(Post.status == "published")
    if profile_ids is not None:
        views_q = views_q.where(scope)
    return {"published": count(Post.status == "published", Post.published_at >= t - 86400),
            "failed": count(Post.status == "failed", Post.created_at >= t - 86400),
            "scheduled": count(Post.status == "scheduled"), "approval": count(Post.status == "approval"),
            "views_total": int(db.scalar(views_q) or 0)}


def report_targets(db: Session) -> list[tuple[int, list[int] | None, str]]:
    """(chat, profile ids, title) for every report to send; the common group's
    entry comes last and also covers channels without a profile."""
    out = []
    common = core.get_int(db, "group_id", 0)
    profs = db.scalars(select(Profile).order_by(Profile.sort, Profile.id)).all()
    shared = [p.id for p in profs if not p.group_id]
    for p in profs:
        if p.group_id:
            out.append((p.group_id, [p.id], p.name))
    if shared:
        title = "" if len(profs) < 2 else ", ".join(p.name for p in profs if not p.group_id)
        if common:
            out.append((common, shared, title))
        else:
            from .config import settings as env
            out += [(o, shared, title) for o in sorted(env.owner_ids)]
    return out


def daily_report(db: Session, force: bool = False) -> int:
    hour = core.get_int(db, "report_hour", 21)
    if hour < 0 or hour > 23:
        return 0                                # -1 = no reports
    local = datetime.now(core.tz(db))
    today = local.strftime("%Y-%m-%d")
    if not force and (local.hour != hour or core.get(db, "report_sent") == today):
        return 0
    try:
        snaps = json.loads(core.get(db, "report_views") or "{}")
    except ValueError:
        snaps = {}
    lang = core.lang(db)
    sent = 0
    texts: dict[str, str] = {}
    for chat, ids, title in report_targets(db):
        key = ",".join(map(str, ids or []))
        if key in texts:
            if tg.send(chat, texts[key]).get("ok"):
                sent += 1
            continue
        n = _numbers(db, ids, shared=bool(ids) and not db.get(Profile, ids[0]).group_id)
        gained = max(0, n["views_total"] - int(snaps.get(key, n["views_total"])))
        snaps[key] = n["views_total"]
        text = texts[key] = core.t(lang, "report", profile=f" · {title}" if title else "", published=n["published"],
                      failed=n["failed"], views=f"{gained:,}".replace(",", " "),
                      scheduled=n["scheduled"], approval=n["approval"])
        if tg.send(chat, text).get("ok"):
            sent += 1
    core.put(db, "report_views", json.dumps(snaps))
    core.put(db, "report_sent", today)
    return sent
