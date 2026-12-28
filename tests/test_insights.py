"""Publication cohorts, metric coverage, profile boundaries and the local CSV."""
from __future__ import annotations

import csv
import io
from datetime import date, datetime, timedelta
from itertools import count
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import event, text

from app import core, db as dbmod, sources, stats
from app.models import Account, Asset, Channel, Clip, Item, Member, Post, Profile
from tests.conftest import headers


def _timestamp(day, hour=0, minute=0, *, zone="America/New_York", fold=0):
    return int(datetime(day.year, day.month, day.day, hour, minute, tzinfo=ZoneInfo(zone), fold=fold).timestamp())


@pytest.fixture()
def route(db, monkeypatch):
    today = date(2026, 3, 9)
    core.put(db, "timezone", "America/New_York")
    monkeypatch.setattr(stats, "now", lambda: _timestamp(today, 12))
    p = Profile(name="World")
    db.add(p)
    db.flush()
    acc = Account(profile_id=p.id, platform="tiktok", name="Field", api={"token": "private-token"})
    channel = Channel(profile_id=p.id, name="Footage", source_kind="manual", targets=[acc])
    db.add(channel)
    db.commit()
    return channel, acc


_ids = count(1)


def _add(db, route, *, stamp=None, status="published", title="Video", banner=0,
         views=None, likes=None, comments=None, **kwargs):
    ch, acc = route
    number = next(_ids)
    item = Item(channel_id=ch.id, title=title, source_vid=str(number), status="done")
    clip = Clip(item=item, path="not-for-export.mp4", banner_asset=banner)
    measured = sum(bit for bit, value in ((1, views), (2, likes), (4, comments)) if value is not None)
    defaults = dict(stats_at=stats.now() if views is not None else 0,
                    stats_attempt_at=stats.now() if views is not None else 0, metrics_known=measured,
                    remote_url=f"https://example.test/posts/{number}")
    defaults.update(kwargs)
    row = Post(clip=clip, account=acc, channel_id=ch.id, status=status, views=views or 0, likes=likes or 0,
               comments=comments or 0, published_at=stamp if stamp is not None else stats.now() - 1, **defaults)
    db.add(row)
    return row


def _read(raw):
    assert raw.startswith(b"\xef\xbb\xbf")
    return list(csv.reader(io.StringIO(raw.decode("utf-8-sig"))))


@pytest.mark.parametrize("days,today", [(1, date(2026, 3, 8)), (7, date(2026, 3, 9)),
                                        (30, date(2026, 11, 2)), (90, date(2027, 1, 2))])
def test_exact_calendar_windows_and_previous_period(db, route, monkeypatch, days, today):
    ts = _timestamp(today, 13, 25)
    monkeypatch.setattr(stats, "now", lambda: ts)
    first = today - timedelta(days=days - 1)
    start, previous = _timestamp(first), _timestamp(first - timedelta(days=days))
    _add(db, route, stamp=previous - 1, views=999)
    _add(db, route, stamp=previous, views=20, likes=0, comments=2)
    _add(db, route, stamp=start - 1, views=80, likes=0, comments=2)
    _add(db, route, stamp=start, views=50, likes=30, comments=2)
    _add(db, route, stamp=ts, views=100, likes=20, comments=0)
    _add(db, route, stamp=ts + 1, views=444)
    _add(db, route, stamp=ts, status="draft", views=333)
    db.commit()
    s = stats.summary(db, days)
    assert s["timezone"] == "America/New_York"
    assert [s["start"], s["end"]] == [first.isoformat(), today.isoformat()]
    assert s["previous_start"] == (first - timedelta(days=days)).isoformat()
    assert s["previous_end"] == (first - timedelta(days=1)).isoformat()
    assert s["total"]["posts"] == s["previous"]["posts"] == 2
    assert s["total"]["views"] == 150 and s["previous"]["views"] == 100
    assert s["change"] == {"posts": 0, "views": 50, "likes": None, "comments": -50}
    assert [d["day"] for d in s["by_day"]] == [(first + timedelta(days=i)).isoformat() for i in range(days)]
    assert sum(d["views"] for d in s["by_day"]) == 150
    assert len(_read(stats.export_csv(db, days))) == 3


def test_fall_back_repeated_hour_in_csv(db, route, monkeypatch):
    day = date(2026, 11, 1)
    monkeypatch.setattr(stats, "now", lambda: _timestamp(day, 18))
    for fold in (0, 1):
        _add(db, route, stamp=_timestamp(day, 1, 30, fold=fold), views=2)
    db.commit()
    s = stats.summary(db, 1)
    assert s["by_day"][0]["posts"] == 2 and s["by_day"][0]["views"] == 4
    _, latest, earlier = _read(stats.export_csv(db, 1))
    assert latest[1] == "2026-11-01T01:30:00-05:00"
    assert earlier[1] == "2026-11-01T01:30:00-04:00"


