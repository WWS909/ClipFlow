"""Per-video TikTok Direct Post choices, bound to the reviewed account and caption."""

from __future__ import annotations

import hashlib
import hmac
from pathlib import Path

from fastapi import HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from . import safety
from .config import settings as env
from .models import Account, Post, now
from .uploaders import SessionExpired, UploadError, tiktok_api

AUDIENCES = {"SELF_ONLY", "PUBLIC_TO_EVERYONE", "FOLLOWER_OF_CREATOR", "MUTUAL_FOLLOW_FRIENDS"}
CONTROLS = {
    "allow_comments": "comment_disabled",
    "allow_duet": "duet_disabled",
    "allow_stitch": "stitch_disabled",
}


def enabled(account: Account | None) -> bool:
    return bool(
        account
        and account.platform == "tiktok"
        and account.method == "api"
        and (account.api or {}).get("mode") == "direct"
    )


def _stamp(post: Post, caption: str) -> str:
    subject = (post.account.api or {}).get("open_id", "")
    payload = f"direct:{post.id}:{post.clip_id}:{post.account_id}:{subject}:{caption}"
    return hmac.new(env.secret_key.encode(), payload.encode(), hashlib.sha256).hexdigest()


def approved(post: Post) -> bool:
    choices = post.direct_options or {}
    return bool(choices and choices.get("stamp") == _stamp(post, post.caption))


def creator(db: Session, post: Post) -> dict:
    acc = post.account
    if (
        not enabled(acc)
        or post.status not in ("approval", "scheduled", "failed")
        or (post.status == "scheduled" and approved(post))
    ):
        raise HTTPException(409, "Reopen the post")
    if acc.paused or safety.cooling(acc) or acc.status in ("error", "checking", "expired"):
        raise HTTPException(409, "Check the account and its pause before publishing")
    if not (acc.api or {}).get("open_id"):
        raise HTTPException(409, "Reconnect the TikTok account")
    if not post.clip or not Path(post.clip.path).is_file():
        raise HTTPException(409, "Video file unavailable")
    try:
        info = tiktok_api.creator_info(acc)
    except SessionExpired as exc:
        acc.status, acc.status_note = "expired", str(exc)[:300]
        db.commit()
        raise HTTPException(409, "Reconnect the TikTok account") from exc
    except UploadError as exc:
        if safety.hold_kind(str(exc)):
            safety.on_failure(db, acc, str(exc), retry_after=exc.retry_after)
        raise HTTPException(409, str(exc)) from exc
    name = info.get("creator_nickname") or info.get("creator_username")
    audiences = [a for a in info.get("privacy_level_options") or [] if a in AUDIENCES]
    limit = info.get("max_video_post_duration_sec")
    if not name or not audiences or not limit or not 0 < post.clip.duration <= int(limit):
        raise HTTPException(409, "Check creator permissions and video duration in TikTok")
    return {
        "name": name,
        "audiences": audiences,
        "stamp": _stamp(post, post.caption),
        "disabled": [key for key, prop in CONTROLS.items() if info.get(prop)],
    }


class Approval(BaseModel):
    stamp: str = Field(max_length=64)
    privacy: str
    caption: str = Field(max_length=2200)
    allow_comments: bool = False
    allow_stitch: bool = False
    allow_duet: bool = False
    own_brand: bool = False
    branded: bool = False
    disclosure: bool = False
    consent: bool = False
    checked_platform: bool = False
    at_once: bool = False


def choices(db: Session, post: Post, body: Approval, uid: int) -> dict:
    if not body.consent or body.disclosure != (body.own_brand or body.branded):
        raise HTTPException(400, "Confirm the upload and commercial disclosure")
    if body.branded and body.privacy not in ("PUBLIC_TO_EVERYONE", "MUTUAL_FOLLOW_FRIENDS"):
        raise HTTPException(400, "Branded content must be visible to friends or everyone")
    info = creator(db, post)
    if body.stamp != info["stamp"] or body.privacy not in info["audiences"]:
        raise HTTPException(409, "Reopen the video and check the audience")
    if any(getattr(body, field) for field in info["disabled"]):
        raise HTTPException(409, "Interaction settings changed in TikTok")
    return {
        "stamp": _stamp(post, body.caption),
        "approved_at": now(),
        "approved_by": uid,
        "privacy": body.privacy,
        "own_brand": body.own_brand,
        "branded": body.branded,
        **{key: getattr(body, key) for key in CONTROLS},
    }
