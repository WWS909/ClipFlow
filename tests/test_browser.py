"""The remote sign-in window with a real browser (skipped where none is installed)."""

import json
import shutil
from types import SimpleNamespace

import pytest

from app import browser
from app.config import settings as env

CHROME = shutil.which("google-chrome") or shutil.which("chromium")
PAGE = ("data:text/html,<input id=q autofocus style='font-size:40px;width:90%'>"
        "<button onclick=\"document.cookie='sessionid=x'\" style='width:100%;height:300px'>go</button>")


@pytest.mark.skipif(not CHROME, reason="no browser here")
def test_remote_session_taps_types_and_saves(tmp_path, monkeypatch):
    pytest.importorskip("playwright")
    monkeypatch.setattr(env, "browser_path", CHROME)
    monkeypatch.setattr(env, "data_dir", tmp_path)
    monkeypatch.setitem(browser.LOGIN_URLS, "tiktok", PAGE)
    acc = SimpleNamespace(id=7, platform="tiktok", proxy="")
    s = browser.start_login(acc)
    try:
        frame = s.call("frame")
        assert frame[:2] == b"\xff\xd8"                         # a JPEG picture of the page
        s.call("tap", x=0.2, y=0.05)
        s.call("type", text="hello")
        s.call("key", key="Enter")
        with pytest.raises(browser.BrowserError):
            s.call("finish")                                     # no session cookie yet
        with pytest.raises(browser.BrowserError):
            s.call("key", key="Control+W")                       # only safe keys
        with pytest.raises(browser.BrowserError):
            s.call("goto", url="https://evil.example/")
        assert s.call("status")["signed_in"] is False
    finally:
        s.call("cancel")
    assert not browser.session_file(7).exists()


def test_import_cookies_writes_state(tmp_path, monkeypatch):
    monkeypatch.setattr(env, "data_dir", tmp_path)
    acc = SimpleNamespace(id=3, platform="tiktok")
    n = browser.import_cookies(acc, ".tiktok.com\tTRUE\t/\tTRUE\t1999999999\tsessionid\tabc\n"
                                    ".example.com\tTRUE\t/\tTRUE\t0\tother\t1\n")
    assert n == 1
    state = json.loads(browser.session_file(3).read_text())
    assert state["cookies"][0]["name"] == "sessionid"
    with pytest.raises(browser.BrowserError):
        browser.import_cookies(acc, ".tiktok.com\tTRUE\t/\tTRUE\t0\tlang\ten\n")   # not signed in


def test_autosave_is_scoped_and_keeps_previous_session_until_sign_in(tmp_path, monkeypatch):
    monkeypatch.setattr(env, "data_dir", tmp_path)
    session = browser.RemoteSession(8, "tiktok", "", 111)
    profile = browser.profile_dir(8)
    old = {"domain": ".tiktok.com", "name": "sessionid", "value": "previous"}
    current = {**old, "value": "current"}
    unrelated = {**old, "domain": ".tiktok.com.example.test"}
    browser.save_cookies(8, [old])
    page = SimpleNamespace(url="https://www.tiktok.com/login")
    assert not session._save_if_signed_in(SimpleNamespace(cookies=lambda: [unrelated]), page)
    assert profile.exists()
    assert json.loads(browser.session_file(8).read_text())["cookies"] == [old]
    assert session._save_if_signed_in(SimpleNamespace(cookies=lambda: [current, unrelated]), page)
    path = browser.session_file(8)
    assert json.loads(path.read_text())["cookies"] == [current]
    assert path.stat().st_mode & 0o777 == 0o600
    assert not profile.exists()


def test_remote_session_is_bound_to_its_telegram_user(monkeypatch):
    session = browser.RemoteSession(8, "tiktok", "", 111)
    monkeypatch.setitem(browser._sessions, session.id, session)
    assert browser.get_login(session.id, 111) is session
    with pytest.raises(browser.BrowserError):
        browser.get_login(session.id, 222)
