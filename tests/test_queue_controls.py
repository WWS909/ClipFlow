"""What happens to queued work when an editor changes a channel or caption."""
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from app import pipeline, scheduler
from app.models import Account, Post, now
from tests.conftest import headers
from tests.test_planner import post, setup


@pytest.mark.parametrize("window", ["25:00-05:00", "13:75-15:30", "23:00-24:01", "01:00-01:00", "09:00-"])
def test_bad_windows_do_not_silently_enable_all_day(client, db, window):
    ch, _ = setup(db)
    db.commit()
    res = client.put(f"/api/app/channels/{ch.id}", headers=headers(), json={
        "source_kind": "manual", "schedule": {"windows": [window]}})
    assert res.status_code == 400
    db.refresh(ch)
    assert ch.schedule["windows"] == ["00:00-24:00"]


def test_midnight_end_and_dst_changes():
    zone = ZoneInfo("America/New_York")

    def choose(day, hour, minute, window, expected, fold=0):
        start = datetime(2026, *day, hour, minute, tzinfo=zone)
        slot = scheduler.next_slot({"windows": [window], "jitter": 0}, [], int(start.timestamp()), zone)
        result = datetime.fromtimestamp(slot, zone)
        assert result.strftime("%d %H:%M") == expected
        assert result.fold == fold

    choose((4, 5), 9, 0, "22:00-00:00", "05 22:00")
    choose((4, 5), 23, 59, "22:00-00:00", "05 23:59")
    choose((4, 6), 0, 0, "22:00-00:00", "06 22:00")
    choose((3, 8), 1, 50, "02:30-03:15", "08 03:00")
    choose((11, 1), 1, 50, "01:10-01:30", "01 01:10", fold=1)


def test_removing_destination_leaves_delivery_history_and_unresolved_uploads(client, db):
    ch, acc = setup(db)
    ch.targets = [acc]
    states = ["approval", "scheduled", "published", "draft", "publishing", "failed"]
    rows = [post(db, (ch, acc), now(), status=s, needs_review=s == "failed") for s in states]
    rows[1].tiktok_check_until = now() + 3600
    db.commit()
    url = f"/api/app/channels/{ch.id}"
    body = {"source_kind": "manual", "targets": [], "previous_targets": [acc.id]}
    assert client.put(url, headers=headers(), json=body).is_success
    assert client.put(url, headers=headers(), json=body).status_code == 409
    db.expire_all()
    assert [p.status for p in rows] == ["skipped", "skipped", *states[2:]]
    assert rows[-1].needs_review


def test_add_destination_backfills_only_when_selected(client, db, tmp_path):
    ch, existing = setup(db)
    ch.targets = [existing]
    a, b = (Account(platform="youtube", name=str(i), profile_id=ch.profile_id) for i in range(2))
    db.add_all([a, b])
    old = post(db, (ch, existing), now(), status="published")
    old.clip.item.status = "done"
    file = tmp_path / "previous.mp4"
    file.write_bytes(b"test")
    old.clip.path = str(file)
    db.commit()
    path = f"/api/app/channels/{ch.id}"
    body = {"source_kind": "manual", "targets": [existing.id, a.id], "backfill": False}
    assert client.put(path, headers=headers(), json=body).is_success
    assert db.query(Post).count() == 1
    body["targets"].append(b.id)
    body["backfill"] = True
    assert client.put(path, headers=headers(), json=body).is_success
    assert sorted(p.account_id for p in db.query(Post)) == sorted([existing.id, b.id])


def test_editing_caption_does_not_overwrite_newer_text(client, db):
    pair = setup(db)
    pair[0].targets = [pair[1]]
    row = post(db, pair, now(), status="approval", caption="New")
    db.commit()
    path = f"/api/app/posts/{row.id}"
    for action in ["caption", "approve", "now", "skip"]:
        res = client.post(path, headers=headers(), json={"action": action, "caption": "Change",
                                                         "previous_caption": "Old"})
        assert res.status_code == 409
    assert client.post(path, headers=headers(), json={"action": "caption", "caption": "я" * 2201}).status_code == 400
    db.refresh(row)
    assert row.caption == "New" and row.status == "approval"


