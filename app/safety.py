"""
Keeping accounts healthy: posting like a careful person, not like a script.

What services that automate posting advise, built in:

  warm-up      a new account starts with 1 post a day and grows slowly
               (1 a day for the first week, 2 for the second, then the
               channel's own limit); posting a lot from a fresh account is
               the surest way to be taken for a bot
  cool-down    several failed posts in a row, or the site saying "try again
               later", pause the account for a day instead of hammering it
  reach watch  when the last posts of an account stay almost unseen (a usual
               sign of a "shadow ban"), the owner is told — and, if chosen,
               the account pauses
  one address  accounts that go out through the same address (the same proxy
               or none) never post within the same few minutes
  hashtags     more than five hashtags looks like spam to TikTok

What this module deliberately does not do: hide that a browser is automated,
alter videos to slip past duplicate detection, or solve captchas — those are
ways around a platform's protections, not ways to use it well.
"""

from __future__ import annotations

import re

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import core, tg
from .models import Account, Post, now

WARMUP_STEPS = [(7, 1), (14, 2)]        # (days since start, posts a day) until then
FAILS_TO_COOL = 3
COOL_SECONDS = 24 * 3600
# A graduated cool-down: hammering an account after one hiccup is the fastest
# way to earn a real ban. We rest longer each time instead of going straight
# to a day.
COOL_BACKOFF = (15 * 60, 60 * 60, 6 * 3600, 24 * 3600)
# Error wording that tells us the proxy itself is the problem: time for the
# next one in the pool, not a cool-down on the account.
PROXY_WORDS = re.compile(r"(proxy|ECONNRESET|ETIMEDOUT|ENETUNREACH|ERR_PROXY|"
                         r"ERR_TUNNEL_CONNECTION_FAILED|ERR_SOCKS|407|502|504)", re.I)
SAME_ADDRESS_GAP = 20 * 60              # seconds between posts of accounts on one address
REACH_POSTS = 4                         # the last N posts older than a day
REACH_MIN_VIEWS = 50
REVIEW_WORDS = re.compile(r"captcha|verify (?:that )?you are human|suspicious|unusual activity|"
                          r"account (?:is |was |has been )?(?:suspended|banned|locked)|"
                          r"spam_risk_user_banned_from_posting", re.I)
COOL_WORDS = re.compile(r"(try again later|too many|too frequent|suspicious|unusual activity|"
                        r"temporarily|rate.?limit|spam_risk|reached_active_user_cap)", re.I)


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


def on_failure(db: Session, acc: Account, error: str, shot: str = "") -> bool:
    """Count a failed post; rest the account longer and longer as failures
    pile up. Returns True when the account was put to sleep (so the caller
    knows the post itself should not count as a used attempt).

    The schedule — 15 min, 1 h, 6 h, 24 h — gives a flaky prod one more
    chance before a day-long pause, and a real block-the-bot answer from
    the platform (COOL_WORDS) still goes straight to the long sleep."""
    acc.fails = int(acc.fails or 0) + 1
    review = bool(REVIEW_WORDS.search(error or ""))
    hard = review or bool(COOL_WORDS.search(error or ""))
    opts = dict(acc.options or {})
    rests = int(opts.get("rests") or 0)
    if not hard and acc.fails < FAILS_TO_COOL:
        db.commit()
        return False
    # Pick a rest length by how many rests this account already had.
    delay = COOL_SECONDS if hard else COOL_BACKOFF[min(rests, len(COOL_BACKOFF) - 1)]
    acc.cooldown_until = now() + delay
    if review:
        acc.paused = True
    acc.fails = 0
    opts["rests"] = rests + 1
    acc.options = opts
    db.commit()
    from .pipeline import _account_label, _e
    lang = core.lang(db)
    nice = "a day" if delay >= 23 * 3600 else (f"{delay // 60} min" if delay < 3600
                                                else f"{delay // 3600} h")
    core.event(db, f"{_account_label(acc)}: paused for {nice} — {error[:200]}", "warn")
    tg.to_errors(db, core.t(lang, "account_review" if review else "cooldown", account=_e(_account_label(acc)),
                            until=core.fmt_time(acc.cooldown_until, db), error=_e(error[:300])),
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
    return (acc.proxy or "").strip().lower() or "server"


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
def check_reach(db: Session) -> list[int]:
    """Accounts whose last posts stay almost unseen. Marks them, tells the
    owner once, pauses them when the account asks for it."""
    flagged = []
    for acc in db.scalars(select(Account)).all():
        posts = db.scalars(select(Post).where(
            Post.account_id == acc.id, Post.status == "published", Post.stats_at > 0,
            Post.published_at < now() - 86400).order_by(Post.published_at.desc()).limit(REACH_POSTS)).all()
        opts = dict(acc.options or {})
        low = len(posts) >= REACH_POSTS and all(p.views < int(opts.get("reach_min") or REACH_MIN_VIEWS)
                                                 for p in posts)
        was = bool(opts.get("low_reach"))
        if low and not was:
            flagged.append(acc.id)
            opts["low_reach"] = True
            acc.options = opts
            if opts.get("pause_on_low_reach"):
                acc.paused = True
            db.commit()
            from .pipeline import _account_label, _e
            core.event(db, f"{_account_label(acc)}: the last posts are almost unseen", "warn")
            tg.to_errors(db, core.t(core.lang(db), "low_reach", account=_e(_account_label(acc)),
                                    n=REACH_POSTS) + ("\n" + core.t(core.lang(db), "paused_on")
                                                      if acc.paused else ""),
                         profile_id=acc.profile_id)
        elif not low and was:
            opts["low_reach"] = False
            acc.options = opts
            db.commit()
    return flagged


# ------------------------------------------------------------------ hashtags
def hashtag_count(text: str) -> int:
    return len(re.findall(r"(?<!\w)#[\wЀ-ӿ]+", text or ""))
