"""Weekly calendar, access boundaries and rescheduling across time zones."""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from app import core, planner
from app.models import Account, Channel, Clip, Item, Member, Post, Profile, now
from tests.conftest import headers

URL = "/api/app/queue/calendar"
ZONE = ZoneInfo("Europe/Moscow")


def stamp(local, zone=ZONE):
    return int(datetime.fromisoformat(local).replace(tzinfo=zone).timestamp())


def setup(db, name="Main"):
    profile = Profile(name=name)
    db.add(profile)
    db.flush()
    channel = Channel(profile_id=profile.id, name=name, source_kind="manual",
                      schedule={"windows": ["00:00-24:00"], "per_day": 0, "gap": 0, "jitter": 0})
    acc = Account(profile_id=profile.id, platform="tiktok", name=name, status="ok")
    db.add_all([acc, channel])
    db.flush()
    return channel, acc


def post(db, pair, ts, title="Video", **kwargs):
    channel, acc = pair
    item = Item(channel_id=channel.id, source_vid=str(db.query(Item).count()), title=title)
    db.add(item)
    db.flush()
    clip = Clip(item_id=item.id, path="/test")
    db.add(clip)
    db.flush()
    row = Post(channel_id=channel.id, account_id=acc.id, clip_id=clip.id, scheduled_at=ts, **kwargs)
    db.add(row)
    db.flush()
    return row


def get(client, day="2026-12-15", h=None, **params):
    r = client.get(URL, headers=h or headers(), params={"day": day, **params})
    assert r.status_code == 200, r.text
    return r.json()


def test_actual_days_and_statuses(client, db, monkeypatch):
    ch, acc = pair = setup(db)
    acc.api = {"access_token": "private-token"}
    ch.enabled = False
    start = stamp("2026-12-15T00:00")
    monkeypatch.setattr(planner, "now", lambda: start + 300)
    first = post(db, pair, start)
    post(db, pair, start+1, status="publishing")
    post(db, pair, start+2, status="failed", needs_review=True)
    post(db, pair, start, status="published", published_at=start+86400)
    post(db, pair, start+86400, status="draft", published_at=start-1)
    post(db, pair, start, status="skipped")
    post(db, pair, start, status="approval")
    post(db, pair, 0, status="failed")
    post(db, pair, start, status="published", published_at=0)
    db.commit()
    result = client.get(URL, headers=headers()).json()
    assert result["today"] == result["date"] == "2026-12-15"
    assert result["tz"] == ZONE.key and result["oldest_late"] == result["date"]
    assert [d["total"] for d in result["days"]] == [1, 3, 1, 0, 0, 0, 0]
    assert result["days"][0]["counts"] == {"draft": 1}
    assert result["days"][2]["counts"] == {"published": 1}
    assert result["days"][1]["late"] == 1
    one, two, three = result["posts"]
    assert one["wait"] == "channel_paused" and one["late"] and one["id"] == first.id
    assert not two["late"] and not two["wait"] and three["needs_review"]
    assert "private-token" not in str(result)


def test_full_week_not_just_one_page(client, db):
    pair = setup(db)
    rows = [post(db, pair, stamp("2026-12-15T12:30")) for _ in range(32)]
    db.commit()
    a, b = get(client), get(client, offset=25)
    assert len(a["posts"]) == 25 and len(b["posts"]) == 7
    assert a["days"] == b["days"] and a["days"][1]["total"] == 32
    assert [r["id"] for r in a["posts"] + b["posts"]] == [r.id for r in rows]


def test_calendar_filters_and_access(client, db):
    ch, acc = setup(db)
    other, hidden = setup(db, "Separate")
    db.add(Member(tg_id=222, role="viewer", profiles=[ch.profile_id]))
    ts = stamp("2026-12-15T12:00")
    visible = post(db, (ch, acc), ts, "Ёлки", caption="АБВ_100%")
    post(db, (ch, acc), ts, caption="абвX100")
    post(db, (other, hidden), ts, "Private")
    post(db, (ch, hidden), ts, "Moved account")
    db.commit()
    assert client.get(URL).status_code in (401, 403)
    h = headers(222)
    assert len(get(client, h=h)["posts"]) == 2
    assert get(client, h=h, search="ёлКИ")["posts"][0]["id"] == visible.id
    assert len(get(client, h=h, search="абв_100%")["posts"]) == 1
    for filters in [{"channel": other.id}, {"account": hidden.id}, {"search": "Private"}]:
        result = get(client, h=h, **filters)
        assert not result["oldest_late"] and not result["posts"] and not any(d["total"] for d in result["days"])
    assert len(get(client, h={**headers(), "X-Profile": str(other.profile_id)})["posts"]) == 1
    assert get(client, account=acc.id, channel=other.id)["posts"] == []
    assert client.get(f"/api/app/posts/{visible.id}/slot?not_before={now()+1000}", headers=h).status_code == 403