def test_measured_zero_missing_legacy_and_no_false_comparison(db, route):
    _add(db, route, views=100, stamp=stats.now() - 9 * 86400)
    _add(db, route, stats_at=stats.now(), banner=12)
    _add(db, route, views=0, metrics_known=0, banner=13)
    _add(db, route, views=50, metrics_known=0, stats_attempt_at=0, banner=12, likes=5)
    _add(db, route, views=0, likes=0, comments=0, banner=12)
    _add(db, route, banner=10)
    db.commit()
    s = stats.summary(db)
    assert s["total"] == {"posts": 5, "measured": 3, "views": 50, "likes_measured": 2,
                          "likes": 5, "comments_measured": 1, "comments": 0}
    assert s["change"] == {"posts": 400, "views": None, "likes": None, "comments": None}
    assert [p["views"] for p in s["top"]] == [50, 0, 0]
    assert [b["avg_views"] for b in s["banners"]] == [25, 0, None]
    assert s["banners"][0]["posts"] == 3 and s["banners"][0]["measured"] == 2
    assert all(row["measured"] == 3 for row in (s["platforms"][0], s["accounts"][0],
                                                   s["channels"][0], s["by_day"][-1]))


def test_platforms_top_and_limited_access_to_accounts_and_assets(db, route, monkeypatch):
    ch, acc = route
    other = Profile(name="Foreign")
    db.add(other)
    db.flush()
    yt = Account(platform="youtube", profile_id=ch.profile_id, name="Canal")
    hidden = Account(platform="youtube", profile_id=other.id, name="Hidden account")
    hidden_ch = Channel(profile_id=other.id, name="Hidden channel", source_kind="manual")
    banner = Asset(profile_id=other.id, name="Hidden picture", path="/local", kind="image")
    db.add_all([yt, hidden, hidden_ch, banner])
    db.flush()
    visible = _add(db, (ch, yt), views=46, title="Visible", youtube_heading="Actual title", banner=banner.id)
    _add(db, route, views=10, title="Public")
    _add(db, (ch, hidden), views=101, title="Hidden account post")
    _add(db, (hidden_ch, acc), views=205, title="Hidden channel post")
    db.commit()
    ids = [ch.profile_id]
    s = stats.summary(db, 7, ids)
    assert [p["views"] for p in s["platforms"]] == [10, 46]
    assert [p["title"] for p in s["top"]] == ["Actual title", "Public"]
    assert not s["banners"] and "Hidden" not in str(s)
    assert stats.summary(db, 7, None, allowed_profiles=ids) == s
    assert stats.summary(db, 7, ids, allowed_profiles=None)["total"]["views"] == 157
    assert not stats.summary(db, 7, ids, allowed_profiles=[])["total"]["posts"]
    assert not stats.summary(db, 7, [other.id], allowed_profiles=ids)["total"]["posts"]
    assert not stats.summary(db, 7, [])["top"]
    assert stats.summary(db, 7, ids, "youtube")["total"]["views"] == 46
    csv_bytes = stats.export_csv(db, 7, ids, "youtube", lang="en")
    header, row = _read(csv_bytes)
    assert "Hidden" not in csv_bytes.decode()
    assert header[0] == "ID" and row[0] == str(visible.id)
    assert row[4:7] == ["YouTube", "Canal", "Actual title"]
    assert b"private-token" not in csv_bytes and b"not-for-export" not in csv_bytes
    monkeypatch.setattr(stats, "now", lambda: _timestamp(date(2026, 3, 10), 12))
    assert [p.id for p in stats.due(db, profile_ids=ids, force=True, platform="youtube")] == [visible.id]


def test_sheet_cells_single_line_and_blank_metrics(db, route):
    channel, acc = route
    channel.name, acc.handle = "\t+1", "@person"
    _add(db, route, title="\u2002 =1+1", views=0, likes=0, remote_url="\n-1")
    _add(db, route, title='\ufeff＝2,"hello"\r\ntext', comments=0)
    db.commit()
    raw = stats.export_csv(db)
    header, later, earlier = _read(raw)
    assert "Лайки" in header
    assert later[6] == """'＝2,"hello" text"""
    assert later[9:13] == ["", "", "0", ""]
    assert earlier[3] == "' +1" and earlier[5] == "'@person"
    assert earlier[6].startswith("'") and earlier[8] == "' -1"
    assert earlier[9:12] == ["0", "0", ""] and earlier[12].endswith("-04:00")
    assert len(raw.splitlines()) == 3


