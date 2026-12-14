"""
When the next post on an account may go out.

A channel's schedule:
  windows   "HH:MM-HH:MM" ranges in local time when posting is allowed
  per_day   at most this many posts per account per local day (0 = no limit)
  gap       at least this many minutes between two posts on one account
  jitter    up to this many minutes added at random, so posts do not land
            on the same minute every day
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
import random
import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

DEFAULT = {"windows": ["09:00-23:00"], "per_day": 3, "gap": 90, "jitter": 15, "delay": 0}
STEP = 60  # seconds


def normalized(schedule: dict | None) -> dict:
    out = dict(DEFAULT)
    for k, v in (schedule or {}).items():
        if k in out:
            out[k] = v
    wins = []
    for w in out.get("windows") or []:
        m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\s*", str(w))
        if not m:
            continue
        a = int(m.group(1)) * 60 + int(m.group(2))
        b = int(m.group(3)) * 60 + int(m.group(4))
        if 0 <= a < 24 * 60 and 0 < b <= 24 * 60 and a != b:
            wins.append((a, b))
    out["windows"] = sorted(wins) or [(0, 24 * 60)]
    out["per_day"] = max(0, int(out.get("per_day") or 0))
    out["gap"] = max(0, int(out.get("gap") or 0))
    out["jitter"] = max(0, int(out.get("jitter") or 0))
    out["delay"] = max(0, int(out.get("delay") or 0))
    return out


def _in_windows(minute_of_day: int, windows) -> tuple[int, int] | None:
    for a, b in windows:
        if a < b and a <= minute_of_day < b:
            return a, b
        if a > b and (minute_of_day >= a or minute_of_day < b):   # over midnight
            return a, b
    return None


def rolling_block(taken: list[int], ts: int, cap: int) -> int:
    """Sorted bookings. Check every 24 h interval that would contain the new slot."""
    if cap <= 0 or len(taken) < cap:
        return 0
    day = 86400
    left, right = bisect_right(taken, ts - day), bisect_left(taken, ts + day)
    for i in range(left, right - cap + 1):
        if taken[i + cap - 1] - taken[i] < day:
            return taken[i] + day
    return 0


def next_slot(schedule: dict | None, taken: list[int], after: int, tz: ZoneInfo,
              seed: int = 0, horizon_days: int = 60, others: list[int] | None = None,
              others_gap: int = 0, *, strict: bool = False, rolling_cap: int = 0) -> int:
    """The first moment >= after that fits the windows, the daily limit and
    the gap to every post already taken on this account; `others` are posts
    of other accounts on the same address, kept `others_gap` seconds apart."""
    s = normalized(schedule)
    gap = s["gap"] * 60
    taken = sorted(int(x) for x in taken if x)
    others = sorted(int(x) for x in (others or []) if x)
    rnd = random.Random(seed)
    jitter = rnd.randint(0, s["jitter"]) * 60 if s["jitter"] else 0

    def per_day_ok(ts: int) -> bool:
        if not s["per_day"]:
            return True
        day = datetime.fromtimestamp(ts, tz).date()
        return sum(1 for x in taken if datetime.fromtimestamp(x, tz).date() == day) < s["per_day"]

    def gap_ok(ts: int) -> bool:
        own = all(abs(ts - x) >= gap for x in taken) if gap else True
        return own and (all(abs(ts - x) >= others_gap for x in others) if others_gap else True)

    t = int(after)
    t -= t % STEP
    if t < after:
        t += STEP
    end = after + horizon_days * 86400
    while t < end:
        local = datetime.fromtimestamp(t, tz)
        mod = local.hour * 60 + local.minute
        win = _in_windows(mod, s["windows"])
        if win is None:
            # jump to the next window start
            starts = sorted(a for a, _b in s["windows"])
            nxt = next((a for a in starts if a > mod), None)
            base = local.replace(hour=0, minute=0, second=0, microsecond=0)
            if nxt is None:
                base += timedelta(days=1)
                nxt = starts[0]
            t = int((base + timedelta(minutes=nxt)).timestamp())
            continue
        blocked = rolling_block(taken, t, rolling_cap)
        if blocked:
            t = blocked
            continue
        if not per_day_ok(t):
            base = local.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
            t = int(base.timestamp())
            continue
        if not gap_ok(t):
            blocking = [x + gap for x in taken if abs(t - x) < gap] + \
                [x + others_gap for x in others if abs(t - x) < others_gap]
            t = max(blocking)
            continue
        # a slot: add the jitter if it still fits the window and the gaps
        a, b = win
        if jitter:
            cand = t + jitter
            lc = datetime.fromtimestamp(cand, tz)
            cmod = lc.hour * 60 + lc.minute
            if (_in_windows(cmod, [(a, b)]) and gap_ok(cand) and lc.date() == local.date()
                    and not rolling_block(taken, cand, rolling_cap)):
                return cand
        return t
    return 0 if strict else int(after)
