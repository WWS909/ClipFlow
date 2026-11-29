"""Bulk intake and bulk-edit planning."""
from __future__ import annotations

import io
import json
import zipfile
from types import SimpleNamespace

import pytest

from app import farm


# ------------------------------------------------------------------ parsing
def _nets(lines: list[tuple[str, str]]) -> str:
    """Build a tiny Netscape cookies.txt from (name, value) pairs."""
    out = ["# Netscape HTTP Cookie File"]
    for name, value in lines:
        # domain, tailmatch, path, secure, expires, name, value
        out.append(f".tiktok.com\tTRUE\t/\tTRUE\t9999999999\t{name}\t{value}")
    return "\n".join(out) + "\n"


def test_looks_like_cookies_detects_netscape_and_json():
    assert farm._looks_like_cookies(_nets([("sessionid", "x")]))
    assert farm._looks_like_cookies(json.dumps(
        [{"name": "sessionid", "value": "x", "domain": ".tiktok.com"}]))
    assert not farm._looks_like_cookies("hello world")
    assert not farm._looks_like_cookies("")
    assert not farm._looks_like_cookies("[]")


def test_nickname_strips_shop_junk():
    assert farm._nickname_from("coolguy.cookies") == "coolguy"
    assert farm._nickname_from("Vadim | $3") == "Vadim"
    assert farm._nickname_from("alex - shop") == "alex"


def test_parse_single_cookies_file():
    text = _nets([("sessionid", "aaa"), ("tt_webid", "bbb")])
    rows = farm.parse_bulk(text.encode(), "mycreator.txt")
    assert len(rows) == 1
    assert rows[0].label == "mycreator"
    assert rows[0].cookies_text == text
    assert rows[0].error == ""


def test_parse_single_file_rejects_non_cookies():
    rows = farm.parse_bulk(b"hello", "notes.txt")
    assert len(rows) == 1
    assert rows[0].error and not rows[0].cookies_text


def _make_zip(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return buf.getvalue()


def test_parse_flat_zip():
    zip_bytes = _make_zip({
        "alex.txt": _nets([("sessionid", "1")]).encode(),
        "bob.json": json.dumps([{"name": "sessionid", "value": "2",
                                 "domain": ".tiktok.com"}]).encode(),
    })
    rows = farm.parse_bulk(zip_bytes, "pack.zip")
    labels = sorted(r.label for r in rows)
    assert labels == ["alex", "bob"]
    assert all(r.cookies_text and not r.error for r in rows)


def test_parse_nested_zip_with_meta_and_avatar():
    meta = json.dumps({"name": "shiny", "proxy": "http://u:p@h:1080",
                       "nickname": "Shiny One", "bio": "hi"}).encode()
    png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 50
    zip_bytes = _make_zip({
        "acc-7/cookies.txt": _nets([("sessionid", "z")]).encode(),
        "acc-7/meta.json": meta,
        "acc-7/avatar.png": png,
        "acc-7/readme.md": b"ignored",
    })
    rows = farm.parse_bulk(zip_bytes, "x.zip")
    assert len(rows) == 1
    r = rows[0]
    assert r.label == "shiny"
    assert r.proxy == "http://u:p@h:1080"
    assert r.nickname == "Shiny One"
    assert r.bio == "hi"
    assert r.avatar_bytes.startswith(b"\x89PNG")


def test_parse_zip_reports_folder_without_cookies():
    zip_bytes = _make_zip({
        "empty/meta.json": b"{}",
        "empty/avatar.jpg": b"\xff\xd8\xff\xe0",
    })
    rows = farm.parse_bulk(zip_bytes, "x.zip")
    assert len(rows) == 1
    assert rows[0].error and "cookies" in rows[0].error.lower()


# ------------------------------------------------------------------ import_rows against the db
def test_import_rows_creates_accounts(db, tmp_path):
    rows = [farm.ParsedAccount(label="good",
                               cookies_text=_nets([("sessionid", "yes")])),
            farm.ParsedAccount(label="bad",
                               cookies_text="", error="no cookies")]
    report = farm.import_rows(db, rows, profile_id=None, platform="tiktok")
    assert report["count"] == 1
    assert len(report["errors"]) == 1
    assert report["errors"][0]["label"] == "bad"
    from app.models import Account
    acc = db.get(Account, report["ok"][0])
    assert acc is not None
    assert acc.platform == "tiktok"
    assert acc.name == "good"
    assert acc.status == "new"


def test_import_rows_rejects_bad_cookies(db):
    rows = [farm.ParsedAccount(label="bogus",
                               cookies_text="not a cookies file at all")]
    report = farm.import_rows(db, rows, profile_id=None)
    assert report["count"] == 0
    assert report["errors"][0]["label"] == "bogus"


def test_import_rows_saves_pending_avatar(db, tmp_path, monkeypatch):
    from app import browser
    monkeypatch.setattr(browser, "profile_dir", lambda aid: tmp_path / str(aid))
    (tmp_path).mkdir(parents=True, exist_ok=True)
    rows = [farm.ParsedAccount(
        label="alex", cookies_text=_nets([("sessionid", "yes")]),
        avatar_bytes=b"\x89PNG\r\n\x1a\n" + b"\x00" * 32, avatar_name="pic.png")]
    report = farm.import_rows(db, rows, profile_id=None)
    aid = report["ok"][0]
    assert (tmp_path / str(aid) / "pending_avatar.png").exists()


# ------------------------------------------------------------------ bulk edit queue
def test_start_bulk_edit_schedules_task(monkeypatch):
    # Stop the worker before it actually runs — we are only testing that
    # the task is registered and the view is complete.
    monkeypatch.setattr(farm.threading, "Thread",
                        lambda target, args, name, daemon: SimpleNamespace(start=lambda: None))
    t = farm.start_bulk_edit([1, 2, 3], nickname="Hi", bio="",
                             avatar_path="", gap=(2, 4))
    assert t.account_ids == [1, 2, 3]
    assert t.nickname == "Hi"
    assert t.gap_min == 2 and t.gap_max == 4
    view = farm.task_view(t)
    assert view["total"] == 3
    assert view["fields"]["nickname"] is True
    assert view["fields"]["bio"] is False
    assert farm.get_task(t.id) is t
    assert t in farm.list_tasks()
    assert farm.stop_task(t.id) is True
    assert farm.stop_task("missing") is False


def test_bulk_edit_stop_is_respected(monkeypatch):
    # Pre-flag the task as stopped before the worker thread runs; nothing
    # should open a browser.
    seen: list[int] = []

    class DummyMod:
        @staticmethod
        def update_profile(acc, **kw):
            seen.append(acc.id)
    monkeypatch.setitem(__import__("sys").modules, "app.uploaders.tiktok_web", DummyMod)

    def thread_shim(target, args, name, daemon):
        # Flip the stop bit before the target gets to look at it.
        tid = args[0]
        farm._tasks[tid].stopped = True
        return SimpleNamespace(start=lambda: target(*args))
    monkeypatch.setattr(farm.threading, "Thread", thread_shim)

    t = farm.start_bulk_edit([1, 2, 3], nickname="x", gap=(1, 1))
    assert seen == []
    assert t.finished is True