def test_refresh_distinguishes_zero_and_absence_after_failure(db, route, monkeypatch, sent):
    row = _add(db, route, stamp=stats.now() - 4000)
    db.commit()
    monkeypatch.setattr(sources, "video_info", lambda url: {"view_count": "0", "like_count": 0})
    assert stats.refresh(db, pause=0, platform="youtube") == 0
    assert stats.refresh(db, pause=0, platform="tiktok") == 1
    assert row.metrics_known == 3
    first = stats.summary(db)["total"]
    assert first["comments_measured"] == 0 and first["likes_measured"] == 1 and first["measured"] == 1
    observed = row.stats_at
    monkeypatch.setattr(stats, "now", lambda: observed + 1000)

    def no_data(url):
        raise sources.SourceError("Temporary")

    monkeypatch.setattr(sources, "video_info", no_data)
    assert stats.refresh(db, force=True, pause=0) == 0
    assert row.stats_at == observed and row.stats_attempt_at > observed
    assert stats.summary(db)["total"] == first
    assert _read(stats.export_csv(db))[1][9:12] == ["0", "0", ""]
    monkeypatch.setattr(stats, "now", lambda: observed + 2000)
    monkeypatch.setattr(sources, "video_info", lambda url: {"view_count": 42, "comment_count": "0"})
    assert stats.refresh(db, force=True, pause=0) == 1
    assert row.metrics_known == 7
    assert _read(stats.export_csv(db))[1][9:12] == ["42", "0", "0"]


def test_bounded_query_count_and_top_ties(db, route):
    rows = [_add(db, route, views=i % 4, title=f"Clip {i}") for i in range(300)]
    db.commit()
    statements = []
    engine = db.get_bind()

    def observe(*args):
        statements.append(args[2])

    event.listen(engine, "before_cursor_execute", observe)
    try:
        s = stats.summary(db, 90)
        assert len(statements) <= 3
        statements.clear()
        csv_bytes = stats.export_csv(db, 90)
        assert len(statements) <= 3 and len(_read(csv_bytes)) == 301
    finally:
        event.remove(engine, "before_cursor_execute", observe)
    assert [p["id"] for p in s["top"]] == [r.id for r in rows[::-4][:5]]
    assert s["total"]["posts"] == 300 and s["total"]["views"] == 450


def test_metric_mask_migrates_without_inventing_zeros(db, route):
    zero = _add(db, route, views=0)
    blank = _add(db, route, stats_at=stats.now())
    nonzero = _add(db, route, views=150, likes=5, comments=2, stats_attempt_at=0)
    db.commit()
    db.execute(text("ALTER TABLE posts DROP COLUMN metrics_known"))
    db.commit()
    dbmod.create_all()
    dbmod.create_all()
    for p in (zero, blank, nonzero):
        db.refresh(p)
        assert p.metrics_known == 0
    s = stats.summary(db)
    assert [p["id"] for p in s["top"]] == [nonzero.id, zero.id]
    assert s["total"]["likes_measured"] == s["total"]["comments_measured"] == 1


@pytest.mark.parametrize("kw", [{"days": 0}, {"days": 91}, {"platform": "other"}])
def test_invalid_report_selection(db, kw):
    for fn in (stats.summary, stats.export_csv):
        with pytest.raises(ValueError):
            fn(db, **kw)


def test_dashboard_week_equals_summary_with_partial_access_and_legacy_rows(db, route):
    ch, _ = route
    earliest = _timestamp(date(2026, 3, 3))
    _add(db, route, views=100, stamp=earliest - 1)
    confirmed = _add(db, route, views=20, stamp=earliest)
    zero = _add(db, route, views=0, metrics_known=0)
    missing = _add(db, route, stats_at=stats.now())
    _add(db, route, views=0, stats_attempt_at=stats.now() + 1)
    _add(db, route, views=12, stats_attempt_at=0, metrics_known=0)
    _add(db, route, views=100, stamp=stats.now() + 1)
    _add(db, route, views=100, status="scheduled")
    other = Profile(name="Other")
    db.add(other)
    db.flush()
    hidden = Account(profile_id=other.id, platform="youtube", name="Private")
    _add(db, (ch, hidden), views=200)
    db.commit()
    assert stats.metrics(confirmed) == (20, None, None)
    assert stats.metrics(zero) == (0, None, None)
    assert stats.metrics(missing) == (None, None, None)
    scope = [ch.profile_id]
    assert stats.week_views(db) == (232, 5)
    assert stats.week_views(db, scope, allowed_profiles=None) == (232, 5)
    assert stats.week_views(db, scope, allowed_profiles=[]) == (0, 0)
    expected = stats.summary(db, profile_ids=scope)["total"]
    sql = []
    engine = db.get_bind()
    tz = core.tz(db)

    def capture(*args):
        sql.append(args[2])

    event.listen(engine, "before_cursor_execute", capture)
    try:
        assert stats.week_views(db, scope, tz=tz) == (expected["views"], expected["measured"]) == (32, 4)
        assert len(sql) == 1
    finally:
        event.remove(engine, "before_cursor_execute", capture)


