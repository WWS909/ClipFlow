"""One idempotent upload in a phone's local file queue."""

from __future__ import annotations

import hashlib
import json
import math
import re
import secrets
from pathlib import Path

from fastapi import HTTPException, UploadFile
from sqlalchemy import select
from sqlalchemy.orm import Session, lazyload
from starlette.concurrency import run_in_threadpool

from . import auth, core, montage, profiles
from .db import lock_schedule
from .models import Account, Channel, ChannelTarget, Event, Item, Member, Setting, now


def _source_id(user: dict, upload_id: str) -> str:
    if not re.fullmatch(r"[0-9a-fA-F]{32}", upload_id):
        raise HTTPException(422, "upload_id")
    # The unique (channel_id, source_vid) pair is the persisted receipt.
    # Preserve the m<digits> manual source convention used by already_on().
    key = hashlib.sha256(f"phone/{user['id']}/{upload_id.lower()}".encode()).digest()[:16]
    return f"m{int.from_bytes(key, 'big'):039d}"


def receipt(db: Session, user: dict, cid: int, upload_id: str) -> Item | None:
    """Resolve a lost HTTP response without transferring the video again."""
    from .api import source_channel, source_route

    vid = _source_id(user, upload_id)
    source_route(db, user, source_channel(db, user, cid))  # Check all destination profiles.
    return db.scalar(select(Item).where(Item.channel_id == cid, Item.source_vid == vid))


def _locked_route(db: Session, user: dict, cid: int) -> dict:
    """Re-read permissions and destinations after potentially long file I/O."""
    from .api import source_channel, source_route

    if db.get_bind().dialect.name == "sqlite":
        lock_schedule(db)  # BEGIN IMMEDIATE, no lock during the copy or FFprobe.
    if user["_role"] != "owner":
        uid = int(user["id"])
        member = db.get(Member, uid, with_for_update={"read": True})
        if not member or not auth.allowed(member.role, "editor"):
            raise HTTPException(403, "not allowed for your role")
        user = {**user, "_allowed": profiles.allowed_ids(db, uid, member.role)}

    # Serialize writers per channel. The channel editor replaces its target
    # rows, so lock those and the corresponding accounts before loading them.
    channel = db.scalar(select(Channel).where(Channel.id == cid).options(
        lazyload(Channel.targets)).with_for_update(key_share=True))
    if channel is None:
        raise HTTPException(404, "not found")
    db.execute(select(Account.id).join(ChannelTarget, ChannelTarget.account_id == Account.id)
               .where(ChannelTarget.channel_id == cid).order_by(Account.id)
               .with_for_update(read=True)).all()
    db.get(Setting, "timezone", with_for_update={"read": True})
    return source_route(db, user, source_channel(db, user, cid))


def _check_route(expected: dict, current: dict) -> None:
    if not current["targets"]:
        raise HTTPException(409, "targets")
    if expected != current:
        raise HTTPException(409, "route")


def _finalize(db: Session, user: dict, cid: int, expected: dict, vid: str, title: str,
              tmp: Path, digest: str, retry: bool) -> tuple[Item, bool]:
    if not retry:
        try:
            media = montage.probe(tmp)
        except montage.MontageError as exc:
            raise HTTPException(400, "invalid_video") from exc
        if not media.width or not media.height or not math.isfinite(media.duration) or media.duration <= 0:
            raise HTTPException(400, "invalid_video")

    dest = core.media_dir("raw", str(cid)) / tmp.name
    try:
        current = _locked_route(db, user, cid)
        previous = db.scalar(select(Item).where(Item.channel_id == cid, Item.source_vid == vid))
        if previous:
            if previous.source_sha256 != digest:
                raise HTTPException(409, "upload_conflict")
            # A reply was lost. A later schedule change must not turn a
            # successful upload into a failure, nor modify the existing item.
            db.commit()
            return previous, False
        if retry:
            raise HTTPException(409, "route")  # The old channel or receipt was deleted.
        _check_route(expected, current)
        if current["max_duration"] and media.duration > current["max_duration"]:
            raise HTTPException(400, "duration")

        item = Item(channel_id=cid, source_vid=vid, title=title, duration=media.duration,
                    source_sha256=digest, raw_path=str(dest), published_at=now())
        db.add(item)
        db.add(Event(channel_id=cid, text=f"«{current['name']}»: video added by hand — {title[:80]}"))
        db.flush()
        tmp.replace(dest)
        db.commit()
        return item, True
    except Exception:
        db.rollback()
        # The connection can fail *after* a successful COMMIT. Never unlink
        # a file still referenced by the queue. Each request has its own path.
        if dest.exists() and db.scalar(select(Item.id).where(Item.raw_path == str(dest))) is None:
            dest.unlink(missing_ok=True)
        raise


async def save(db: Session, user: dict, cid: int, file: UploadFile, title: str,
               upload_id: str, route: str) -> tuple[Item, bool]:
    from .api import MAX_UPLOAD_MB, _save_upload, source_channel, source_route

    vid = _source_id(user, upload_id)
    try:
        expected = json.loads(route)
    except (ValueError, TypeError, RecursionError) as exc:
        raise HTTPException(409, "route") from exc
    if not isinstance(expected, dict) or expected.get("channel") != cid:
        raise HTTPException(409, "route")

    current = source_route(db, user, source_channel(db, user, cid))
    retry = db.scalar(select(Item.id).where(Item.channel_id == cid, Item.source_vid == vid)) is not None
    if not retry:
        _check_route(expected, current)
    db.rollback()  # Release the read transaction before storing or inspecting the video.
    if file.size is not None and file.size > MAX_UPLOAD_MB * 1024 * 1024:
        raise HTTPException(413, "too_large")

    name = Path((file.filename or "video.mp4").replace("\\", "/"))
    title = (title.strip() or name.stem).replace("\0", "")[:500]
    suffix = name.suffix if re.fullmatch(r"\.[A-Za-z0-9]{1,10}", name.suffix) else ".mp4"
    try:
        tmp = core.media_dir("incoming") / f"phone_{secrets.token_hex(16)}{suffix}"
        digest = hashlib.sha256()
        try:
            await _save_upload(file, tmp, MAX_UPLOAD_MB, digest=digest)
            return await run_in_threadpool(_finalize, db, user, cid, expected, vid, title, tmp,
                                           digest.hexdigest(), retry)
        finally:
            tmp.unlink(missing_ok=True)
    except HTTPException as exc:
        if exc.status_code == 413:
            raise HTTPException(413, "too_large") from exc
        raise
    except OSError as exc:
        raise HTTPException(507, "storage") from exc
