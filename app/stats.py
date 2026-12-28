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

import csv
import json
import time
from collections import defaultdict
from datetime import datetime, timedelta
from heapq import heappop, heappush
from io import BytesIO, TextIOWrapper

from sqlalchemy import case, func, or_, select, update
from sqlalchemy.orm import Session

from . import core, sources, tg
from .models import Account, Asset, Channel, Clip, Item, Post, Profile, now

FRESH, OLD, KEEP = 2 * 3600, 12 * 3600, 21 * 86400

VIEWS, LIKES, COMMENTS = 1, 2, 4
PLATFORMS = {"tiktok": "TikTok", "youtube": "YouTube"}
MEASURED = {"views": "measured", "likes": "likes_measured", "comments": "comments_measured"}
_SELECTED = object()


def _scope(q, profile_ids, platform, allowed_profiles):
    """Channel selection and account access are different for shared destinations."""
    if platform and platform not in PLATFORMS:
        raise ValueError("invalid platform")
    if profile_ids is not None:
        q = q.where(Channel.profile_id.in_(profile_ids))
    if allowed_profiles is _SELECTED:
        allowed_profiles = profile_ids
    elif allowed_profiles is not None:
        q = q.where(Channel.profile_id.in_(allowed_profiles))
    if allowed_profiles is not None:
        q = q.where(Account.profile_id.in_(allowed_profiles))
    return q.where(Account.platform == platform if platform else Account.platform.in_(PLATFORMS))


def due(db: Session, limit: int = 25, *, profile_ids: list[int] | None = None,
        force: bool = False, platform: str = "", allowed_profiles=_SELECTED) -> list[Post]:
    t = now()
    attempted = case((Post.stats_attempt_at > 0, Post.stats_attempt_at), else_=Post.stats_at)
    q = (select(Post).join(Channel, Channel.id == Post.channel_id).join(Account, Account.id == Post.account_id)
         .where(Post.status == "published", Post.remote_url != "", Post.published_at > t - KEEP,
                Post.published_at <= t))
    q = _scope(q, profile_ids, platform, allowed_profiles)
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
            profile_ids: list[int] | None = None, force: bool = False, platform: str = "",
            allowed_profiles=_SELECTED) -> int:
    done = 0
    for p in due(db, limit, profile_ids=profile_ids, force=force,
                 platform=platform, allowed_profiles=allowed_profiles):
        ts = now()
        # Preserve a legacy measured zero before replacing its matching attempt time.
        known = p.metrics_known or 0
        if p.stats_at and p.stats_at == p.stats_attempt_at:
            known |= VIEWS
        claim = db.execute(update(Post).where(
            Post.id == p.id, Post.status == "published", Post.stats_attempt_at == p.stats_attempt_at
        ).values(stats_attempt_at=ts, metrics_known=known))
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
                p.metrics_known |= VIEWS
                if p.day_views < 0 and 86400 <= ts - p.published_at < 36 * 3600:
                    p.day_views = views
                for field, bit in (("like", LIKES), ("comment", COMMENTS)):
                    value = _count(info.get(field + "_count"))
                    if value is not None:
                        setattr(p, field + "s", value)
                        p.metrics_known |= bit
                done += 1
        except sources.SourceError:
            pass  # Preserve the last successful observation.
        db.commit()
        if pause:
            time.sleep(pause)
    from . import safety
    if allowed_profiles is not _SELECTED and allowed_profiles is not None:
        profile_ids = allowed_profiles if profile_ids is None else list(set(profile_ids) & set(allowed_profiles))
    safety.check_reach(db, profile_ids)
    return done


def _day(ts: int, tz) -> str:
    return datetime.fromtimestamp(ts, tz).date().isoformat()


def metrics(row) -> tuple[int | None, int | None, int | None]:
    """Keep explicit zeros, including after a later failed measurement.

    Before the mask existed, a successful view check set both timestamps.
    Earlier releases could also set stats_at on failure. A legacy zero with
    no matching attempt and no confirmed observation is unknown.
    """
    known = row.metrics_known or 0
    views = known & VIEWS or (row.stats_at and (row.views or row.stats_at == row.stats_attempt_at))
    return (row.views if views else None,
            row.likes if known & LIKES or (row.likes or 0) > 0 else None,
            row.comments if known & COMMENTS or (row.comments or 0) > 0 else None)


