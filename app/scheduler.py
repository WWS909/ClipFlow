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
from collections import Counter
import random
import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

DEFAULT = {"windows": ["09:00-23:00"], "per_day": 3, "gap": 90, "jitter": 15, "delay": 0}
STEP = 60  # seconds


def normalized(schedule: dict | None, *, validate: bool = False) -> dict:
    out = dict(DEFAULT)
    for k, v in (schedule or {}).items():
        if k in out:
            out[k] = v
    wins = []
    raw = out["windows"]
    if not isinstance(raw, list):
        if validate:
            raise ValueError("Expected a list of publication windows")
        raw = []
    for w in raw:
        m = re.fullmatch(r"\s*(\d{1,2}):([0-5]\d)\s*-\s*(\d{1,2}):([0-5]\d)\s*", str(w))
        if m:
            a = int(m[1]) * 60 + int(m[2])
            b = int(m[3]) * 60 + int(m[4])
            # A phone time input has no 24:00. An end of 00:00 means midnight.
            if 0 <= a < 1440 and b <= 1440 and a != b:
                wins.append((a, b or 1440))
                continue
        if validate:
            raise ValueError("Check the start and end time of each publication window")
    out["windows"] = sorted(set(wins)) or [(0, 1440)]
    for field in ("per_day", "gap", "jitter", "delay"):
        value = out[field]
        if not isinstance(value, (int, str)) or not re.fullmatch(r"[0-9]{1,8}", str(value)):
            if validate:
                raise ValueError("Schedule limits must be non-negative whole numbers")
            value = DEFAULT[field]
        out[field] = int(value)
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

    counts = Counter(datetime.fromtimestamp(x, tz).date() for x in taken) if s["per_day"] else {}
    starts = sorted(a for a, _ in s["windows"])

    def blocked_until(ts: int, times: list[int], spacing: int) -> int:
        # With sorted times the latest booking inside the open interval
        # (ts - spacing, ts + spacing) has the latest possible release time.
        if spacing and times:
            index = bisect_left(times, ts + spacing) - 1
            if index >= 0 and times[index] > ts - spacing:
                return times[index] + spacing
        return 0

    def gap_block(ts: int) -> int:
        return max(blocked_until(ts, taken, gap), blocked_until(ts, others, others_gap))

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
            nxt = next((a for a in starts if a > mod), None)
            base = local.replace(hour=0, minute=0, second=0, microsecond=0)
            if nxt is None:
                base += timedelta(days=1)
                nxt = starts[0]
            candidate = int((base + timedelta(minutes=nxt)).timestamp())
            # A wall-clock jump may skip an opening in the repeated hour, or
            # map a nonexistent start past the first real minute of the window.
            if candidate <= t or datetime.fromtimestamp(candidate, tz).utcoffset() != local.utcoffset():
                t += STEP
            else:
                t = candidate
            continue
        blocked = rolling_block(taken, t, rolling_cap)
        if blocked:
            t = blocked
            continue
        if s["per_day"] and counts.get(local.date(), 0) >= s["per_day"]:
            base = local.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
            t = int(base.timestamp())
            continue
        blocked = gap_block(t)
        if blocked:
            t = blocked
            continue
        # a slot: add the jitter if it still fits the window and the gaps
        a, b = win
        if jitter and t + jitter < end:
            cand = t + jitter
            lc = datetime.fromtimestamp(cand, tz)
            cmod = lc.hour * 60 + lc.minute
            if (_in_windows(cmod, [(a, b)]) and not gap_block(cand) and lc.date() == local.date()
                    and not rolling_block(taken, cand, rolling_cap)):
                return cand
        return t
    return 0 if strict else int(after)