def test_no_slot_keeps_telegram_approval_buttons(client, db, sent, monkeypatch):
    pair = setup(db)
    pair[0].targets = [pair[1]]
    row = post(db, pair, 0, status="approval", tg_message=4, tg_chat=111)
    db.commit()
    monkeypatch.setattr(pipeline, "next_post_slot", lambda *_: 0)
    res = client.post(f"/api/app/posts/{row.id}", headers=headers(), json={"action": "approve"})
    assert res.status_code == 409
    assert not any(method == "editMessageReplyMarkup" for method, _ in sent)
    db.refresh(row)
    assert row.status == "approval"


def test_approval_card_schedules_one_destination_only(client, db, sent):
    channel, first = setup(db)
    second = Account(profile_id=channel.profile_id, platform="youtube")
    channel.targets = [first, second]
    row = post(db, (channel, first), 0, status="approval", tg_chat=111, tg_message=87)
    other = Post(channel_id=channel.id, account=second, clip_id=row.clip_id,
                 status="approval", tg_chat=111, tg_message=87)
    db.add(other)
    db.commit()
    assert client.post(f"/api/app/posts/{row.id}", headers=headers(), json={"action": "approve"}).is_success
    db.expire_all()
    assert row.status == "scheduled" and other.status == "approval"
    assert not any(method == "editMessageReplyMarkup" for method, _ in sent)
    # The remaining Telegram prompt cannot cancel the approved account.
    assert pipeline.skip_clip(db, row.clip_id) == 1
    db.expire_all()
    assert row.status == "scheduled" and other.status == "skipped"


def test_list_query_count_and_link_lookup(client, db):
    from sqlalchemy import event
    pair = setup(db)
    pair[0].targets = [pair[1]]
    for n in range(40):
        row = post(db, pair, now() + n * 60, status="scheduled")
    row.clip.item.source_vid = "A1b2C3d4E5f"
    row.clip.item.url = "https://www.youtube.com/shorts/A1b2C3d4E5f"
    row.youtube_heading = "Замёрзшее озеро"
    db.commit()

    def request(path, **params):
        queries = []

        def record(conn, cursor, statement, *args):
            if statement.upper().startswith("SELECT"):
                queries.append(statement)

        engine = db.get_bind()
        event.listen(engine, "before_cursor_execute", record)
        try:
            result = client.get(path, params=params, headers=headers())
            assert result.is_success
            return result.json(), len(queries)
        finally:
            event.remove(engine, "before_cursor_execute", record)

    page = "/api/app/posts"
    _, small = request(page, status="scheduled", limit=1)
    results, big = request(page, status="scheduled", limit=40)
    assert len(results) == 40 and small == big
    assert big <= 3
    for search in ["https://youtu.be/A1b2C3d4E5f?t=8", "замёрзшее", "A1b2C3d4E5f"]:
        found, _ = request(page, search=search)
        assert [r["id"] for r in found] == [row.id]
    items, _ = request("/api/app/items", search="https://youtu.be/A1b2C3d4E5f")
    assert len(items) == 1
    for n in range(10):
        setup(db, f"Channel {n}")
    db.commit()
    channels, queries = request("/api/app/channels")
    assert len(channels) == 11 and channels[0]["queued"] == 40
    assert queries <= 7


def test_disconnected_upload_does_not_leave_a_partial_file(tmp_path):
    import asyncio
    from app.api import _save_upload

    class BrokenUpload:
        first = True

        async def read(self, count):
            if self.first:
                self.first = False
                return b"an unfinished upload"
            raise ConnectionError("transfer interrupted")

    dest = tmp_path / "partial.mp4"
    with pytest.raises(ConnectionError):
        asyncio.run(_save_upload(BrokenUpload(), dest, 1))
    assert not dest.exists()