def _period(db: Session, days: int, tz=None):
    """Today is included. Step by calendar dates before converting to instants."""
    if not 1 <= days <= 90:
        raise ValueError("days must be between 1 and 90")
    stamp = now()
    tz = tz or core.tz(db)
    today = datetime.fromtimestamp(stamp, tz).date()
    start = today - timedelta(days=days - 1)
    return tz, stamp, today, start, start - timedelta(days=days)


def _midnight(day, tz) -> int:
    return int(datetime.combine(day, datetime.min.time(), tzinfo=tz).timestamp())


def _published_query(q, start: int, stamp: int, profile_ids, platform, allowed_profiles):
    q = (q.select_from(Post).join(Channel, Channel.id == Post.channel_id)
         .join(Account, Account.id == Post.account_id).join(Clip, Clip.id == Post.clip_id)
         .join(Item, (Item.id == Clip.item_id) & (Item.channel_id == Post.channel_id))
         .where(Post.status == "published", Post.published_at.between(start, stamp)))
    return _scope(q, profile_ids, platform, allowed_profiles)


def week_views(db: Session, profile_ids: list[int] | None = None, *, allowed_profiles=_SELECTED,
               tz=None) -> tuple[int, int]:
    """A single aggregate with the same date range, visibility and view coverage as summary."""
    tz, stamp, _, start, _ = _period(db, 7, tz)
    observed = ((Post.metrics_known.op("&")(VIEWS) != 0) |
                ((Post.stats_at > 0) & ((Post.views > 0) | (Post.stats_at == Post.stats_attempt_at))))
    q = select(func.coalesce(func.sum(Post.views), 0), func.count(Post.id)).where(observed)
    row = db.execute(_published_query(q, _midnight(start, tz), stamp, profile_ids, "", allowed_profiles)).one()
    return int(row[0]), row[1]


def _published(start: int, stamp: int, profile_ids, platform, allowed_profiles):
    # Project just the columns required by the report. No ORM object graph,
    # media, credentials, or lookup per post. Keep foreign banner names out.
    allowed = profile_ids if allowed_profiles is _SELECTED else allowed_profiles
    asset_match = Asset.id == Clip.banner_asset
    banner_id = Clip.banner_asset
    if allowed is not None:
        asset_match &= Asset.profile_id.in_(allowed)
        banner_id = Asset.id
    q = select(Post.id, Post.published_at, Post.remote_url, Post.stats_at, Post.stats_attempt_at,
               Post.metrics_known, Post.views, Post.likes, Post.comments, Post.channel_id,
               Channel.name.label("channel"), Post.account_id, Account.platform,
               Account.name.label("account"), Account.handle, Item.title, Post.youtube_heading,
               func.substr(Post.caption, 1, 500).label("caption"), Clip.part,
               banner_id.label("banner_id"), Asset.name.label("banner"))
    q = _published_query(q, start, stamp, profile_ids, platform, allowed_profiles)
    return q.outerjoin(Asset, asset_match).execution_options(yield_per=256)


def _title(row) -> str:
    heading = row.youtube_heading if row.platform == "youtube" else ""
    return heading or row.title or row.caption.partition("\n")[0] or f"#{row.id}"


def _account(row) -> str:
    return f"{PLATFORMS[row.platform]} {row.handle or row.account or '#' + str(row.account_id)}"


def _bucket() -> dict:
    return {"posts": 0, "views": 0, "likes": 0, "comments": 0, "measured": 0,
            "likes_measured": 0, "comments_measured": 0}


def _add(bucket, views, likes, comments) -> None:
    bucket["posts"] += 1
    for key, value in (("views", views), ("likes", likes), ("comments", comments)):
        if value is not None:
            bucket[key] += value
            bucket[MEASURED[key]] += 1


def _change(total: dict, previous: dict) -> dict:
    """A percent needs a nonzero base and comparable coverage."""
    changes = {}
    for field in ("posts", "views", "likes", "comments"):
        complete = field == "posts" or all(
            b["posts"] > 0 and b[MEASURED[field]] == b["posts"] for b in (total, previous))
        value = previous[field]
        changes[field] = round(100 * (total[field] - value) / value, 1) if value and complete else None
    return changes


