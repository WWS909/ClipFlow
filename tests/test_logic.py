"""Pure logic: signatures, schedule slots, captions, cookies, feeds, parts."""

import time
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from fastapi import HTTPException

from app import auth, browser, montage, pipeline, scheduler, sources
from app.uploaders import split_hashtags
from app.uploaders.tiktok_api import chunk_plan

MSK = ZoneInfo("Europe/Moscow")


def ts(s: str) -> int:
    return int(datetime.strptime(s, "%Y-%m-%d %H:%M").replace(tzinfo=MSK).timestamp())


# ---------------------------------------------------------------- auth
def test_init_data_roundtrip():
    data = auth.sign_init_data({"id": 42, "first_name": "A"}, "1:T")
    assert auth.verify_init_data(data, "1:T")["id"] == 42


def test_init_data_bad_signature_and_age():
    data = auth.sign_init_data({"id": 42}, "1:T")
    with pytest.raises(HTTPException):
        auth.verify_init_data(data, "1:OTHER")
    old = auth.sign_init_data({"id": 42}, "1:T", auth_date=int(time.time()) - 3 * 86400)
    with pytest.raises(HTTPException):
        auth.verify_init_data(old, "1:T")
    with pytest.raises(HTTPException):
        auth.verify_init_data("hash=zz&user=%7B%7D", "1:T")


# ---------------------------------------------------------------- schedule
def test_slot_inside_window():
    s = {"windows": ["10:00-13:00", "18:00-22:00"], "per_day": 3, "gap": 60, "jitter": 0}
    assert scheduler.next_slot(s, [], ts("2026-11-16 08:15"), MSK) == ts("2026-11-16 10:00")
    assert scheduler.next_slot(s, [], ts("2026-11-16 14:00"), MSK) == ts("2026-11-16 18:00")
    assert scheduler.next_slot(s, [], ts("2026-11-16 22:30"), MSK) == ts("2026-11-17 10:00")


def test_slot_gap_and_daily_limit():
    s = {"windows": ["10:00-22:00"], "per_day": 2, "gap": 90, "jitter": 0}
    taken = [ts("2026-11-16 10:00")]
    assert scheduler.next_slot(s, taken, ts("2026-11-16 10:05"), MSK) == ts("2026-11-16 11:30")
    taken.append(ts("2026-11-16 11:30"))
    assert scheduler.next_slot(s, taken, ts("2026-11-16 11:35"), MSK) == ts("2026-11-17 10:00")


def test_slot_jitter_stays_in_window():
    s = {"windows": ["10:00-10:30"], "per_day": 0, "gap": 0, "jitter": 20}
    for seed in range(30):
        slot = scheduler.next_slot(s, [], ts("2026-11-16 09:00"), MSK, seed=seed)
        local = datetime.fromtimestamp(slot, MSK)
        assert local.hour == 10 and local.minute < 30


def test_slot_over_midnight_window():
    s = {"windows": ["22:00-02:00"], "per_day": 0, "gap": 0, "jitter": 0}
    assert scheduler.next_slot(s, [], ts("2026-11-16 23:10"), MSK) == ts("2026-11-16 23:10")
    assert scheduler.next_slot(s, [], ts("2026-11-17 01:30"), MSK) == ts("2026-11-17 01:30")
    assert scheduler.next_slot(s, [], ts("2026-11-17 03:00"), MSK) == ts("2026-11-17 22:00")


def test_bad_windows_fall_back_to_whole_day():
    n = scheduler.normalized({"windows": ["junk", "25:00-26:00"]})
    assert n["windows"] == [(0, 1440)]


# ---------------------------------------------------------------- captions
def test_caption_strips_tags_and_adds_hashtags():
    text = pipeline.build_caption("{title}\n\n{hashtags}", title="Кот и сосед #shorts #Short",
                                  hashtags="vpn, #лайфхак  reddit", strip_tags="#shorts #short")
    assert text == "Кот и сосед\n\n#vpn #лайфхак #reddit"


def test_caption_parts_and_limit():
    text = pipeline.build_caption("{title} {part_label}", title="История", part=2, parts=5)
    assert text == "История 2/5"
    long = pipeline.build_caption("{title}", title="x" * 3000, platform="tiktok")
    assert len(long) == 2200 and long.endswith("…")


def test_youtube_title_and_hashtag_split():
    title, desc = pipeline.youtube_title("Первая строка\n\nописание")
    assert title == "Первая строка" and desc.startswith("Первая")
    assert split_hashtags("Текст\nещё\n\n#vpn #кот") == ("Текст\nещё", ["vpn", "кот"])
    assert split_hashtags("без тегов") == ("без тегов", [])