def test_failed_refresh_after_upgrade_preserves_only_a_confirmed_zero(db, route, monkeypatch, sent):
    ts = stats.now()
    actual = _add(db, route, views=0, metrics_known=0, stats_at=ts - 7200, stats_attempt_at=ts - 7200, stamp=ts - 8000)
    legacy = _add(db, route, stats_at=ts - 7200, stamp=ts - 8000)
    db.commit()

    def unavailable(url):
        raise sources.SourceError("not available")

    monkeypatch.setattr(sources, "video_info", unavailable)
    assert stats.refresh(db, pause=0, force=True) == 0
    assert stats.metrics(actual) == (0, None, None)
    assert stats.metrics(legacy) == (None, None, None)
    assert stats.week_views(db) == (0, 1)
    assert stats.summary(db)["total"]["measured"] == 1


def test_signed_csv_inherits_visible_destinations_and_rights(client, db, route, monkeypatch):
    from app import api

    monkeypatch.setattr(api, "now", stats.now)
    core.put(db, "lang", "en")
    ch, acc = route
    member = Member(tg_id=5876241203, role="viewer", profiles=[ch.profile_id])
    other = Profile(name="Elsewhere")
    db.add_all([member, other])
    db.flush()
    destination = Account(platform="tiktok", profile_id=other.id, name="Private destination")
    yt = Account(platform="youtube", profile_id=ch.profile_id, name="Other platform")
    visible = _add(db, route, views=17, title="Shared TikTok")
    _add(db, (ch, yt), views=5, title="Shared YouTube")
    _add(db, (ch, destination), views=99, title="Private video")
    db.commit()
    h = {**headers(member.tg_id), "X-Profile": str(ch.profile_id)}
    endpoint = "/api/app/stats?days=30&platform=tiktok"
    assert client.get(endpoint).status_code == 401
    assert client.get("/api/app/stats?platform=bad", headers=h).status_code == 422
    assert client.post("/api/app/stats/refresh", headers=h).status_code == 403
    result = client.get(endpoint, headers=h)
    assert "no-store" in result.headers["cache-control"]
    view = result.json()
    assert view["total"]["views"] == 17 and [p["id"] for p in view["top"]] == [visible.id]
    link, name = view["csv"]["url"], view["csv"]["name"]
    assert name == f"ClipFlow-tiktok-30d-{view['end']}.csv" and str(member.tg_id) not in link
    head, response = client.head(link), client.get(link)
    assert head.status_code == response.status_code == 200
    assert head.headers["content-length"] == str(len(response.content)) and not head.content
    assert name in response.headers["content-disposition"] and response.headers["content-type"].startswith("text/csv")
    assert "no-store" in response.headers["cache-control"]
    head_row, data = _read(response.content)
    assert head_row[1] == "Published" and data[0] == str(visible.id)
    assert b"Private" not in response.content and b"private-token" not in response.content
    home = client.get("/api/app/home", headers=h).json()
    assert (home["views_week"], home["measured_week"]) == (22, 2)
    assert home["counts"]["published"] == 2 and "Private video" not in str(home["recent"])
    member.profiles = [other.id]
    db.commit()
    assert client.get(link).status_code == 403
    assert client.get(endpoint, headers=h).status_code == 403
    db.delete(member)
    db.commit()
    assert client.head(link).status_code == 403


def test_csv_must_be_regenerated_after_local_midnight_or_zone_change(client, db, route, monkeypatch):
    from app import api

    stamp = _timestamp(date(2026, 3, 9), 23, 59)
    monkeypatch.setattr(stats, "now", lambda: stamp)
    monkeypatch.setattr(api, "now", lambda: stamp)
    core.put(db, "lang", "ru")
    _add(db, route, views=0, title="Вечернее видео")
    db.commit()
    report = client.get("/api/app/stats?days=7", headers=headers()).json()
    link = report["csv"]["url"]
    assert _read(client.get(link).content)[1][6] == "Вечернее видео"
    core.put(db, "timezone", "America/Chicago")  # Same local date, different calendar boundaries.
    assert client.get(link).status_code == 403
    core.put(db, "timezone", "America/New_York")
    stamp += 60
    assert client.get(link).status_code == 409
    new = client.get("/api/app/stats?days=7", headers=headers()).json()
    assert new["end"] != report["end"] and client.get(new["csv"]["url"]).status_code == 200