def summary(db: Session, days: int = 7, profile_ids: list[int] | None = None,
            platform: str = "", *, allowed_profiles=_SELECTED) -> dict:
    """Latest cumulative metrics on posts published within each calendar period."""
    tz, stamp, today, start, previous_start = _period(db, days)
    boundary = _midnight(start, tz)
    q = _published(_midnight(previous_start, tz), stamp, profile_ids, platform, allowed_profiles)
    by_day = {(start + timedelta(days=i)).isoformat(): _bucket() for i in range(days)}
    channels, accounts, banners, platforms = (defaultdict(_bucket) for _ in range(4))
    total, previous = _bucket(), _bucket()
    top = []
    for row in db.execute(q):
        measures = metrics(row)
        if row.published_at < boundary:
            _add(previous, *measures)
            continue
        channel = channels[row.channel_id]
        account = accounts[row.account_id]
        channel.update(id=row.channel_id, name=row.channel)
        account.update(id=row.account_id, name=_account(row))
        for bucket in (total, by_day[_day(row.published_at, tz)], channel, account, platforms[row.platform]):
            _add(bucket, *measures)
        if row.banner_id:
            banner = banners[row.banner_id]
            banner.update(id=row.banner_id, name=row.banner or f"#{row.banner_id}")
            _add(banner, *measures)
        views, likes, comments = measures
        if views is None:
            continue
        # Tie-break on publication time then ID, keeping only the best five.
        key = (views, row.published_at, row.id)
        if len(top) < 5 or key > top[0][0]:
            entry = {"id": row.id, "title": _title(row), "views": views, "likes": likes, "comments": comments,
                     "url": row.remote_url, "account": account["name"], "platform": row.platform,
                     "published_at": row.published_at}
            heappush(top, (key, entry))
            if len(top) > 5:
                heappop(top)

    for b in banners.values():
        b["avg_views"] = round(b["views"] / b["measured"]) if b["measured"] else None

    def ranked(buckets, field="views"):
        return sorted(buckets.values(), key=lambda b: (not b["measured"], -(b[field] or 0), b["id"]))

    return {
        "days": days, "timezone": tz.key, "platform": platform,
        "start": start.isoformat(), "end": today.isoformat(),
        "previous_start": previous_start.isoformat(), "previous_end": (start - timedelta(days=1)).isoformat(),
        "total": total, "previous": previous, "change": _change(total, previous),
        "by_day": [{"day": k, **v} for k, v in by_day.items()],
        "channels": ranked(channels), "accounts": ranked(accounts), "banners": ranked(banners, "avg_views"),
        "platforms": [{"platform": k, "name": label, **platforms[k]}
                      for k, label in PLATFORMS.items() if k in platforms],
        "top": [entry for _, entry in sorted(top, reverse=True)],
    }


def _cell(text: str) -> str:
    """Keep external text literal even if a spreadsheet trims leading space."""
    clean = " ".join(text.splitlines()).replace("\t", " ").replace("\ufeff", "")
    if clean.lstrip().startswith(("=", "+", "-", "@", "＝", "＋", "－", "＠")):
        return "'" + clean
    return clean


def export_csv(db: Session, days: int = 7, profile_ids: list[int] | None = None,
               platform: str = "", lang: str = "ru", *, allowed_profiles=_SELECTED) -> bytes:
    """One row per post. Times include the local UTC offset, missing counts are empty."""
    tz, stamp, _, start, _ = _period(db, days)
    q = _published(_midnight(start, tz), stamp, profile_ids, platform, allowed_profiles)
    data = BytesIO()
    with TextIOWrapper(data, encoding="utf-8-sig", newline="") as out:
        writer = csv.writer(out)
        writer.writerow(
            ["ID", "Опубликовано", "Часовой пояс", "Канал", "Платформа", "Аккаунт", "Название", "Часть",
             "Ссылка", "Просмотры", "Лайки", "Комментарии", "Замер просмотров"]
            if lang == "ru" else
            ["ID", "Published", "Time zone", "Channel", "Platform", "Account", "Title", "Part",
             "URL", "Views", "Likes", "Comments", "Views measured"])
        for row in db.execute(q.order_by(Post.published_at.desc(), Post.id.desc())):
            views, likes, comments = metrics(row)
            measured = (datetime.fromtimestamp(row.stats_at, tz).isoformat()
                        if views is not None and row.stats_at else "")
            writer.writerow([row.id, datetime.fromtimestamp(row.published_at, tz).isoformat(), tz.key,
                             _cell(row.channel), PLATFORMS[row.platform], _cell(row.handle or row.account),
                             _cell(_title(row)), row.part, _cell(row.remote_url), views, likes, comments, measured])
        out.flush()
        return data.getvalue()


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
