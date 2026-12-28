"""Download the available parts of one source, with their platform-specific copy."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import stat
from dataclasses import dataclass, field
from pathlib import Path

from fastapi import HTTPException, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import auth, pipeline
from .config import settings as env
from .models import Account, Channel, Clip, Item, Member, Post

# The media itself is streamed. Bound the metadata we hold during a download.
MAX_PARTS = 2048
MAX_POSTS = 8192
MAX_TEXT = 16 * 1024 * 1024


def _actor(iid: int, uid: int) -> str:
    # The download URL can appear in a browser's history. Keep Telegram IDs out.
    return hmac.new(env.secret_key.encode(), f"archive:{iid}:{uid}".encode(), hashlib.sha256).hexdigest()[:32]


def _current_access(db: Session, iid: int, actor: str) -> list[int] | None:
    for uid in env.owner_ids:
        if hmac.compare_digest(_actor(iid, uid), actor):
            return None
    for uid, role, profiles in db.execute(select(Member.tg_id, Member.role, Member.profiles)):
        if hmac.compare_digest(_actor(iid, uid), actor) and auth.allowed(role, "viewer"):
            return [int(x) for x in profiles] if profiles else None
    raise HTTPException(403, "access changed")


@dataclass
class Archive:
    item_id: int
    entries: list[tuple[str, Path | bytes]] = field(default_factory=list)
    revisions: list[tuple] = field(default_factory=list)
    snapshots: dict[str, os.stat_result] = field(default_factory=dict)
    videos: int = 0
    covers: int = 0
    captions: int = 0
    parts: int = 0
    text_size: int = 0

    @property
    def name(self) -> str:
        return f"ClipFlow-{self.item_id}.zip"

    def media(self, name: str, path: str) -> bool:
        if not path:
            return False
        file = Path(path)
        try:
            info = file.stat()
        except OSError:
            return False
        if not stat.S_ISREG(info.st_mode) or not info.st_size:
            return False
        self.revisions.append((name, path, info.st_size, info.st_mtime_ns, info.st_dev, info.st_ino))
        self.snapshots[name] = info
        self.entries.append((name, file))
        return True

    def text(self, name: str, value: str) -> None:
        data = value.encode("utf-8")
        self.text_size += len(data)
        if self.text_size > MAX_TEXT:
            raise HTTPException(413, "archive_limit")
        self.revisions.append((name, hashlib.sha256(data).hexdigest()))
        self.entries.append((name, data))

    def revision(self) -> str:
        return hashlib.sha256(json.dumps(self.revisions).encode()).hexdigest()[:32]


def collect(db: Session, item: Item, allowed: list[int] | None) -> Archive:
    result = Archive(item.id)
    clips = db.scalars(select(Clip).where(Clip.item_id == item.id).order_by(
        Clip.part, Clip.id).limit(MAX_PARTS + 1)).all()
    if len(clips) > MAX_PARTS:
        raise HTTPException(413, "archive_limit")
    available = {}
    records = []
    for clip in clips:
        result.parts = max(result.parts, clip.parts, clip.part, len(clips))
        folder = f"part-{clip.part:03d}-{clip.id}"
        record = {"part": clip.part, "duration": clip.duration, "video": None, "cover": None, "posts": []}
        records.append(record)
        video = folder + "/video.mp4"
        if not result.media(video, clip.path):
            continue
        result.videos += 1
        record["video"] = video
        available[clip.id] = folder, record
        cover = folder + "/cover.jpg"
        if result.media(cover, clip.thumb):
            result.covers += 1
            record["cover"] = cover
    if not available:
        return result
    # Do not load account credentials, raw source URLs, error logs or submission IDs.
    query = (select(Post.clip_id, Post.id, Post.caption, Post.youtube_heading, Account.id,
                    Account.platform, Account.name, Account.handle)
             .join(Account, Account.id == Post.account_id)
             .where(Post.channel_id == item.channel_id, Post.clip_id.in_(available))
             .order_by(Post.id).limit(MAX_POSTS + 1))
    if allowed is not None:
        query = query.where(Account.profile_id.in_(allowed))
    for cid, pid, caption, heading, aid, platform, name, handle in db.execute(query.execution_options(yield_per=100)):
        if result.captions >= MAX_POSTS:
            raise HTTPException(413, "archive_limit")
        folder, record = available[cid]
        platform = "youtube" if platform == "youtube" else "tiktok"
        base = f"{folder}/{platform}-{pid}"
        post = {"platform": platform, "account": handle or name or f"#{aid}", "caption": base + "/caption.txt"}
        if platform == "youtube":
            derived, caption = pipeline.youtube_title(caption)
            post["title"] = base + "/title.txt"
            result.text(post["title"], heading or derived)
        result.text(post["caption"], caption)
        result.captions += 1
        record["posts"].append(post)
    result.text("manifest.json", json.dumps({"version": 1, "title": item.title, "parts": result.parts,
                "clips": records}, ensure_ascii=False, indent=2))
    return result


def preview(db: Session, item: Item, user: dict) -> dict:
    from . import api, bundle
    archive = collect(db, item, user.get("_allowed"))
    result = {"parts": archive.parts, "videos": archive.videos, "covers": archive.covers,
              "captions": archive.captions, "file": None}
    if archive.videos:
        ident = f"{item.id}.{_actor(item.id, int(user['id']))}.{archive.revision()}"
        result["file"] = {"name": archive.name, "size": bundle.length(archive.entries, snapshots=archive.snapshots),
                          "url": api.sign("archive", ident, hours=1), "kind": "archive"}
    return result


def download(request: Request, db: Session, ident: str):
    """The media signature was verified by api.media. Re-check scope and contents."""
    from . import bundle
    try:
        item_id, actor, expected = ident.split(".")
        iid = int(item_id)
    except ValueError:
        raise HTTPException(404, "no archive") from None
    allowed = _current_access(db, iid, actor)
    item = db.get(Item, iid)
    channel = db.get(Channel, item.channel_id) if item else None
    if not channel or (allowed is not None and channel.profile_id not in allowed):
        raise HTTPException(404, "no archive")
    archive = collect(db, item, allowed)
    if not archive.videos or not hmac.compare_digest(archive.revision(), expected):
        raise HTTPException(409, "files or captions changed, reopen the source")
    # Avoid holding a connection during a slow transfer to a phone.
    db.rollback()
    return bundle.response(request, archive.name, archive.entries, snapshots=archive.snapshots)
