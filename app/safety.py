"""Local publishing limits, platform holds and measured reach alerts.

These are operator safeguards. Only the platforms can confirm restrictions.
"""

from __future__ import annotations

import re
from statistics import median
from urllib.parse import urlsplit

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from . import core, tg
from .models import Account, Post, now

WARMUP_STEPS = [(7, 1), (14, 2)]        # (days since start, posts a day) until then
FAILS_TO_COOL = 3
COOL_SECONDS = 24 * 3600
# Transient failures use shorter delays than explicit platform limits.
COOL_BACKOFF = (15 * 60, 60 * 60, 6 * 3600, 24 * 3600)
# Network diagnostics only. A moderation warning never changes proxy settings.
PROXY_WORDS = re.compile(r"(proxy|ECONNRESET|ETIMEDOUT|ENETUNREACH|ERR_PROXY|"
                         r"ERR_TUNNEL_CONNECTION_FAILED|ERR_SOCKS|407|502|504)", re.I)
SAME_ADDRESS_GAP = 20 * 60              # seconds between posts of accounts on one address
REACH_POSTS = 4                         # the last N posts older than a day
REACH_MIN_VIEWS = 50
REVIEW_WORDS = re.compile(r"captcha|verify (?:that )?you are human|suspicious|unusual activity|"
                          r"account (?:is |was |has been )?(?:suspended|banned|locked)|"
                          r"spam_risk_user_banned_from_posting|spam_risk(?:_text)?\b|"
                          r"do not support uploads|posting (?:has been )?(?:restricted|suspended)|"
                          r"community guidelines strike|copyright strike|verify (?:it.s you|your identity)|"
                          r"аккаунт заблокирован|публикация временно запрещена|подтвердите личность", re.I)
COOL_WORDS = re.compile(r"(try again later|too many|too frequent|suspicious|unusual activity|"
                        r"temporarily|rate.?limit|spam_risk|reached_active_user_cap|HTTP 429|"
                        r"daily upload limit|суточный лимит|дневной лимит|повторите попытку позже)", re.I)
LOCKED_HOLDS = ("quota", "rate", "review")


def hold_kind(error: str) -> str:
    if REVIEW_WORDS.search(error):
        return "review"
    if re.search(r"too_many_(posts|pending_share)|active_user_cap|daily upload limit|"
                 r"(суточный|дневной) лимит", error, re.I):
        return "quota"
    return "rate" if COOL_WORDS.search(error) else ""


def locked(acc: Account) -> bool:
    return acc.hold_reason in LOCKED_HOLDS and cooling(acc)


def resume(db: Session, acc: Account) -> bool:
    """A stale form or a bot command must not shorten a platform hold."""
    ts = now()
    opts = dict(acc.options or {})
    if opts.get("low_reach"):
        opts["reach_ack"] = reach_report(db, acc)["latest_id"]
        opts["low_reach"] = False
    changed = db.execute(update(Account).where(
        Account.id == acc.id, Account.hold_since == acc.hold_since,
        (Account.hold_reason.not_in(LOCKED_HOLDS) | (Account.cooldown_until <= ts))
    ).values(options=opts, paused=False, fails=0, cooldown_until=0, hold_reason="", hold_since=0))
    db.commit()
    db.refresh(acc)
    return changed.rowcount == 1


# ------------------------------------------------------------------ warm-up
def warmup_cap(acc: Account | None) -> int:
    """Posts a day allowed by the warm-up, 0 = no warm-up limit."""
    if acc is None:
        return 0
    opts = acc.options or {}
    if not opts.get("warmup"):
        return 0
    start = int(opts.get("warmup_start") or acc.created_at or now())
    days = (now() - start) // 86400
    for until, cap in WARMUP_STEPS:
        if days < until:
            return cap
    return 0


def warmup_day(acc: Account) -> tuple[int, int] | None:
    """(day, total days) while the warm-up lasts."""
    if not (acc.options or {}).get("warmup"):
        return None
    start = int((acc.options or {}).get("warmup_start") or acc.created_at or now())
    day = (now() - start) // 86400 + 1
    total = WARMUP_STEPS[-1][0]
    return (int(day), total) if day <= total else None


# ------------------------------------------------------------------ cool-down
def cooling(acc: Account) -> bool:
    return int(acc.cooldown_until or 0) > now()