# ---------------------------------------------------------------- cookies
NETSCAPE = (".tiktok.com\tTRUE\t/\tTRUE\t1999999999\tsessionid\tabc\n"
            "#HttpOnly_.tiktok.com\tTRUE\t/\tTRUE\t0\tsid_tt\tdef\n# comment\n")
JSON = ('[{"domain": ".youtube.com", "name": "SID", "value": "1", "path": "/", "expirationDate": 1999999999,'
        ' "sameSite": "no_restriction", "secure": false}, {"domain": ".google.com", "name": "NID", "value": "2"}]')


def test_parse_netscape_and_json_cookies():
    c = browser.parse_cookies(NETSCAPE)
    assert {x["name"] for x in c} == {"sessionid", "sid_tt"}
    assert next(x for x in c if x["name"] == "sid_tt")["httpOnly"]
    j = browser.parse_cookies(JSON)
    assert j[0]["sameSite"] == "None" and j[0]["secure"]
    assert browser.signed_in("tiktok", c) and browser.signed_in("youtube", j)
    with pytest.raises(browser.BrowserError):
        browser.parse_cookies("nothing here")


def test_parse_proxy():
    assert browser.parse_proxy("http://u:p@1.2.3.4:8080") == {"server": "http://1.2.3.4:8080",
                                                              "username": "u", "password": "p"}
    assert browser.parse_proxy("1.2.3.4:3128") == {"server": "http://1.2.3.4:3128"}
    assert browser.parse_proxy("") is None


# ---------------------------------------------------------------- feeds
FEED = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns:yt="http://www.youtube.com/xml/schemas/2015" xmlns:media="http://search.yahoo.com/mrss/"
      xmlns="http://www.w3.org/2005/Atom">
 <title>Канал</title>
 <entry><yt:videoId>AAAAAAAAAAA</yt:videoId><title>Шортс</title>
  <link rel="alternate" href="https://www.youtube.com/shorts/AAAAAAAAAAA"/>
  <published>2026-11-15T10:00:00+00:00</published>
  <media:group><media:description>описание</media:description></media:group></entry>
 <entry><yt:videoId>BBBBBBBBBBB</yt:videoId><title>Видео</title>
  <link rel="alternate" href="https://www.youtube.com/watch?v=BBBBBBBBBBB"/>
  <published>2026-11-14T10:00:00+00:00</published></entry>
</feed>"""


def test_parse_youtube_feed():
    f = sources.parse_youtube_feed(FEED)
    assert f["title"] == "Канал" and len(f["entries"]) == 2
    a, b = f["entries"]
    assert a["is_short"] and not b["is_short"] and a["description"] == "описание"
    assert a["published"] > b["published"]


def test_youtube_url_forms():
    assert sources.youtube_url("@name") == "https://www.youtube.com/@name"
    assert sources.youtube_url("name") == "https://www.youtube.com/@name"
    assert sources.youtube_url("UC" + "a" * 22).endswith("/channel/UC" + "a" * 22)
    assert sources.tiktok_url("@tabu") == "https://www.tiktok.com/@tabu"


# ---------------------------------------------------------------- montage planning
def test_split_points():
    assert montage.split_points(50, 60, 15) == [(0.0, 50)]
    assert montage.split_points(130, 60, 15) == [(0.0, 65.0), (65.0, 130)]   # 10 s tail spread out
    parts = montage.split_points(185, 60, 15)
    assert len(parts) == 3 and parts[-1][1] == 185


def test_banner_moment():
    assert montage.banner_moment({"at": "middle"}, 30) == 15
    assert montage.banner_moment({"at": "second", "second": 100}, 30) == 29.5
    t = montage.banner_moment({"at": "random", "from": 5, "to": 10}, 30, seed=3)
    assert 5 <= t <= 10 and t == montage.banner_moment({"at": "random", "from": 5, "to": 10}, 30, seed=3)


def test_merged_drops_unknown_keys():
    m = montage.merged({"banner": {"enabled": True, "evil": 1}, "nope": 2})
    assert m["banner"]["enabled"] and "evil" not in m["banner"] and "nope" not in m


def test_tiktok_chunk_plan():
    assert chunk_plan(3_000_000) == (3_000_000, 1)
    size, count = chunk_plan(55_000_000)
    assert size == 10 * 1024 * 1024 and count == 5     # the last chunk takes the remainder
