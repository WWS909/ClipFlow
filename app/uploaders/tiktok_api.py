"""
TikTok's official Content Posting API.

Needs an app at developers.tiktok.com with the Content Posting API and Login
Kit, its client key and secret in the mini app (Settings -> TikTok API), and
the redirect URI https://<your domain>/api/tiktok/callback registered there.
A temporary Cloudflare address changes on restart, so use a domain for this.

  mode "direct"  posts at once; until TikTok audits the app every post is
                 private ("SELF_ONLY") whatever privacy is asked for
  mode "inbox"   the video lands in the TikTok app's inbox as a draft and the
                 person publishes it with one tap — works without an audit
"""

from __future__ import annotations

from email.utils import parsedate_to_datetime
import math
import secrets
import time
from urllib.parse import urlencode

import httpx

from . import Job, Result, SessionExpired, UploadError

API = "https://open.tiktokapis.com"
AUTH_URL = "https://www.tiktok.com/v2/auth/authorize/"
SCOPES = "user.info.basic,video.publish,video.upload"
MIN_CHUNK = 5 * 1024 * 1024
MAX_CHUNK = 64 * 1024 * 1024


def _app():
    from .. import core
    from ..db import SessionLocal
    with SessionLocal() as db:
        return core.get(db, "tiktok_client_key"), core.get(db, "tiktok_client_secret")


def redirect_uri() -> str:
    from ..config import settings as env
    return f"{env.public_url}/api/tiktok/callback"


def authorize_url(state: str) -> str:
    key, _secret = _app()
    if not key:
        raise UploadError("TikTok client key is not set (Settings → TikTok API)", retry=False)
    return AUTH_URL + "?" + urlencode({"client_key": key, "scope": SCOPES, "response_type": "code",
                                       "redirect_uri": redirect_uri(), "state": state})


def new_state() -> str:
    return secrets.token_urlsafe(18)


def _token_request(data: dict) -> dict:
    key, secret = _app()
    try:
        r = httpx.post(f"{API}/v2/oauth/token/", timeout=30,
                       data={"client_key": key, "client_secret": secret, **data},
                       headers={"Content-Type": "application/x-www-form-urlencoded"})
        body = r.json()
    except (httpx.HTTPError, ValueError) as e:
        raise UploadError(f"TikTok token: {e.__class__.__name__}") from e
    if not body.get("access_token"):
        raise UploadError("TikTok token: " + str(body.get("error_description") or body.get("error")
                                                 or body)[:200], retry=False)
    t = int(time.time())
    return {"access_token": body["access_token"], "refresh_token": body.get("refresh_token", ""),
            "open_id": body.get("open_id", ""), "scope": body.get("scope", ""),
            "expires_at": t + int(body.get("expires_in") or 86400) - 120,
            "refresh_expires_at": t + int(body.get("refresh_expires_in") or 31536000)}


def exchange_code(code: str) -> dict:
    return _token_request({"code": code, "grant_type": "authorization_code",
                           "redirect_uri": redirect_uri()})


def _access_token(account) -> str:
    api = dict(account.api or {})
    if not api.get("access_token"):
        raise SessionExpired("not connected to the TikTok API")
    if api.get("expires_at", 0) > time.time():
        return api["access_token"]
    if not api.get("refresh_token") or api.get("refresh_expires_at", 0) < time.time():
        raise SessionExpired("TikTok API access expired — connect again")
    fresh = _token_request({"grant_type": "refresh_token", "refresh_token": api["refresh_token"]})
    api.update(fresh)
    from ..db import SessionLocal
    from ..models import Account
    with SessionLocal() as db:
        row = db.get(Account, account.id)
        if row is not None:
            row.api = api
            db.commit()
    account.api = api
    return api["access_token"]


