"""Batch scheduling never publishes and never silently changes a reviewed plan."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from threading import Barrier
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import event

from app import core, safety
from app.models import Account, Event, Member, Post, now
from tests.conftest import headers
from tests.test_planner import ZONE, post, setup

URL = "/api/app/queue/series"


def create_rows(db, tmp_path, count=3, status="approval"):
    ch, acc = setup(db)
    ch.targets = [acc]
    start = (datetime.fromtimestamp(now(), ZONE) + timedelta(days=2)).replace(
        hour=10, minute=0, second=0, microsecond=0)
    rows = []
    for n in range(count):
        row = post(db, (ch, acc), 0 if status == "approval" else int(start.timestamp()) + 600*n,
                   title=f"Дорога на север · {n+1}", caption=f"Глава {n+1}", status=status)
        path = tmp_path / f"edit-{row.id}.mp4"
        path.write_bytes(b"test")
        row.clip.path = str(path)
        row.clip.item.status = "done"
        rows.append(row)
    db.commit()
    params = {"ids": [p.id for p in rows], "status": status, "gap": 30, "zone": ZONE.key,
              "local_time": start.strftime("%Y-%m-%dT%H:%M")}
    return ch, acc, rows, params, int(start.timestamp())


def preview(client, request):
    res = client.post(URL, headers=headers(), json=request)
    assert res.status_code == 200, res.text
    assert res.json()["saved"] is False
    return res.json()


def test_preview_then_confirm_with_channel_limits(client, db, tmp_path, sent):
    ch, acc, rows, body, start = create_rows(db, tmp_path)
    ch.schedule = {"windows": ["10:00-12:00"], "per_day": 2, "gap": 45, "jitter": 90}
    rows[0].tg_chat, rows[0].tg_message = 111, 42
    account_data = "private destination value"
    acc.api = {"open_id": account_data}
    db.commit()
    result = preview(client, body)
    assert account_data not in str(result)
    assert not sent and not db.query(Event).count()
    db.expire_all()
    assert all(p.status == "approval" and not p.scheduled_at for p in rows)
    times = [start, start+45*60, start+86400]
    assert [r["at"] for r in result["rows"]] == times
    confirmed = {**body, "confirm": result["confirm"]}
    response = client.post(URL, headers=headers(), json=confirmed)
    assert response.status_code == 200, response.text
    assert response.json()["saved"]
    db.expire_all()
    assert [p.scheduled_at for p in rows] == times
    assert all(p.status == "scheduled" for p in rows)
    assert [name for name, _ in sent] == ["editMessageReplyMarkup"]
    assert client.post(URL, headers=headers(), json=confirmed).status_code == 409
    assert db.query(Event).count() == len(rows)


@pytest.mark.parametrize("change", ["time", "caption", "target", "zone", "actor", "file", "limit", "schedule",
                                     "booking", "approval", "gap", "new_account"])
def test_confirmation_rechecks_the_whole_plan(client, db, tmp_path, sent, change):
    ch, acc, rows, body, start = create_rows(db, tmp_path)
    ch.schedule = {"windows": [], "gap": 20, "jitter": 0}
    db.add(Member(tg_id=222, role="editor"))
    db.commit()
    result = preview(client, body)
    body["confirm"] = result["confirm"]
    expected = 409
    if change == "time":
        body["local_time"] = body["local_time"][:-2] + "01"
    elif change == "caption":
        rows[-1].caption = "Modified after review"
    elif change == "target":
        ch.targets = []
        expected = 404
    elif change == "zone":
        core.put(db, "timezone", "UTC")
    elif change == "file":
        (tmp_path / f"edit-{rows[-1].id}.mp4").unlink()
    elif change == "limit":
        acc.options = {"per_day": 1}
    elif change == "schedule":
        ch.schedule = {**ch.schedule, "delay": 30}
    elif change == "booking":
        post(db, (ch, acc), start)
    elif change == "approval":
        rows[-1].status = "skipped"
    elif change == "gap":
        body["gap"] = 20
    elif change == "new_account":
        acc.api = {"open_id": "new destination"}
    db.commit()
    res = client.post(URL, headers=headers(222 if change == "actor" else 111), json=body)
    assert res.status_code == expected, res.text
    db.expire_all()
    assert not db.query(Event).count() and not sent
    assert all(p.status == "approval" and not p.scheduled_at for p in rows[:-1])


def test_reschedule_replaces_only_selected_bookings(client, db, tmp_path):
    ch, acc, rows, body, start = create_rows(db, tmp_path, status="scheduled")
    ch.schedule = {"windows": [], "per_day": 0, "gap": 30}
    body["ids"] = [rows[1].id, rows[0].id]
    rows[1].immediate_until = start
    rows[1].attempts = 1
    db.commit()
    result = preview(client, body)
    assert [r["old"] for r in result["rows"]] == [start+600, start]
    assert [r["at"] for r in result["rows"]] == [start+3000, start+4800]
    assert client.post(URL, headers=headers(), json={**body, "confirm": result["confirm"]}).is_success
    db.expire_all()
    assert [p.scheduled_at for p in rows] == [start+4800, start+3000, start+1200]
    assert rows[1].immediate_until == 0 and rows[1].attempts == 1


def test_series_access_and_direct_post_boundary(client, db, tmp_path):
    ch, acc, rows, body, start = create_rows(db, tmp_path)
    other, hidden = setup(db, "Other")
    db.add_all([Member(tg_id=222, role="editor", profiles=[other.profile_id]),
                Member(tg_id=333, role="viewer")])
    db.commit()
    for h, code in [(headers(222), 404), (headers(333), 403), ({**headers(), "X-Profile": str(other.profile_id)}, 404)]:
        assert client.post(URL, headers=h, json=body).status_code == code
    acc.method, acc.api = "api", {"mode": "direct"}
    db.commit()
    result = client.post(URL, headers=headers(), json=body)
    assert result.status_code == 409 and result.json()["detail"]["reason"] == "direct"
    acc.method, acc.api = "web", {}
    ch.targets.append(hidden)
    rows[0].account = hidden
    db.add(Member(tg_id=444, role="editor", profiles=[ch.profile_id]))
    db.commit()
    assert client.post(URL, headers=headers(444), json=body).status_code == 404
    assert client.get(f"/api/app/posts/{rows[0].id}/slot?not_before={start}", headers=headers(444)).status_code == 404


def test_sequence_guards_both_sides_of_a_split(client, db, tmp_path):
    ch, acc, rows, body, start = create_rows(db, tmp_path)
    for n, p in enumerate(rows):
        p.clip.item_id = rows[0].clip.item_id
        p.clip.part, p.clip.parts = n + 1, 3
    db.commit()
    result = preview(client, {**body, "ids": list(reversed(body["ids"]))})
    assert [r["part"] for r in result["rows"]] == [1, 2, 3]
    only_middle = {**body, "ids": [rows[1].id]}
    res = client.post(URL, headers=headers(), json=only_middle)
    assert res.status_code == 409 and res.json()["detail"]["reason"] == "previous"
    rows[0].status, rows[0].scheduled_at = "scheduled", start + 60
    rows[2].status, rows[2].scheduled_at = "scheduled", start + 120
    db.commit()
    res = client.post(URL, headers=headers(), json=only_middle)
    assert res.status_code == 409 and res.json()["detail"]["reason"] == "following"
    rows[-1].scheduled_at += 60
    db.commit()
    assert preview(client, only_middle)["rows"][0]["at"] == start + 120


def test_destination_spacing_and_shared_approval_message(client, db, tmp_path, sent):
    ch, acc, rows, body, start = create_rows(db, tmp_path, count=2)
    second = Account(name="Second", platform="youtube", profile_id=ch.profile_id)
    ch.targets.append(second)
    rows[1].account = second
    rows[0].tg_chat, rows[0].tg_message = 111, 24
    db.add(Post(channel_id=ch.id, account=second, clip_id=rows[0].clip_id, status="approval",
                tg_chat=111, tg_message=24))
    db.commit()
    result = preview(client, body)
    assert [r["at"] for r in result["rows"]] == [start, start + safety.SAME_ADDRESS_GAP]
    assert client.post(URL, headers=headers(), json={**body, "confirm": result["confirm"]}).is_success
    assert not sent


def test_unambiguous_phone_time_and_input_limits(client, db, tmp_path):
    _, _, rows, body, start = create_rows(db, tmp_path)
    device = ZoneInfo("Asia/Tokyo")
    local = datetime.fromtimestamp(start, device).strftime("%Y-%m-%dT%H:%M")
    assert preview(client, {**body, "device_zone": device.key, "local_time": local})["rows"][0]["at"] == start
    for updates in ({"gap": 0}, {"gap": 10081}, {"ids": []}, {"ids": [1]*26}, {"ids": [rows[0].id]*2}):
        assert client.post(URL, headers=headers(), json={**body, **updates}).status_code == 422
    for local in ["2026-03-08T02:30", "2026-11-01T01:15"]:
        res = client.post(URL, headers=headers(), json={**body, "local_time": local, "device_zone": "America/New_York"})
        assert res.status_code == 409 and res.json()["detail"]["reason"] == "clock"


def test_preview_is_read_only_and_query_count_is_bounded(client, db, tmp_path):
    _, _, _, body, _ = create_rows(db, tmp_path, count=25)
    statements = []
    engine = db.get_bind()
    def log(conn, cursor, statement, *args):
        statements.append(statement.lstrip().split()[0].upper())
    event.listen(engine, "before_cursor_execute", log)
    try:
        preview(client, {**body, "ids": body["ids"][:1]})
        initial = len(statements)
        statements.clear()
        preview(client, body)
        assert set(statements) == {"SELECT"} and len(statements) == initial
    finally:
        event.remove(engine, "before_cursor_execute", log)


def test_concurrent_confirmations_reserve_a_slot_once(client, db, tmp_path):
    ch, acc, rows, body, _ = create_rows(db, tmp_path, count=2)
    ch.schedule = {"windows": [], "gap": 30}
    db.commit()
    plans = []
    for p in rows:
        request = {**body, "ids": [p.id]}
        plans.append({**request, "confirm": preview(client, request)["confirm"]})
    barrier = Barrier(2)
    def save(request):
        barrier.wait(timeout=10)
        return client.post(URL, headers=headers(), json=request).status_code
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(save, plans)) == [200, 409]
    db.expire_all()
    assert sorted(r.status for r in rows) == ["approval", "scheduled"]


def test_confirm_across_separate_channels_with_shared_posting_window(client, db, tmp_path):
    # Separate channels and accounts can still need spacing between uploads.
    plans = []
    for _ in range(2):
        ch, acc, rows, body, _ = create_rows(db, tmp_path, count=1)
        plans.append({**body, "confirm": preview(client, body)["confirm"]})
    barrier = Barrier(2)
    def confirm(request):
        barrier.wait(timeout=10)
        return client.post(URL, headers=headers(), json=request).status_code
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(confirm, plans)) == [200, 409]
    assert db.query(Post).filter_by(status="scheduled").count() == 1


def test_unchanged_scheduled_post_creates_no_extra_history(client, db, tmp_path):
    _, _, _, params, _ = create_rows(db, tmp_path, count=1, status="scheduled")
    params["confirm"] = preview(client, params)["confirm"]
    for _ in range(2):
        assert client.post(URL, headers=headers(), json=params).is_success
    assert db.query(Event).count() == 0
