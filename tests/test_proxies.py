"""Proxy pool, rotation, bulk distribution and the graduated backoff."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from app import farm, safety


# ------------------------------------------------------------------ parse_proxy_list
def test_parse_proxy_list_accepts_three_shapes():
    text = """
    # one per line, blanks and comments OK
    1.1.1.1:8080
    2.2.2.2:8080:user:pass
    http://u:p@3.3.3.3:9000
    1.1.1.1:8080
    """
    out = farm.parse_proxy_list(text)
    assert out == [
        "http://1.1.1.1:8080",
        "http://user:pass@2.2.2.2:8080",
        "http://u:p@3.3.3.3:9000",
    ]


def test_parse_proxy_list_keeps_unknown_shape():
    out = farm.parse_proxy_list("weird line here")
    assert out == ["weird line here"]  # browser.parse_proxy will complain later


# ------------------------------------------------------------------ active / rotate
def _acc(options=None, proxy=""):
    return SimpleNamespace(id=1, proxy=proxy, options=options or {})


def test_active_proxy_falls_back_to_legacy_single():
    acc = _acc(proxy="http://1.1.1.1:1080")
    assert safety.active_proxy(acc) == "http://1.1.1.1:1080"
    assert safety.account_proxies(acc) == ["http://1.1.1.1:1080"]


def test_active_proxy_prefers_pool_over_legacy():
    acc = _acc(options={"proxies": ["a", "b"], "proxy_index": 1}, proxy="legacy")
    assert safety.account_proxies(acc) == ["a", "b"]
    assert safety.active_proxy(acc) == "b"


def test_active_proxy_empty():
    acc = _acc()
    assert safety.account_proxies(acc) == []
    assert safety.active_proxy(acc) == ""


def test_rotate_proxy_advances_and_wraps(db):
    from app.models import Account
    acc = Account(platform="tiktok", options={"proxies": ["a", "b", "c"]})
    db.add(acc); db.commit()
    assert safety.active_proxy(acc) == "a"
    assert safety.rotate_proxy(db, acc) == "b"
    assert safety.active_proxy(acc) == "b"
    assert safety.rotate_proxy(db, acc) == "c"
    assert safety.rotate_proxy(db, acc) == "a"


def test_rotate_proxy_noop_with_pool_of_one(db):
    from app.models import Account
    acc = Account(platform="tiktok", options={"proxies": ["only"]})
    db.add(acc); db.commit()
    assert safety.rotate_proxy(db, acc) == ""


# ------------------------------------------------------------------ distribute_proxies
def test_distribute_one_each(db):
    from app.models import Account
    accs = [Account(platform="tiktok") for _ in range(3)]
    for a in accs:
        db.add(a)
    db.commit()
    ids = [a.id for a in accs]
    r = farm.distribute_proxies(db, ids, ["p1", "p2"], mode="one_each")
    assert r["updated"] == 2
    db.refresh(accs[0]); db.refresh(accs[1]); db.refresh(accs[2])
    assert accs[0].proxy == "p1" and accs[1].proxy == "p2"
    # The third account kept its empty proxy — one_each doesn't invent one.
    assert accs[2].proxy == ""


def test_distribute_roundrobin(db):
    from app.models import Account
    accs = [Account(platform="tiktok") for _ in range(4)]
    for a in accs:
        db.add(a)
    db.commit()
    ids = [a.id for a in accs]
    r = farm.distribute_proxies(db, ids, ["p1", "p2"], mode="roundrobin")
    assert r["updated"] == 4
    for a in accs:
        db.refresh(a)
    assert [a.proxy for a in accs] == ["p1", "p2", "p1", "p2"]


def test_distribute_pool_gives_everyone_full_list(db):
    from app.models import Account
    accs = [Account(platform="tiktok") for _ in range(2)]
    for a in accs:
        db.add(a)
    db.commit()
    r = farm.distribute_proxies(db, [a.id for a in accs], ["p1", "p2", "p3"], mode="pool")
    assert r["updated"] == 2
    for a in accs:
        db.refresh(a)
        assert a.options["proxies"] == ["p1", "p2", "p3"]
        assert a.proxy == "p1"


def test_distribute_rejects_unknown_mode(db):
    with pytest.raises(ValueError):
        farm.distribute_proxies(db, [], ["x"], mode="nope")


# ------------------------------------------------------------------ proxy error detector
@pytest.mark.parametrize("msg", [
    "ERR_PROXY_CONNECTION_FAILED",
    "ERR_TUNNEL_CONNECTION_FAILED at host:port",
    "proxy timed out",
    "ECONNRESET",
    "407 Proxy Authentication Required",
    "ERR_SOCKS_CONNECTION_FAILED",
])
def test_proxy_error_detected(msg):
    assert safety.looks_like_proxy_error(msg)


@pytest.mark.parametrize("msg", [
    "post button did not appear",
    "video is too long",
    "selector not found",
])
def test_non_proxy_errors_pass(msg):
    assert not safety.looks_like_proxy_error(msg)


# ------------------------------------------------------------------ graduated backoff
def test_on_failure_backoff_grows_each_rest(db, monkeypatch):
    # Shim out the telegram side effect so the test doesn't try to talk out.
    from app import tg
    monkeypatch.setattr(tg, "to_errors", lambda *a, **kw: None)
    from app.models import Account
    acc = Account(platform="tiktok")
    db.add(acc); db.commit()
    import time as _t
    t0 = int(_t.time())
    rests_seen = []
    for expected in safety.COOL_BACKOFF:
        # Each sleep is triggered after FAILS_TO_COOL failures.
        for _ in range(safety.FAILS_TO_COOL):
            parked = safety.on_failure(db, acc, "generic error")
        assert parked is True
        db.refresh(acc)
        delta = acc.cooldown_until - t0
        # Give the clock a generous window — the test takes some ms.
        assert expected - 5 <= delta <= expected + 60
        rests_seen.append(int((acc.options or {}).get("rests") or 0))
    # The ladder tops out at the last rung; a fifth round stays at 24 h.
    for _ in range(safety.FAILS_TO_COOL):
        safety.on_failure(db, acc, "generic error")
    db.refresh(acc)
    assert acc.cooldown_until - t0 >= safety.COOL_BACKOFF[-1] - 5


def test_on_failure_platform_cooldown_words_jump_to_a_day(db, monkeypatch):
    from app import tg
    monkeypatch.setattr(tg, "to_errors", lambda *a, **kw: None)
    from app.models import Account
    acc = Account(platform="tiktok")
    db.add(acc); db.commit()
    import time as _t
    t0 = int(_t.time())
    # A single platform-shaped message is enough — no 3-strikes needed.
    parked = safety.on_failure(db, acc, "please try again later, suspicious activity")
    assert parked is True
    db.refresh(acc)
    assert acc.cooldown_until - t0 >= 23 * 3600


def test_on_success_shrinks_rests(db):
    from app.models import Account
    acc = Account(platform="tiktok", options={"rests": 3})
    db.add(acc); db.commit()
    safety.on_success_reset_rests(db, acc)
    db.refresh(acc)
    assert acc.options["rests"] == 2
    acc.options = {"rests": 0}; db.commit()
    safety.on_success_reset_rests(db, acc)   # already zero, stays zero
    db.refresh(acc)
    assert int(acc.options.get("rests") or 0) == 0
