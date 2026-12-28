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
from datetime import date, datetime, time, timedelta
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


def minute_allowed(schedule: dict | None, ts: int, tz: ZoneInfo) -> bool:
    """Check an actual send against the same half-open windows as a planned slot."""
    local = datetime.fromtimestamp(ts, tz)
    return _in_windows(local.hour * 60 + local.minute, normalized(schedule)["windows"]) is not None


def day_start(day: date, tz: ZoneInfo) -> int:
    """Use the first midnight on a clock rollback, even during the second hour."""
    return int(datetime.combine(day, time.min, tzinfo=tz).timestamp())


def local_midnight(ts: int, tz: ZoneInfo, *, days: int = 0) -> int:
    """Shift by calendar days; the elapsed time between midnights can vary."""
    day = datetime.fromtimestamp(ts, tz).date() + timedelta(days=days)
    start = day_start(day, tz)
    if days > 0 and start <= ts:
        # A rollback just after midnight can return to yesterday. In that case
        # the first midnight is in the past and we need the second occurrence.
        return int(datetime.combine(day, time.min, tzinfo=tz).replace(fold=1).timestamp())
    return start


def rolling_block(taken: list[int], ts: int, cap: int) -> int:
    """Sorted bookings. Check every 24 h interval that would contain the new slot."""
    if cap <= 0 or len(taken) < cap:
        return 0
    day = 86400
    left, right = bisect_right(taken, ts - day), bisect_left(taken, ts + day)
    # Start with the latest release. If the cap has just been lowered, the
    # oldest send may expire while the account is still at or above its cap.
    for i in range(right - cap, left - 1, -1):
        if taken[i + cap - 1] - taken[i] < day:
            return taken[i] + day
    return 0


def _ceil_minute(ts: int) -> int:
    return ts + (-ts % STEP)


def _window_jump(t: int, local: datetime, start: datetime) -> int:
    """Jump to a wall-time opening, stopping first at any intervening clock change."""
    candidate = _ceil_minute(int(start.timestamp()))
    if candidate <= t:
        # A strictly later local time may resolve to the first occurrence of
        # a repeated minute. Try the second before falling back to a step.
        candidate = max(t + STEP, _ceil_minute(int(start.replace(fold=1).timestamp())))
    offset = local.utcoffset()
    if datetime.fromtimestamp(candidate, local.tzinfo).utcoffset() == offset:
        return candidate
    # The clock can advance past a nonexistent opening (02:15 → 02:30) or
    # revisit a window we already passed. Locate that change in real minutes
    # instead of walking minute by minute from the previous evening.
    lo, hi = t // STEP, candidate // STEP
    while hi - lo > 1:
        mid = (lo + hi) // 2
        if datetime.fromtimestamp(mid * STEP, local.tzinfo).utcoffset() == offset:
            lo = mid
        else:
            hi = mid
    return hi * STEP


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

    t = _ceil_minute(after)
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
            t = _window_jump(t, local, base + timedelta(minutes=nxt))
            continue
        blocked = max(rolling_block(taken, t, rolling_cap), gap_block(t))
        if s["per_day"] and counts.get(local.date(), 0) >= s["per_day"]:
            blocked = max(blocked, local_midnight(t, tz, days=1))
        if blocked:
            # Uploads finish at arbitrary seconds. Never present 10:00 for
            # a 10:00:58 booking or slip past a window ending at 10:01.
            t = _ceil_minute(blocked)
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
