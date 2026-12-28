"""Local link checks shared by the Mini App, bot and source polling.

Preview never contacts the platform. Only the processing worker downloads video.
The database arbitrates concurrent imports and polls for the same channel.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import parse_qs, urlsplit

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from .models import Channel, Item, now

LIMIT = 30
YT = {"www.youtube.com", "m.youtube.com", "youtube.com", "music.youtube.com"}
TT = {"www.tiktok.com", "m.tiktok.com", "tiktok.com"}
SHORT = {"vm.tiktok.com", "vt.tiktok.com"}
LINK = re.compile(r'https?://(?:(?![,;](?=https?://))[^\s<>"«»])+', re.I)


@dataclass(frozen=True)
class Link:
    vid: str
    url: str
    platform: str


def parse(value: str) -> Link | None:
    """Map alternate public links to the same ID used by the feed."""
    value = value.strip()
    if len(value) > 2048 or re.search(r"[\s\\\x00-\x1f]", value):
        return None
    try:
        u = urlsplit(value)
    except ValueError:
        return None
    if u.scheme not in ("http", "https"):
        return None
    host, path = u.netloc.lower(), u.path.rstrip("/")
    if host in YT or host in ("youtu.be", "www.youtu.be"):
        if host.endswith("youtu.be"):
            vid = path[1:]
        elif path == "/watch":
            ids = parse_qs(u.query).get("v", [])
            vid = ids[0] if len(ids) == 1 else ""
        elif m := re.fullmatch(r"/(?:shorts|embed|live)/([^/]+)", path):
            vid = m[1]
        else:
            return None
        if re.fullmatch(r"[A-Za-z0-9_-]{11}", vid):
            url = "/shorts/" if path.startswith("/shorts/") else "/watch?v="
            return Link(vid, "https://www.youtube.com" + url + vid, "youtube")
    if host in TT:
        if m := re.fullmatch(r"/@[A-Za-z0-9_.]{1,80}/video/([0-9]{1,20})", path):
            return Link(m[1], "https://www.tiktok.com" + path, "tiktok")
        m = (re.fullmatch(r"/(?:share/video|video|embed)/([0-9]{1,20})", path)
             or re.fullmatch(r"/v/([0-9]{1,20})\.html", path))
        if m:
            return Link(m[1], "https://www.tiktok.com/share/video/" + m[1], "tiktok")
    # Share codes are opaque. Never resolve redirects during preview.
    if host in SHORT or (host in TT and path.startswith("/t/")):
        code = path[1:] if host in SHORT else path[3:]
        if re.fullmatch(r"[A-Za-z0-9_-]{3,80}", code):
            domain = host if host in SHORT else "www.tiktok.com"
            return Link("share_" + code, f"https://{domain}{path}/", "tiktok")
    return None


def from_message(text: str) -> list[str]:
    return [url.rstrip(".,!?;:…)]}'") for url in LINK.findall(text)]


def insert_once(db: Session, channel: int, vid: str, url: str, **values) -> bool:
    """Caller commits the whole batch. Suppress only a duplicate source ID."""
    if db.get_bind().dialect.name == "sqlite":
        stmt = sqlite_insert(Item).values(channel_id=channel)
    else:
        # PostgreSQL: evaluate the channel key before taking any unique item
        # locks. FOR NO KEY UPDATE serializes writers for this channel until
        # commit, so [A, B] and [B, A] cannot each hold the other's next key.
        # Keep feed polls and batches in input order, with no extra round trip.
        key = select(Channel.id).where(Channel.id == channel).with_for_update(key_share=True)
        stmt = pg_insert(Item).values(channel_id=key.scalar_subquery())
    stmt = stmt.values(source_vid=vid, url=url, **values)
    stmt = stmt.on_conflict_do_nothing(index_elements=[Item.channel_id, Item.source_vid])
    return db.execute(stmt.returning(Item.id)).scalar_one_or_none() is not None


def _item_refs(db: Session, channel: int, ids: set[str]) -> dict[str, dict]:
    if not ids:
        return {}
    query = select(Item.source_vid, Item.id, Item.status).where(
        Item.channel_id == channel, Item.source_vid.in_(ids))
    return {vid: {"item_id": item_id, "item_status": status}
            for vid, item_id, status in db.execute(query)}


def batch(db: Session, channel: int, urls: list[str], *, save: bool = False) -> list[dict]:
    if not 1 <= len(urls) <= LIMIT:
        raise ValueError("Link count out of range")
    parsed = [parse(u) for u in urls]
    ids = {link.vid for link in parsed if link}
    existing = _item_refs(db, channel, ids)
    rows = []
    pending = {}
    seen = set()
    for link in parsed:
        if not link:
            rows.append({"status": "invalid"})
            continue
        row = {"url": link.url, "platform": link.platform}
        if link.vid in seen:
            row["status"] = "repeat"
        elif link.vid in existing:
            row.update(status="exists", **existing[link.vid])
        elif save:
            added = insert_once(db, channel, link.vid, link.url, published_at=now())
            row["status"] = "added" if added else "exists"
            pending[link.vid] = row
        else:
            row["status"] = "ready"
        seen.add(link.vid)
        rows.append(row)
    if save:
        # A concurrent insert that won ON CONFLICT may only be visible on
        # the next statement. Resolve all new and conflicting rows together.
        refs = _item_refs(db, channel, set(pending))
        for vid, row in pending.items():
            row.update(refs[vid])
        db.commit()
    return rows