def _rate_limit(response) -> UploadError:
    value = getattr(response, "headers", {}).get("Retry-After", "")
    try:
        delay = int(value) if value.isdigit() else int(parsedate_to_datetime(value).timestamp() - time.time()) + 1
    except (ValueError, TypeError, OverflowError, OSError):
        delay = 0
    return UploadError("TikTok API: rate limit exceeded", retry_after=max(0, min(delay, 30 * 86400)))


def _post(token: str, path: str, payload: dict) -> dict:
    try:
        r = httpx.post(f"{API}{path}", json=payload, timeout=60,
                       headers={"Authorization": f"Bearer {token}",
                                "Content-Type": "application/json; charset=UTF-8"})
    except httpx.HTTPError as e:
        raise UploadError(f"TikTok API: {e.__class__.__name__}") from e
    if r.status_code == 429:
        raise _rate_limit(r)
    try:
        body = r.json()
    except ValueError as e:
        raise UploadError(f"TikTok API: HTTP {r.status_code}") from e
    err = body.get("error") or {}
    code = err.get("code", "ok")
    if code not in ("ok", ""):
        if code in ("access_token_invalid", "scope_not_authorized"):
            raise SessionExpired(f"TikTok API: {code}")
        retry = code in ("rate_limit_exceeded", "internal_error", "spam_risk_too_many_posts",
                         "spam_risk_too_many_pending_share", "reached_active_user_cap")
        raise UploadError(f"TikTok API: {code} {err.get('message', '')}".strip()[:300], retry=retry)
    if not 200 <= r.status_code < 300:
        raise UploadError(f"TikTok API: HTTP {r.status_code}", retry=r.status_code >= 500)
    return body.get("data") or {}


def chunk_plan(size: int) -> tuple[int, int]:
    """(chunk_size, total_chunk_count) by TikTok's media transfer rules."""
    if size <= 0:
        raise UploadError("Empty video file", retry=False)
    if size <= 10 * 1024 * 1024:
        return size, 1
    chunk = min(MAX_CHUNK, max(MIN_CHUNK, 10 * 1024 * 1024))
    return chunk, max(1, math.floor(size / chunk))


def _upload_file(url: str, path, size: int, chunk: int, count: int) -> None:
    with open(path, "rb") as f:
        for i in range(count):
            start = i * chunk
            end = size - 1 if i == count - 1 else start + chunk - 1
            f.seek(start)
            data = f.read(end - start + 1)
            try:
                r = httpx.put(url, content=data, timeout=300, headers={
                    "Content-Type": "video/mp4", "Content-Length": str(len(data)),
                    "Content-Range": f"bytes {start}-{end}/{size}"})
            except httpx.HTTPError as e:
                raise UploadError(f"TikTok upload: {e.__class__.__name__}") from e
            if r.status_code == 429:
                raise _rate_limit(r)
            if r.status_code not in (200, 201, 206):
                raise UploadError(f"TikTok upload: HTTP {r.status_code}")


def creator_info(account) -> dict:
    return _post(_access_token(account), "/v2/post/publish/creator_info/query/", {})


def publish_status(account, publish_id: str) -> dict:
    return _post(_access_token(account), "/v2/post/publish/status/fetch/", {"publish_id": publish_id})


def status_result(status: dict, publish_id: str) -> Result | None:
    state = status.get("status")
    if state not in ("PUBLISH_COMPLETE", "SEND_TO_USER_INBOX"):
        return None
    ids = status.get("publicaly_available_post_id") or status.get("publicly_available_post_id") or []
    draft = state == "SEND_TO_USER_INBOX"
    return Result(url=f"https://www.tiktok.com/video/{ids[0]}" if ids else "",
                  remote_id=str(ids[0]) if ids else publish_id,
                  note="in the TikTok inbox: publish it from the app" if draft else "",
                  draft=draft)