@pytest.mark.parametrize("day,hours", [("2026-03-08", 23), ("2026-11-01", 25)])
def test_daylight_saving_day(client, db, day, hours):
    zone = ZoneInfo("America/New_York")
    core.put(db, "timezone", zone.key)
    pair = setup(db)
    start = stamp(day, zone)
    for seconds in [-1, 0, hours*3600-1, hours*3600]:
        post(db, pair, start+seconds)
    db.commit()
    result = get(client, day=day)
    assert [p["at"] for p in result["posts"]] == [start, start+hours*3600-1]
    assert [d["total"] for d in result["days"]] == [0, 0, 0, 0, 0, 1, 2]


def test_previous_part_review_and_global_pause(client, db):
    pair = setup(db)
    ts = stamp("2026-12-15T12:00")
    first = post(db, pair, ts)
    pair[1].method, pair[1].api = "api", {"mode": "direct"}
    second = Clip(item_id=first.clip.item_id, path="/test", part=2, parts=2)
    db.add(second)
    db.flush()
    db.add(Post(channel_id=first.channel_id, account_id=first.account_id, clip_id=second.id, scheduled_at=ts+60))
    core.put(db, "paused", "1")
    result = get(client)
    assert result["paused"] and all(p["review"] for p in result["posts"])
    assert result["posts"][1]["wait"] == "previous_part"


@pytest.mark.parametrize("params", [{"day": "bad"}, {"day": "9999-12-31"}, {"limit": 101}, {"offset": -1}])
def test_bad_calendar_input(client, params):
    assert client.get(URL, headers=headers(), params=params).status_code in (400, 422)


def test_local_slot_and_concurrent_move(client, db):
    pair = setup(db)
    ts = now() + 7200
    p = post(db, pair, ts)
    db.commit()
    url = f"/api/app/posts/{p.id}"
    local = (datetime.now(ZONE) + timedelta(days=2)).strftime("%Y-%m-%dT14:15")
    args = {"local_time": local, "zone": ZONE.key}
    r = client.get(url + "/slot", headers=headers(), params=args)
    assert r.status_code == 200, r.text
    result = r.json()
    assert result["at"] == result["not_before"] == stamp(local)
    body = {"action": "reschedule", "at": result["not_before"], "expected_at": result["at"],
            "original_at": result["original_at"], "original_status": result["original_status"], "zone": ZONE.key}
    p.scheduled_at += 3600
    db.commit()
    assert client.post(url, headers=headers(), json=body).status_code == 409
    db.refresh(p)
    assert p.scheduled_at == ts + 3600
    body["original_at"] = p.scheduled_at
    assert client.post(url, headers=headers(), json=body).status_code == 200
    assert get(client, day=local[:10])["posts"][0]["at"] == stamp(local)


def test_reject_ambiguous_time_or_zone_change(client, db):
    pair = setup(db)
    p = post(db, pair, now()+3600)
    zone = "America/New_York"
    core.put(db, "timezone", zone)
    for value in ("2026-03-08T02:30", "2026-11-01T01:30", "2026-02-29T18:00"):
        with pytest.raises(ValueError):
            planner.local_timestamp(value, ZoneInfo(zone))
        r = client.get(f"/api/app/posts/{p.id}/slot", headers=headers(), params={"local_time": value, "zone": zone})
        assert r.status_code == 400 and "Invalid or repeated" in r.text
    r = client.get(f"/api/app/posts/{p.id}/slot", headers=headers(), params={"local_time": "2026-12-15T08:00", "zone": "UTC"})
    assert r.status_code == 409


def test_device_time_can_cross_schedule_midnight(client, db):
    p = post(db, setup(db), now() + 7200)
    db.commit()
    url = f"/api/app/posts/{p.id}/slot"
    device = ZoneInfo("America/New_York")
    local = (datetime.now(device) + timedelta(days=3)).strftime("%Y-%m-%dT22:30")
    args = {"local_time": local, "zone": ZONE.key, "device_zone": device.key}
    response = client.get(url, headers=headers(), params=args)
    assert response.status_code == 200, response.text
    assert response.json()["not_before"] == stamp(local, device)
    assert datetime.fromtimestamp(response.json()["at"], ZONE).date() > datetime.fromisoformat(local).date()
    args["device_zone"] = "Unknown/Timezone"
    assert client.get(url, headers=headers(), params=args).status_code == 400
    args["device_zone"] = "../../invalid"
    assert client.get(url, headers=headers(), params=args).status_code == 400