def on_success(db: Session, acc: Account) -> None:
    acc.fails = 0
    db.commit()


def on_failure(db: Session, acc: Account, error: str, shot: str = "", *, retry_after: int = 0) -> bool:
    """Apply the same restriction to uploads, draft checks and account checks."""
    reason = hold_kind(error or "")
    db.refresh(acc)
    acc.fails = int(acc.fails or 0) + 1
    opts = dict(acc.options or {})
    rests = int(opts.get("rests") or 0)
    if not reason and acc.fails < FAILS_TO_COOL:
        db.commit()
        return False
    delay = COOL_SECONDS if reason else COOL_BACKOFF[min(rests, len(COOL_BACKOFF) - 1)]
    ts = now()
    acc.cooldown_until = max(acc.cooldown_until or 0, ts + max(delay, retry_after))
    if reason == "review":
        acc.paused = True
    if acc.hold_reason != "review" and (reason or acc.hold_reason not in LOCKED_HOLDS):
        acc.hold_reason = reason or "failures"
    acc.hold_since = ts
    acc.fails = 0
    opts["rests"] = rests + 1
    acc.options = opts
    db.commit()
    from .pipeline import _account_label, _e
    lang = core.lang(db)
    until = core.fmt_time(acc.cooldown_until, db)
    core.event(db, f"{_account_label(acc)}: {acc.hold_reason}, paused until {until}", "warn")
    tg.to_errors(db, core.t(lang, "account_review" if acc.hold_reason == "review" else "cooldown",
                            account=_e(_account_label(acc)), until=until, error=_e(error[:300])),
                 shot or None, profile_id=acc.profile_id)
    return True


# ------------------------------------------------------------------ proxy pool
def account_proxies(acc: Account | None) -> list[str]:
    """Every proxy this account can use, in order: the pool first, then the
    legacy single proxy for accounts that haven't been moved to a pool."""
    if acc is None:
        return []
    opts = getattr(acc, "options", None) or {}
    pool = [p for p in (opts.get("proxies") or []) if p]
    legacy = (getattr(acc, "proxy", "") or "").strip()
    if not pool and legacy:
        return [legacy]
    return list(pool)


def active_proxy(acc: Account | None) -> str:
    """The proxy the account should use right now. Honours the account's
    `proxy_index` so a rotation survives a restart."""
    pool = account_proxies(acc)
    if not pool:
        return ""
    opts = getattr(acc, "options", None) or {}
    idx = int(opts.get("proxy_index") or 0) % len(pool)
    return pool[idx]


def rotate_proxy(db: Session, acc: Account) -> str:
    """Move to the next proxy in the pool. Returns the new one (empty if the
    account has no pool to rotate inside)."""
    pool = account_proxies(acc)
    if len(pool) < 2:
        return ""
    opts = dict(acc.options or {})
    idx = (int(opts.get("proxy_index") or 0) + 1) % len(pool)
    opts["proxy_index"] = idx
    acc.options = opts
    db.commit()
    return pool[idx]


def looks_like_proxy_error(error: str) -> bool:
    return bool(PROXY_WORDS.search(error or ""))


def on_success_reset_rests(db: Session, acc: Account) -> None:
    """A successful post lets the backoff shrink back towards the short end
    of the ladder, instead of staying permanently long."""
    opts = dict(acc.options or {})
    if opts.get("rests"):
        opts["rests"] = max(0, int(opts["rests"]) - 1)
        acc.options = opts
        db.commit()


# ------------------------------------------------------------------ one address
def address_of(acc: Account) -> str:
    """Accounts with the same proxy (or none: the server's own address)."""
    proxy = active_proxy(acc)
    if not proxy:
        return "server"
    try:
        # Credentials, protocol and port do not identify a different host.
        return (urlsplit(proxy if "://" in proxy else "//" + proxy).hostname or "invalid").rstrip(".")
    except ValueError:
        return "invalid"


def neighbours(db: Session, acc: Account) -> list[int]:
    """Post times of other accounts going out through the same address."""
    others = [a.id for a in db.scalars(select(Account).where(Account.id != acc.id)).all()
              if address_of(a) == address_of(acc) and a.method == "web" and acc.method == "web"]
    if not others:
        return []
    return [p.scheduled_at for p in db.scalars(select(Post).where(
        Post.account_id.in_(others), Post.status.in_(("scheduled", "publishing")),
        Post.scheduled_at > now() - 3600)).all()]


