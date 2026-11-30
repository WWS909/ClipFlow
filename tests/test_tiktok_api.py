"""The TikTok Content Posting API flow with TikTok's answers imitated."""

import time
from types import SimpleNamespace

import httpx
import pytest

from app.uploaders import Job, SessionExpired, UploadError, tiktok_api


class Resp:
    def __init__(self, data, status=200):
        self._data, self.status_code = data, status

    def json(self):
        return self._data


@pytest.fixture()
def tiktok(monkeypatch, tmp_path):
    calls = []
    statuses = iter(["PROCESSING_UPLOAD", "SEND_TO_USER_INBOX"])

    def post(url, json=None, data=None, headers=None, timeout=None):
        calls.append(("POST", url.split("open.tiktokapis.com")[-1], json or data))
        path = url.split("open.tiktokapis.com")[-1]
        if path.startswith("/v2/oauth/token/"):
            return Resp({"access_token": "new", "refresh_token": "r2", "expires_in": 86400, "open_id": "o"})
        if "creator_info" in path:
            return Resp({"data": {"creator_username": "tabu", "privacy_level_options": ["SELF_ONLY"]},
                         "error": {"code": "ok"}})
        if "/init/" in path:
            return Resp({"data": {"publish_id": "p1", "upload_url": "https://upload.test/x"}, "error": {"code": "ok"}})
        if "status/fetch" in path:
            return Resp({"data": {"status": next(statuses)}, "error": {"code": "ok"}})
        return Resp({"error": {"code": "internal_error"}})

    def put(url, content=None, headers=None, timeout=None):
        calls.append(("PUT", headers["Content-Range"], len(content)))
        return Resp({}, 201)

    monkeypatch.setattr(httpx, "post", post)
    monkeypatch.setattr(httpx, "put", put)
    monkeypatch.setattr(tiktok_api, "_app", lambda: ("key", "secret"))
    monkeypatch.setattr(tiktok_api.time, "sleep", lambda s: None)
    clip = tmp_path / "c.mp4"
    clip.write_bytes(b"0" * 1000)
    return calls, clip


def acc(**api):
    base = {"access_token": "t", "refresh_token": "r", "expires_at": time.time() + 3600,
            "refresh_expires_at": time.time() + 86400, "mode": "inbox"}
    base.update(api)
    return SimpleNamespace(id=0, api=base)


def test_inbox_upload(tiktok):
    calls, clip = tiktok
    res = tiktok_api.publish(acc(), Job(path=clip, caption="Видео"))
    assert "inbox" in res.note
    assert res.draft
    assert ("PUT", "bytes 0-999/1000", 1000) in calls
    assert any("/v2/post/publish/inbox/video/init/" in c[1] for c in calls)


def test_channel_check_forces_inbox_on_direct_account(tiktok):
    calls, clip = tiktok
    res = tiktok_api.publish(acc(mode="direct"), Job(path=clip, caption=""), inbox_only=True)
    assert res.draft
    assert any(c[1] == "/v2/post/publish/inbox/video/init/" for c in calls)
    assert all(c[1] != "/v2/post/publish/video/init/" for c in calls)


def test_direct_post_uses_allowed_privacy_and_own_brand(tiktok):
    calls, clip = tiktok
    tiktok_api.publish(acc(mode="direct", privacy="PUBLIC_TO_EVERYONE"),
                       Job(path=clip, caption="Видео", options={"own_brand": True}))
    init = next(c for c in calls if c[1] == "/v2/post/publish/video/init/")[2]
    assert init["post_info"]["privacy_level"] == "SELF_ONLY"        # not audited: private only
    assert init["post_info"]["brand_organic_toggle"] is True


def test_expired_token_is_refreshed(tiktok, monkeypatch):
    calls, clip = tiktok
    a = acc(expires_at=time.time() - 10)
    monkeypatch.setattr("app.db.SessionLocal", lambda: _NoDb())
    tiktok_api.publish(a, Job(path=clip, caption="x"))
    assert a.api["access_token"] == "new"
    assert any(c[1] == "/v2/oauth/token/" for c in calls)


def test_no_tokens_means_expired(tiktok):
    _calls, clip = tiktok
    with pytest.raises(SessionExpired):
        tiktok_api.publish(SimpleNamespace(id=0, api={}), Job(path=clip, caption="x"))


def test_api_error_codes(monkeypatch):
    monkeypatch.setattr(httpx, "post", lambda *a, **k: Resp({"error": {"code": "spam_risk_too_many_posts"}}))
    with pytest.raises(UploadError) as e:
        tiktok_api._post("t", "/v2/post/publish/video/init/", {})
    assert e.value.retry
    monkeypatch.setattr(httpx, "post", lambda *a, **k: Resp({"error": {"code": "access_token_invalid"}}))
    with pytest.raises(SessionExpired):
        tiktok_api._post("t", "/x", {})


def test_non_json_http_rate_limit_is_reported(monkeypatch):
    monkeypatch.setattr(httpx, "post", lambda *args, **kwargs: httpx.Response(429, text=""))
    with pytest.raises(UploadError, match="rate limit exceeded"):
        tiktok_api._post("t", "/x", {})


class _NoDb:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def get(self, *a):
        return None

    def commit(self):
        pass