def publish(account, job: Job, *, inbox_only: bool = False) -> Result:
    token = _access_token(account)
    size = job.path.stat().st_size
    chunk, count = chunk_plan(size)
    source = {"source": "FILE_UPLOAD", "video_size": size, "chunk_size": chunk,
              "total_chunk_count": count}
    if job.pull_url:
        source = {"source": "PULL_FROM_URL", "video_url": job.pull_url}
    mode = (account.api or {}).get("mode", "inbox")
    if mode == "direct" and not inbox_only:
        info = _post(token, "/v2/post/publish/creator_info/query/", {})
        limit = info.get("max_video_post_duration_sec")
        if limit and job.duration and job.duration > int(limit):
            raise UploadError(f"TikTok allows up to {limit} seconds on this account", retry=False)
        options = info.get("privacy_level_options") or []
        wanted = job.options.get("privacy") or (account.api or {}).get("privacy") or "SELF_ONLY"
        if job.options.get("stamp") and (wanted not in options or not limit or not job.duration):
            raise UploadError("TikTok creator settings changed. Review the video.", retry=False)
        privacy = wanted if wanted in options else "SELF_ONLY"
        if privacy not in options:
            raise UploadError("TikTok: selected privacy level is unavailable", retry=False)
        path = "/v2/post/publish/video/init/"
        payload = {
            "post_info": {"title": job.caption[:2200], "privacy_level": privacy,
                          "disable_duet": info.get("duet_disabled", False) or not job.options.get("allow_duet"),
                          "disable_stitch": info.get("stitch_disabled", False) or not job.options.get("allow_stitch"),
                          "disable_comment": info.get("comment_disabled", False) or not job.options.get("allow_comments"),
                          "brand_content_toggle": bool(job.options.get("branded")),
                          "brand_organic_toggle": bool(job.options.get("own_brand"))},
            "source_info": source}
    else:
        path = "/v2/post/publish/inbox/video/init/"
        payload = {"source_info": source}
    try:
        data = _post(token, path, payload)
    except UploadError as exc:
        # A pull may already be running even when we never received its ID.
        from ..safety import hold_kind
        if job.pull_url and exc.retry and not hold_kind(str(exc)):
            raise UploadError("TikTok pull not confirmed. Check TikTok before retrying.",
                              uncertain=True) from exc
        raise
    publish_id, upload_url = data.get("publish_id"), data.get("upload_url")
    if publish_id and job.on_tiktok_submit:
        job.on_tiktok_submit(publish_id)
    if not publish_id or (not job.pull_url and not upload_url):
        raise UploadError("TikTok API gave no upload address", uncertain=bool(publish_id or job.pull_url))
    if not job.pull_url:
        try:
            _upload_file(upload_url, job.path, size, chunk, count)
        except UploadError as e:
            raise UploadError(f"{e}. Check TikTok before retrying.", uncertain=True,
                              retry_after=e.retry_after) from e
    end = time.time() + 15 * 60
    status = ""
    while time.time() < end:
        time.sleep(6)
        try:
            st = _post(token, "/v2/post/publish/status/fetch/", {"publish_id": publish_id})
        except UploadError as e:
            raise UploadError(f"{e}. Check TikTok before retrying.", uncertain=True,
                              retry_after=e.retry_after) from e
        status = st.get("status", "")
        if status == "FAILED":
            reason = str(st.get("fail_reason") or "failed")
            # File, moderation and revoked-access failures must not be replayed.
            raise UploadError("TikTok: " + reason, retry=reason == "internal")
        if inbox_only and status == "PUBLISH_COMPLETE":
            raise UploadError("TikTok did not confirm an inbox draft. Check TikTok before retrying.",
                              uncertain=True)
        result = status_result(st, publish_id)
        if result:
            return result
    raise UploadError(f"TikTok did not confirm the upload ({status or 'no status'}). "
                      "Check TikTok before retrying.", uncertain=True)


def check(account) -> tuple[bool, str]:
    try:
        info = creator_info(account)
        return True, "@" + info["creator_username"] if info.get("creator_username") else ""
    except SessionExpired as e:
        return False, str(e)
    except UploadError as e:
        return False, str(e)