def shared_addresses(accounts: list[Account]) -> list[str]:
    """Labels of addresses used by several browser accounts of one platform."""
    groups: dict[tuple[str, str], list[Account]] = {}
    for a in accounts:
        if a.method == "web" and not a.paused:
            groups.setdefault((a.platform, address_of(a)), []).append(a)
    return [f"{len(v)} × {'TikTok' if k[0] == 'tiktok' else 'YouTube'}" for k, v in groups.items() if len(v) > 1]


# ------------------------------------------------------------------ reach watch
DAY = 86400
BASELINE_POSTS = 8


def reach_report(db: Session, acc: Account) -> dict:
    """The latest four eligible posts must all have numbers. Never skip a missing one."""
    ts = now()
    rows = db.execute(select(Post.id, Post.views, Post.stats_at, Post.stats_attempt_at,
                             Post.published_at, Post.day_views).where(
        Post.account_id == acc.id, Post.status == "published", Post.track_reach.is_(True),
        Post.published_at.between(ts - 21 * DAY, ts - DAY)
    ).order_by(Post.published_at.desc(), Post.id.desc()).limit(REACH_POSTS + BASELINE_POSTS)).all()
    limit = int((acc.options or {}).get("reach_min") or REACH_MIN_VIEWS)
    recent = rows[:REACH_POSTS]
    # Before 0.4 a failed fetch could leave stats_at set alongside a default zero.
    def measured(p) -> bool:
        return (p.stats_at >= max(p.published_at + DAY, ts - 36 * 3600)
                and p.stats_at >= p.stats_attempt_at and (p.stats_attempt_at > 0 or p.views > 0))

    values = [p.views if measured(p) else None for p in recent]
    valid = [v for v in values if v is not None]
    complete = len(valid) == REACH_POSTS
    current = baseline = change = None
    if len(recent) == REACH_POSTS and all(p.day_views >= 0 for p in recent):
        current = median(p.day_views for p in recent)
        previous = [p.day_views for p in rows[REACH_POSTS:] if p.day_views >= 0]
        if len(previous) >= REACH_POSTS:
            baseline = median(previous)
            if baseline:
                change = round(100 * (current / baseline - 1))
    return {"views": values[::-1], "measured": len(valid), "target": REACH_POSTS,
            "latest_id": recent[0].id if recent else 0, "threshold": limit,
            "low": complete and max(valid) < limit, "current": current,
            "baseline": baseline, "change": change, "decline": change is not None and change <= -70}


def check_reach(db: Session, profile_ids: list[int] | None = None) -> list[int]:
    from .pipeline import _account_label, _e
    flagged = []
    query = select(Account)
    if profile_ids is not None:
        query = query.where(Account.profile_id.in_(profile_ids))
    for acc in db.scalars(query).all():
        report = reach_report(db, acc)
        opts = dict(acc.options or {})
        low = report["low"] and opts.get("reach_ack") != report["latest_id"]
        decline = report["decline"]
        new_low = low and not opts.get("low_reach")
        new_decline = decline and not opts.get("reach_decline")
        if low == bool(opts.get("low_reach")) and decline == bool(opts.get("reach_decline")):
            continue
        opts.update(low_reach=low, reach_decline=decline)
        acc.options = opts
        if new_low and opts.get("pause_on_low_reach") and not acc.paused:
            acc.paused = True
            if not cooling(acc):
                acc.hold_reason, acc.hold_since = "reach", now()
        db.commit()
        if not (new_low or new_decline):
            continue
        flagged.append(acc.id)
        lang = core.lang(db)
        label = _account_label(acc)
        message = core.t(lang, "low_reach" if new_low else "reach_drop", account=_e(label),
                         n=REACH_POSTS, threshold=report["threshold"], change=report["change"])
        if acc.paused:
            message += "\n" + core.t(lang, "paused_on")
        core.event(db, f"{label}: reach alert", "warn")
        tg.to_errors(db, message, profile_id=acc.profile_id)
    return flagged


# ------------------------------------------------------------------ hashtags
def hashtag_count(text: str) -> int:
    return len(re.findall(r"(?<!\w)#[\wЀ-ӿ]+", text or ""))
