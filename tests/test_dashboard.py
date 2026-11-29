"""Farm health on /home and the login deeplink button."""
from __future__ import annotations

from tests.conftest import headers


def test_login_button_needs_https(monkeypatch):
    from app import tg
    from app.config import settings as env
    monkeypatch.setattr(env, "public_url", "http://relay.test")   # not https
    assert tg.login_button(5) is None
    monkeypatch.setattr(env, "public_url", "https://relay.test")
    btn = tg.login_button(5, "Войти")
    assert btn and btn["inline_keyboard"][0][0]["text"] == "Войти"
    url = btn["inline_keyboard"][0][0]["web_app"]["url"]
    assert "login=5" in url


def test_home_reports_account_health(client, db):
    h = headers()
    # One ok, one expired, one paused.
    from app.models import Account
    db.add_all([
        Account(platform="tiktok", status="ok"),
        Account(platform="tiktok", status="expired"),
        Account(platform="tiktok", status="ok", paused=True),
    ])
    db.commit()
    home = client.get("/api/app/home", headers=h).json()
    assert "health" in home
    hh = home["health"]
    assert hh["ok"] == 1
    assert hh["expired"] == 1
    assert hh["paused"] == 1
    assert home["accounts"] == 3


def test_home_health_cooldown_bucket(client, db):
    from app.models import Account, now
    db.add(Account(platform="tiktok", status="ok", cooldown_until=now() + 3600))
    db.commit()
    hh = client.get("/api/app/home", headers=headers()).json()["health"]
    assert hh["cooldown"] == 1
    assert hh["ok"] == 0
