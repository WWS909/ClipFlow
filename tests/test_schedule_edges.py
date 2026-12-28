"""Regression tests for local windows, elapsed limits and weekly agenda projections."""
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import event

from app import api, core, planner, scheduler
from tests.conftest import headers
from tests.test_planner import get, post, setup, stamp

UTC = ZoneInfo("UTC")
DAY = 86400
OPEN = {"windows": [], "per_day": 0, "gap": 0, "jitter": 0}


def test_lowering_account_limit_reports_actual_release(client, db, monkeypatch):
    pair = setup(db)
    acc = pair[1]
    acc.options = {"per_day": 2}
    ts = stamp("2026-12-28T04:00", UTC)
    monkeypatch.setattr(api, "now", lambda: ts)
    times = [ts - hours * 3600 for hours in (23, 20, 10, 5)]
    for sent in times:
        post(db, pair, sent, status="published", published_at=sent)
    db.commit()
    summary = client.get(f"/api/app/accounts/{acc.id}/health", headers=headers()).json()
    assert summary["sent"] == 4 and summary["cap"] == 2
    # Two of four rolling entries expiring would still leave both slots occupied.
    release = times[2] + DAY
    assert summary["available_at"] == release
    assert scheduler.next_slot(OPEN, times, ts, UTC, rolling_cap=2) == release
    assert scheduler.rolling_block(times, release - 1, 2) == release
    assert scheduler.rolling_block(times, release, 2) == 0


def test_rolling_limit_counts_only_intersecting_reservations():
    ts = stamp("2026-12-28T04:00", UTC)
    # Bookings on opposite sides of ts can together exceed the cap, but
    # dates exactly a day apart can never occupy one half-open interval.
    assert scheduler.rolling_block([ts - DAY, ts, ts + DAY], ts, 2) == 0
    assert scheduler.rolling_block([ts - DAY + 60, ts + 60], ts, 2) == 0
    assert scheduler.rolling_block([ts - DAY + 60, ts + 59], ts, 2) == ts + 60
    assert scheduler.rolling_block([ts - DAY + 60, ts, ts + 120], ts, 2) == ts + DAY


@pytest.mark.parametrize("block", ["gap", "rolling", "shared"])
def test_seconds_from_uploads_do_not_shift_the_calendar_minute(block):
    ts = stamp("2026-12-28T10:00", UTC)
    schedule = dict(OPEN)
    if block == "gap":
        schedule["gap"] = 30
        args = {"taken": [ts - 30 * 60 + 1]}
    elif block == "rolling":
        args = {"taken": [ts - DAY + 59], "rolling_cap": 1}
    else:
        args = {"taken": [], "others": [ts - 60 + 30], "others_gap": 60}
    assert scheduler.next_slot(schedule, after=ts, tz=UTC, **args) == ts + 60
    schedule["windows"] = ["10:00-10:01"]
    assert scheduler.next_slot(schedule, after=ts, tz=UTC, **args) == ts + DAY
    assert scheduler.next_slot(schedule, after=ts, tz=UTC, strict=True, horizon_days=1, **args) == 0


def test_overnight_live_check_matches_scheduled_boundaries():
    zone = ZoneInfo("Asia/Kathmandu")
    schedule = {**OPEN, "windows": ["22:00-02:30", "08:00-09:00"]}
    for wall, expected in [("21:59:59", False), ("22:00:00", True), ("23:59:59", True),
                           ("00:00:00", True), ("02:29:59", True), ("02:30:00", False),
                           ("08:00:00", True), ("09:00:00", False)]:
        ts = stamp("2026-12-28T" + wall, zone)
        assert scheduler.minute_allowed(schedule, ts, zone) == expected
        minute = ts - ts % 60
        assert (scheduler.next_slot(schedule, [], minute, zone) == minute) == expected


@pytest.mark.parametrize("start,window,opening,fold", [
    ("2026-10-03T16:00", "02:15-02:45", "2026-10-04T02:30", 0),  # missing 30 minutes
    ("2026-10-03T16:00", "02:05-02:15", "2026-10-05T02:05", 0),  # entire window is missing
    ("2026-04-05T01:55", "01:35-01:45", "2026-04-05T01:35", 1),  # repeated 30 minutes
])
def test_half_hour_clock_change(start, window, opening, fold):
    zone = ZoneInfo("Australia/Lord_Howe")
    schedule = {**OPEN, "windows": [window]}
    ts = scheduler.next_slot(schedule, [], stamp(start, zone), zone)
    local = datetime.fromtimestamp(ts, zone)
    assert local.strftime("%Y-%m-%dT%H:%M") == opening and local.fold == fold
    assert scheduler.minute_allowed(schedule, ts, zone)
    if fold:
        with pytest.raises(ValueError):
            planner.local_timestamp(opening, zone)


def test_repeated_midnight_counts_the_first_hour_too(client, db):
    zone = ZoneInfo("America/Havana")
    core.put(db, "timezone", zone.key)
    start = stamp("2026-11-01T00:00", zone)
    second = start + 3600 + 60
    assert datetime.fromtimestamp(second, zone).fold == 1
    assert scheduler.local_midnight(second, zone) == start
    assert scheduler.local_midnight(second, zone, days=1) == start + 25 * 3600
    assert scheduler.next_slot({**OPEN, "per_day": 1}, [start], second, zone) == start + 25 * 3600
    pair = setup(db)
    for ts in (start, second, start + 25 * 3600):
        post(db, pair, ts)
    db.commit()
    result = get(client, "2026-11-01")
    assert result["days"][-1]["total"] == 2
    assert [p["at"] for p in result["posts"]] == [start, second]


def test_rollback_just_after_midnight_is_monotonic():
    # Newfoundland used to return to the previous date at 00:01. Advancing
    # from the repeated 23rd hour must never jump back to the first midnight.
    zone = ZoneInfo("America/St_Johns")
    midnight = stamp("2009-11-01", zone)
    after = midnight + 1800
    assert datetime.fromtimestamp(after, zone).date() == date(2009, 10, 31)
    assert scheduler.local_midnight(after, zone, days=1) == midnight + 3600
    assert scheduler.next_slot({**OPEN, "per_day": 1}, [after], after, zone) == midnight + 3600


def test_calendar_fetches_only_display_and_review_fields(db):
    pair = setup(db)
    ts = stamp("2026-12-15T12:00")
    for i in range(20):
        post(db, pair, ts + i, status="failed" if i % 2 else "scheduled", needs_review=bool(i % 2))
    db.commit()
    db.expire_all()
    queries = []

    def collect(conn, cursor, statement, params, context, many):
        if statement.lstrip().upper().startswith("SELECT"):
            queries.append(statement.lower())

    engine = db.get_bind()
    event.listen(engine, "before_cursor_execute", collect)
    try:
        result = planner.week(db, date(2026, 12, 15), [], 0, 25)
    finally:
        event.remove(engine, "before_cursor_execute", collect)
    assert len(result["posts"]) == 20
    assert sum(p["needs_review"] for p in result["posts"]) == 10
    assert len(queries) <= 6
    assert not any(col in stmt for stmt in queries for col in (
        "accounts.proxy", "clips.path", "clips.thumb", "posts.debug_shot"))
