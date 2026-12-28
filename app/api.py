"""
The mini app's API (/api/app/*) and signed media links (/media/*).

Every /api/app request carries Telegram's signed initData; roles decide what
each person may do (app/auth.py). Videos and pictures are opened by <video>
and <img>, which cannot send headers, so their links carry a short-lived
signature instead.
"""

from __future__ import annotations

import asyncio
import hashlib
import html
import hmac
import mimetypes
import re
import secrets
import shutil
import threading
import time
from datetime import date
from pathlib import Path
from typing import Annotated
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, contains_eager

from . import (auth, browser, channel_checks, core, direct, edits, farm, jobs, montage, pipeline, planner,
               profiles, safety, scheduler, series, source_archive, sources, stats, tg, updates, video_links)
from .config import settings as env
from .db import get_db, lock_schedule
from .models import (Account, Asset, Channel, ChannelCheck, ChannelTarget, Clip, Event, Item, Member, Post, Preset,
                     Profile, now)

router = APIRouter()
viewer, editor, admin, owner = (auth.need(r) for r in ("viewer", "editor", "admin", "owner"))
MAX_UPLOAD_MB = 1024
_preview_lock = threading.Lock()
_oauth_states: dict[str, tuple[int, float]] = {}


# ------------------------------------------------------------------ signed media links
def sign(kind: str, ident: str, hours: int = 12) -> str:
    exp = int(time.time()) + hours * 3600
    mac = hmac.new(env.secret_key.encode(), f"{kind}:{ident}:{exp}".encode(), hashlib.sha256)
    return f"/media/{kind}/{ident}?e={exp}&s={mac.hexdigest()[:32]}"


def _check(kind: str, ident: str, e: int, s: str) -> None:
    if e < time.time():
        raise HTTPException(403, "link expired")
    mac = hmac.new(env.secret_key.encode(), f"{kind}:{ident}:{e}".encode(), hashlib.sha256)
    if not hmac.compare_digest(mac.hexdigest()[:32], s or ""):
        raise HTTPException(403, "bad link")


def export_name(clip: Clip, kind: str) -> str:
    part = f"-part-{clip.part}-of-{clip.parts}" if clip.parts > 1 else ""
    suffix = "-cover.jpg" if kind == "cover" else ".mp4"
    return f"ClipFlow-{clip.id}{part}{suffix}"


def export_files(clip: Clip | None) -> list[dict]:
    if not clip:
        return []
    files = []
    for kind, path in (("export", clip.path), ("cover", clip.thumb)):
        if not path or not Path(path).is_file():
            continue
        try:
            size = Path(path).stat().st_size
        except OSError:
            continue
        if size:
            files.append({"kind": kind, "size": size, "name": export_name(clip, kind),
                          "url": sign(kind, str(clip.id), hours=1)})
    return files


@router.api_route("/media/{kind}/{ident}", methods=["GET", "HEAD"])
def media(request: Request, kind: str, ident: str, e: int = 0, s: str = "", db: Session = Depends(get_db)):
    _check(kind, ident, e, s)
    if kind in edits.KINDS:
        return edits.download(db, kind, ident)
    if kind == "stats":
        return _csv_download(db, ident)
    if kind == "archive":
        return source_archive.download(request, db, ident)
    path: str = ""
    if kind in ("clip", "thumb", "export", "cover"):
        clip = db.get(Clip, int(ident)) if ident.isdigit() else None
        path = (clip.path if kind in ("clip", "export") else clip.thumb) if clip else ""
    elif kind == "asset":
        a = db.get(Asset, int(ident)) if ident.isdigit() else None
        path = a.path if a else ""
    elif kind == "shot":
        p = db.get(Post, int(ident)) if ident.isdigit() else None
        path = p.debug_shot if p else ""
    elif kind == "preview":
        cand = core.media_dir("previews") / f"{ident}.mp4"
        path = str(cand) if re.fullmatch(r"[\w-]{6,40}", ident) else ""
    if not path or not Path(path).is_file():
        raise HTTPException(404, "file is gone")
    if kind in ("export", "cover"):
        # Keep attachment headers off the player and the TikTok transfer URL.
        return FileResponse(path, filename=export_name(clip, kind),
                            media_type="video/mp4" if kind == "export" else "image/jpeg",
                            headers={"Cache-Control": "private, no-store",
                                     "Access-Control-Allow-Origin": "https://web.telegram.org"})
    return FileResponse(path, media_type=mimetypes.guess_type(path)[0] or "application/octet-stream",
                        headers={"Cache-Control": "private, max-age=3600"})


# ------------------------------------------------------------------ profile scope
def scoped(q, column, user: dict):
    ids = auth.profile_filter(user)
    return q if ids is None else q.where(column.in_(ids))


def own(user: dict, obj):
    """404 for things of a profile this person may not see."""
    if obj is None:
        _404()
    allowed = user.get("_allowed")
    if allowed is not None and getattr(obj, "profile_id", None) not in allowed:
        _404()
    return obj


def own_ch(user: dict, db: Session, obj):
    if obj is None:
        _404()
    own(user, db.get(Channel, obj.channel_id))
    return obj


def new_profile_id(user: dict, db: Session) -> int:
    if user.get("_profile"):
        return user["_profile"]
    allowed = user.get("_allowed")
    return allowed[0] if allowed else profiles.default_id(db)


# ------------------------------------------------------------------ views
def account_view(a: Account, *, include_proxy: bool = True) -> dict:
    public = ("per_day", "own_brand", "warmup", "warmup_start", "pause_on_low_reach", "reach_min",
              "low_reach", "reach_decline")
    opts = {k: v for k, v in (a.options or {}).items() if k in public}
    proxy = safety.active_proxy(a) if include_proxy else ""
    address = (browser.parse_proxy(proxy) or {}).get("server", "")
    return {"id": a.id, "profile_id": a.profile_id, "platform": a.platform, "method": a.method, "name": a.name, "handle": a.handle,
            "proxy": address, "has_proxy": bool(proxy),
            "hold_reason": a.hold_reason if a.paused or safety.cooling(a) else "",
            "hold_locked": safety.locked(a), "status": a.status, "status_note": a.status_note, "checked_at": a.checked_at,
            "paused": a.paused, "options": opts, "signed": browser.has_session(a.id)
            if a.method == "web" else bool((a.api or {}).get("access_token")),
            "api_mode": (a.api or {}).get("mode", "inbox"), "api_privacy": (a.api or {}).get("privacy", ""),
            "cooldown_until": a.cooldown_until if safety.cooling(a) else 0, "fails": a.fails,
            "warmup": safety.warmup_day(a), "low_reach": bool((a.options or {}).get("low_reach"))}


def channel_view(db: Session, c: Channel, *, counts=None, group: int | None = None) -> dict:
    if counts is None:
        counts = dict(db.execute(select(Post.status, func.count()).where(
            Post.channel_id == c.id).group_by(Post.status)).all())
    if group is None:
        group = tg.group_id(db, c.profile_id)
    queued = counts.get("scheduled", 0) + counts.get("approval", 0)
    published = counts.get("published", 0)
    return {"id": c.id, "profile_id": c.profile_id, "name": c.name, "source_kind": c.source_kind, "source_ref": c.source_ref,
            "source_title": c.source_title, "enabled": c.enabled, "approval": c.approval,
            "since": c.since, "only_shorts": c.only_shorts, "max_duration": c.max_duration,
            "poll_minutes": c.poll_minutes, "polled_at": c.polled_at, "poll_error": c.poll_error,
            "caption_template": c.caption_template, "hashtags": c.hashtags, "strip_tags": c.strip_tags,
            "platform_captions": (c.options or {}).get("platform_captions") or {},
            "preset_id": c.preset_id, "schedule": scheduler_view(c.schedule), "options": c.options or {},
            "targets": [a.id for a in c.targets], "topic": bool(c.topic_id),
            "topic_url": tg.topic_link(group, c.topic_id),
            "group_connected": bool(group),
            "queued": queued, "published": published}


def scheduler_view(s: dict | None) -> dict:
    n = scheduler.normalized(s)
    return {"windows": [f"{a // 60:02d}:{a % 60:02d}-{b // 60:02d}:{b % 60:02d}" for a, b in n["windows"]],
            "per_day": n["per_day"], "gap": n["gap"], "jitter": n["jitter"], "delay": n["delay"]}


def post_view(db: Session, p: Post, *, metadata: tuple[str, bool, bool] | None = None) -> dict:
    clip = p.clip
    if metadata is None:
        item = clip.item if clip else None
        title = item.title if item else ""
    else:
        title, enabled, earlier = metadata
    views, likes, comments = stats.metrics(p)
    acc = p.account
    alive = bool(clip and Path(clip.path).exists())
    wait = ""
    if p.status == "scheduled":
        if metadata is None:
            ch = db.get(Channel, p.channel_id)
            enabled = ch is None or ch.enabled
            earlier = bool(clip and clip.part > 1 and db.scalar(
                select(Post.id).where(Post.id == p.id, pipeline.waiting_for_part())))
        wait = planner.wait_reason(enabled, acc, earlier)
    return {"id": p.id, "clip_id": p.clip_id, "channel_id": p.channel_id, "account_id": p.account_id,
            "account": pipeline._account_label(acc), "platform": acc.platform if acc else "",
            "series_eligible": bool(alive and p.status in ("scheduled", "approval") and acc
                                    and not direct.enabled(acc) and not pipeline.post_needs_review(p)
                                    and not p.tiktok_publish_id),
            "direct_review": direct.enabled(acc) and (p.status != "scheduled" or not direct.approved(p)),
            "tiktok_inbox": bool(acc and acc.platform == "tiktok" and acc.method == "api"
                                 and (p.status == "draft" or (acc.api or {}).get("mode", "inbox") == "inbox")),
            "caption": p.caption, "status": p.status, "scheduled_at": p.scheduled_at, "wait": wait,
            "youtube_heading": p.youtube_heading,
            "published_at": p.published_at, "attempts": p.attempts, "error": p.error,
            "needs_review": p.status == "failed" and pipeline.post_needs_review(p),
            "checking_tiktok": pipeline.checking_tiktok(p),
            "tracking_tiktok_draft": p.status == "draft" and p.tiktok_check_until > now(),
            "url": p.remote_url, "title": title,
            "has_metrics": views is not None, "likes_known": likes is not None, "comments_known": comments is not None,
            "views": p.views, "likes": p.likes, "comments": p.comments,
            "part": clip.part if clip else 1, "parts": clip.parts if clip else 1,
            "duration": clip.duration if clip else 0,
            "thumb": sign("thumb", str(clip.id)) if clip and clip.thumb and Path(clip.thumb).exists() else "",
            "video": sign("clip", str(clip.id)) if alive else "",
            "shot": sign("shot", str(p.id)) if p.debug_shot and Path(p.debug_shot).exists() else ""}


def item_view(i: Item, channel: str = "", enabled: bool = True) -> dict:
    return {"channel": channel, "enabled": enabled, "retry_at": i.retry_at,
            "id": i.id, "channel_id": i.channel_id, "title": i.title, "url": i.url, "status": i.status,
            "error": i.error, "published_at": i.published_at, "created_at": i.created_at,
            "duration": i.duration, "attempts": i.attempts}


def asset_view(a: Asset) -> dict:
    return {"id": a.id, "name": a.name, "kind": a.kind, "width": a.width, "height": a.height,
            "duration": a.duration, "size": a.size, "url": sign("asset", str(a.id))}


# ------------------------------------------------------------------ me & home
@router.get("/api/app/me")
def me(user: dict = Depends(viewer), db: Session = Depends(get_db)):
    return {"id": user["id"], "name": user.get("first_name", ""), "role": user["_role"],
            # only a language chosen in Settings overrides the one of the person's Telegram
            "lang": core.get(db, "lang") or "", "version": updates.version()}


@router.get("/api/app/home")
def home(user: dict = Depends(viewer), db: Session = Depends(get_db)):
    ids = auth.profile_filter(user)
    tz = core.tz(db)
    filters = []
    if ids is not None:
        filters.append(Channel.profile_id.in_(ids))
    if user.get("_allowed") is not None:
        filters.append(Post.account_id.in_(select(Account.id).where(Account.profile_id.in_(user["_allowed"]))))

    def posts_q(*where):
        return select(Post).join(Channel, Post.channel_id == Channel.id).where(*filters, *where)

    counts = dict(db.execute(select(Post.status, func.count(Post.id)).join(
        Channel, Post.channel_id == Channel.id).where(*filters).group_by(Post.status)).all())
    upcoming = db.scalars(posts_q(Post.status == "scheduled", Channel.enabled.is_(True), ~pipeline.waiting_for_part(),
                                  Account.paused.is_(False), Account.cooldown_until <= now(),
                                  Account.status.not_in(pipeline.UNAVAILABLE_ACCOUNTS))
                          .join(Account, Post.account_id == Account.id)
                          .order_by(Post.scheduled_at).limit(5)).all()
    recent = db.scalars(posts_q(Post.status == "published").order_by(Post.published_at.desc()).limit(5)).all()
    today = int(time.time()) - 86400
    working = None
    if jobs.CURRENT.get("work"):
        it = db.get(Item, int(jobs.CURRENT["work"]))
        ch = db.get(Channel, it.channel_id) if it else None
        if it and ch and (ids is None or ch.profile_id in ids):
            working = {"title": it.title, "status": it.status}
    warnings = []
    if not env.bot_token:
        warnings.append({"code": "no_token"})
    if not env.https:
        warnings.append({"code": "not_https"})
    accounts = db.scalars(scoped(select(Account), Account.profile_id, user)).all()
    for a in accounts:
        if a.status == "expired" and not a.paused:
            warnings.append({"code": "expired", "arg": pipeline._account_label(a)})
    for a in accounts:
        if a.hold_reason == "review":
            warnings.append({"code": "review", "arg": pipeline._account_label(a)})
        elif safety.cooling(a):
            warnings.append({"code": "cooldown", "arg": pipeline._account_label(a)
                             + " · " + core.fmt_time(a.cooldown_until, db)})
        elif (a.options or {}).get("low_reach"):
            warnings.append({"code": "low_reach", "arg": pipeline._account_label(a)})
        elif (a.options or {}).get("reach_decline"):
            warnings.append({"code": "decline", "arg": pipeline._account_label(a)})
    for label in safety.shared_addresses(list(accounts)):
        warnings.append({"code": "shared_ip", "arg": label})
    forum_profiles = db.scalars(scoped(select(Profile), Profile.id, user)).all()
    connected = any(tg.group_id(db, p.id) for p in forum_profiles)
    if not connected:
        warnings.append({"code": "no_group"})
    free = pipeline.free_space_mb()
    if free and free < 2048:
        warnings.append({"code": "disk", "arg": f"{free} MB"})
    views, measured = stats.week_views(db, ids, allowed_profiles=user.get("_allowed"), tz=tz)
    # Account health breakdown for the farm dashboard: one bucket each so
    # the app can show a colour-coded row at a glance.
    health = {"ok": 0, "expired": 0, "cooldown": 0, "paused": 0, "low_reach": 0, "new": 0}
    for a in accounts:
        if a.paused:
            health["paused"] += 1
        elif safety.cooling(a):
            health["cooldown"] += 1
        elif a.status == "expired" or a.status == "error":
            health["expired"] += 1
        elif (a.options or {}).get("low_reach"):
            health["low_reach"] += 1
        elif a.status == "ok":
            health["ok"] += 1
        else:
            health["new"] += 1
    return {
        "paused": core.get(db, "paused") == "1",
        "counts": {"approval": counts.get("approval", 0), "scheduled": counts.get("scheduled", 0),
                   "published": counts.get("published", 0), "failed": counts.get("failed", 0)},
        "published_today": db.scalar(select(func.count()).select_from(
            posts_q(Post.status == "published", Post.published_at >= today).subquery())) or 0,
        "channels": db.scalar(select(func.count()).select_from(
            scoped(select(Channel.id), Channel.profile_id, user).subquery())) or 0,
        "accounts": len(accounts),
        "health": health,
        "views_week": int(views), "measured_week": measured,
        "upcoming": [post_view(db, p) for p in upcoming],
        "recent": [post_view(db, p) for p in recent],
        "working": working, "publishing": bool(jobs.CURRENT.get("publish")),
        "warnings": warnings, "tz": tz.key, "now": now(),
        "group_connected": connected,
    }


class PauseIn(BaseModel):
    paused: bool


@router.post("/api/app/pause")
def pause(body: PauseIn, user: dict = Depends(editor), db: Session = Depends(get_db)):
    core.put(db, "paused", "1" if body.paused else "0")
    core.event(db, ("Paused" if body.paused else "Resumed") + f" by {user.get('first_name', user['id'])}", "warn")
    return {"paused": body.paused}


# ------------------------------------------------------------------ channels
class PlatformCaptions(BaseModel):
    tiktok: str = Field(default="", max_length=3000)
    youtube_title: str = Field(default="", max_length=3000)
    youtube_description: str = Field(default="", max_length=3000)


class ChannelIn(BaseModel):
    name: str = Field(default="", max_length=120)
    source_kind: str = "youtube"
    source_ref: str = Field(default="", max_length=300)
    enabled: bool = True
    approval: bool = True
    since: int = 0
    only_shorts: bool = True
    max_duration: int = 0
    poll_minutes: int = 10
    caption_template: str = Field(default="{title}\n\n{hashtags}", max_length=3000)
    hashtags: str = Field(default="", max_length=500)
    strip_tags: str = Field(default="#shorts #short", max_length=200)
    preset_id: int | None = None
    schedule: dict = Field(default_factory=dict)
    options: dict = Field(default_factory=dict)
    platform_captions: PlatformCaptions | None = None
    targets: list[int] = Field(default_factory=list)
    previous_targets: list[int] | None = None
    backfill: bool = True  # Versions before 0.5 always included three recent days.
    since_now: bool = False


def _apply_channel(db: Session, c: Channel, body: ChannelIn, allowed: list[int] | None = None) -> None:
    if body.source_kind not in ("youtube", "tiktok", "manual"):
        raise HTTPException(400, "unknown source")
    if body.source_kind != "manual" and not body.source_ref.strip():
        raise HTTPException(400, "give the channel link or @name")
    if c.source_ref != body.source_ref.strip() or c.source_kind != body.source_kind:
        c.source_id = ""
        c.source_title = ""
    for key in ("name", "source_kind", "enabled", "approval", "only_shorts", "caption_template",
                "hashtags", "strip_tags"):
        setattr(c, key, getattr(body, key))
    captions = (c.options or {}).get("platform_captions") if body.platform_captions is None else {
        key: value.strip() for key, value in body.platform_captions.model_dump().items() if value.strip()}
    c.options = {**body.options, "platform_captions": captions or {}}
    c.source_ref = body.source_ref.strip()
    c.max_duration = max(0, body.max_duration)
    c.poll_minutes = min(1440, max(2, body.poll_minutes))
    c.since = now() if body.since_now else (body.since or c.since or now())
    preset = db.get(Preset, body.preset_id) if body.preset_id else None
    if preset and allowed is not None and preset.profile_id not in allowed:
        _404()
    c.preset_id = preset.id if preset else None
    try:
        scheduler.normalized(body.schedule, validate=True)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    c.schedule = scheduler_view(body.schedule)
    if not c.name.strip():
        c.name = c.source_ref.rstrip("/").split("/")[-1] or "Manual"
    db.flush()
    db.query(ChannelTarget).filter(ChannelTarget.channel_id == c.id).delete()
    for aid in dict.fromkeys(body.targets):
        acc = db.get(Account, aid)
        if acc is not None and (allowed is None or acc.profile_id in allowed):
            db.add(ChannelTarget(channel_id=c.id, account_id=aid))


@router.get("/api/app/channels")
def channels(user: dict = Depends(viewer), db: Session = Depends(get_db)):
    q = scoped(select(Channel).order_by(Channel.id), Channel.profile_id, user)
    rows = db.scalars(q).all()
    if not rows:
        return []
    ids = scoped(select(Channel.id), Channel.profile_id, user)
    counts = {}
    for cid, status, n in db.execute(select(Post.channel_id, Post.status, func.count()).where(
            Post.channel_id.in_(ids), Post.status.in_(("approval", "scheduled", "published"))
    ).group_by(Post.channel_id, Post.status)):
        counts.setdefault(cid, {})[status] = n
    groups = dict(db.execute(scoped(select(Profile.id, Profile.group_id), Profile.id, user)).all())
    common = tg.group_id(db)
    return [channel_view(db, c, counts=counts.get(c.id, {}), group=groups.get(c.profile_id) or common)
            for c in rows]


@router.post("/api/app/channels")
def channel_create(body: ChannelIn, user: dict = Depends(editor), db: Session = Depends(get_db)):
    c = Channel(source_kind=body.source_kind, profile_id=new_profile_id(user, db))
    db.add(c)
    db.flush()
    _apply_channel(db, c, body, user.get("_allowed"))
    db.commit()
    db.refresh(c)
    tg.ensure_topic(db, c)
    core.event(db, f"Channel «{c.name}» created", "ok", c.id)
    return channel_view(db, c)


@router.put("/api/app/channels/{cid}")
def channel_update(cid: int, body: ChannelIn, user: dict = Depends(editor), db: Session = Depends(get_db)):
    c = own(user, db.get(Channel, cid))
    old_name = c.name
    old_targets = {a.id for a in c.targets}
    if body.previous_targets is not None and set(body.previous_targets) != old_targets:
        raise HTTPException(409, "Destinations changed. Reopen the channel.")
    allowed = user.get("_allowed")
    if allowed is not None and any(a.profile_id not in allowed for a in c.targets):
        raise HTTPException(409, "A channel destination belongs to another profile.")
    _apply_channel(db, c, body, allowed)
    db.flush()
    removed = old_targets - set(body.targets)
    if removed:
        # Preserve history and unresolved deliveries. A worker that has already
        # started sending will finish, but no pending post should start later.
        db.execute(update(Post).where(
            Post.channel_id == cid, Post.account_id.in_(removed),
            Post.status.in_(("scheduled", "approval")), Post.needs_review.is_(False),
            (Post.tiktok_check_at == 0) | (Post.tiktok_check_until <= now()),
        ).values(status="skipped", error="Destination removed from the channel"))
    db.commit()
    db.refresh(c)
    added = {a.id for a in c.targets} - old_targets
    if added and body.backfill:
        pipeline.backfill_posts(db, c, target_ids=added)
    if old_name != c.name:
        tg.rename_topic(db, c)
    return channel_view(db, c)


@router.delete("/api/app/channels/{cid}")
def channel_delete(cid: int, user: dict = Depends(editor), db: Session = Depends(get_db)):
    c = own(user, db.get(Channel, cid))
    gid = tg.group_id(db, c.profile_id)
    if gid and c.topic_id:
        tg.call("closeForumTopic", {"chat_id": gid, "message_thread_id": c.topic_id})
    core.event(db, f"Channel «{c.name}» deleted", "warn")
    db.delete(c)
    db.commit()
    return {"ok": True}


@router.post("/api/app/channels/{cid}/poll")
async def channel_poll(cid: int, user: dict = Depends(editor), db: Session = Depends(get_db)):
    c = own(user, db.get(Channel, cid))
    if c.source_kind == "manual":
        return {"added": 0, "error": ""}

    def go():
        from .db import SessionLocal
        with SessionLocal() as s:
            ch = s.get(Channel, cid)
            n = pipeline.poll_channel(s, ch)
            return n, ch.poll_error, ch.source_title
    added, error, title = await asyncio.to_thread(go)
    return {"added": added, "error": error, "source_title": title}


class UrlIn(BaseModel):
    url: str = Field(max_length=500)


class ChannelCheckIn(UrlIn):
    id: str = Field(pattern=r"^[a-f0-9]{32}$")


class ChannelCheckApproval(BaseModel):
    account_id: int = Field(gt=0)


def check_view(check: ChannelCheck) -> dict:
    return {"id": check.id, "url": check.url, "stage": check.stage, "failed_at": check.failed_at,
            "error": check.error, "telegram_url": check.telegram_url}


@router.get("/api/app/channels/{cid}/check")
def get_channel_check(cid: int, user: dict = Depends(editor), db: Session = Depends(get_db)):
    channel = own(user, db.get(Channel, cid))
    check = db.scalar(select(ChannelCheck).where(ChannelCheck.channel_id == cid,
                                                ChannelCheck.started_by == int(user["id"]))
                      .order_by(ChannelCheck.created_ms.desc(), ChannelCheck.id.desc()).limit(1))
    allowed = user.get("_allowed")
    targets = [{"id": a.id, "name": pipeline._account_label(a)} for a in channel.targets
               if a.platform == "tiktok" and a.method == "api" and (a.api or {}).get("access_token")
               and (allowed is None or a.profile_id in allowed)]
    return {"check": check_view(check) if check else None, "targets": targets,
            "has_group": bool(tg.group_id(db, channel.profile_id))}


@router.post("/api/app/channels/{cid}/check", status_code=202)
def start_channel_check(cid: int, body: ChannelCheckIn, user: dict = Depends(editor),
                        db: Session = Depends(get_db)):
    channel = own(user, db.get(Channel, cid))
    actor = int(user["id"])
    try:
        url = channel_checks.shorts_url(body.url)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    existing = db.get(ChannelCheck, body.id)
    if existing:
        if (existing.channel_id, existing.started_by, existing.url) != (cid, actor, url):
            _404()
        return check_view(existing)
    if not tg.group_id(db, channel.profile_id):
        raise HTTPException(409, "Connect a Telegram group with topics first")
    active = db.scalar(select(ChannelCheck).where(ChannelCheck.channel_id == cid,
                                                 ChannelCheck.started_by == actor,
                                                 ChannelCheck.stage.in_(channel_checks.ACTIVE),
                                                 ChannelCheck.created_ms >= channel_checks.expiry_cutoff())
                       .limit(1))
    if active:
        if active.url != url:
            raise HTTPException(409, "Finish the current check before starting another")
        return check_view(active)
    check = ChannelCheck(id=body.id, channel_id=cid, started_by=actor, url=url)
    db.add(check)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        check = db.get(ChannelCheck, body.id)
        if check is None or (check.channel_id, check.started_by, check.url) != (cid, actor, url):
            raise
    return check_view(check)


@router.post("/api/app/channels/{cid}/check/{check_id}/approve", status_code=202)
def approve_channel_check(cid: int, check_id: str, body: ChannelCheckApproval,
                          user: dict = Depends(editor), db: Session = Depends(get_db)):
    channel = own(user, db.get(Channel, cid))
    check = db.get(ChannelCheck, check_id)
    if check is None or check.channel_id != cid or check.started_by != int(user["id"]):
        _404()
    if check.stage in ("approved", "tiktok", "done") and check.account_id == body.account_id:
        return check_view(check)
    if check.stage != "ready" or check.created_ms < channel_checks.expiry_cutoff():
        raise HTTPException(409, "The sample is not waiting for approval or has expired")
    account = own(user, db.get(Account, body.account_id))
    problem = channel_checks.target_problem(db, channel, account)
    if problem:
        raise HTTPException(409, problem)
    if not channel_checks.claim(db, check, "ready", "approved", account_id=account.id, error="", failed_at=""):
        raise HTTPException(409, "This check already moved to the next step")
    return check_view(check)


@router.post("/api/app/channels/{cid}/check/{check_id}/cancel")
def cancel_channel_check(cid: int, check_id: str, user: dict = Depends(editor),
                         db: Session = Depends(get_db)):
    own(user, db.get(Channel, cid))
    check = db.get(ChannelCheck, check_id)
    if check is None or check.channel_id != cid or check.started_by != int(user["id"]):
        _404()
    if check.stage == "cancelled":
        return check_view(check)
    if check.stage not in ("queued", "ready") or not channel_checks.claim(
            db, check, check.stage, "cancelled", error="", failed_at=""):
        raise HTTPException(409, "This step is already running")
    shutil.rmtree(channel_checks.workdir(check), ignore_errors=True)
    return check_view(check)


@router.post("/api/app/channels/{cid}/url")
def channel_add_url(cid: int, body: UrlIn, user: dict = Depends(editor), db: Session = Depends(get_db)):
    c = own(user, db.get(Channel, cid))
    if not re.match(r"https?://", body.url.strip()):
        raise HTTPException(400, "a link starting with https://")
    item = pipeline.add_url(db, c, body.url.strip())
    return item_view(item)


class LinkImport(BaseModel):
    urls: list[Annotated[str, Field(max_length=2048)]] = Field(min_length=1, max_length=video_links.LIMIT)
    # A null route is a read-only preview. Echo the previewed route to add the selection.
    route: dict | None = None


def source_channel(db: Session, user: dict, cid: int) -> Channel:
    c = own(user, db.get(Channel, cid))
    if user.get("_profile") and c.profile_id != user["_profile"]:
        _404()
    return c


def source_route(db: Session, user: dict, c: Channel) -> dict:
    targets = []
    for account in sorted(c.targets, key=lambda a: a.id):
        own(user, account)
        targets.append({"id": account.id, "name": pipeline._account_label(account),
                        "platform": account.platform, "method": account.method,
                        "confirm": c.approval or direct.enabled(account),
                        "inbox": account.method == "api" and not direct.enabled(account)})
    return {"channel": c.id, "name": c.name, "profile": c.profile_id, "enabled": c.enabled,
            "approval": c.approval, "preset": c.preset_id, "targets": targets,
            "max_duration": c.max_duration, "schedule": scheduler_view(c.schedule),
            "tz": core.tz(db).key, "visibility": (c.options or {}).get("visibility", "public"),
            "made_for_kids": bool((c.options or {}).get("made_for_kids"))}


@router.post("/api/app/channels/{cid}/links")
def import_links(cid: int, body: LinkImport, user: dict = Depends(editor), db: Session = Depends(get_db)):
    route = source_route(db, user, source_channel(db, user, cid))
    if body.route is not None and body.route != route:
        raise HTTPException(409, "Channel changed. Check the links again.")
    if body.route is not None and not route["targets"]:
        raise HTTPException(409, "Choose a destination in the channel first.")
    rows = video_links.batch(db, cid, body.urls, save=body.route is not None)
    return {"rows": rows, "route": route}


@router.get("/api/app/channels/{cid}/upload")
def upload_route(cid: int, user: dict = Depends(editor), db: Session = Depends(get_db)):
    channel = source_channel(db, user, cid)
    return {"route": source_route(db, user, channel), "max_mb": MAX_UPLOAD_MB,
            "max_duration": channel.max_duration}


@router.get("/api/app/channels/{cid}/upload/{upload_id}")
def upload_receipt(cid: int, upload_id: str, response: Response, user: dict = Depends(editor),
                   db: Session = Depends(get_db)):
    from . import phone_upload
    response.headers["Cache-Control"] = "private, no-store"
    item = phone_upload.receipt(db, user, cid, upload_id)
    return {"item": item_view(item) if item else None}


@router.post("/api/app/channels/{cid}/upload")
async def channel_upload(request: Request, cid: int, file: UploadFile = File(...), title: str = Form(""),
                         upload_id: str | None = Form(None), route: str | None = Form(None),
                         user: dict = Depends(editor), db: Session = Depends(get_db)):
    # Empty fields must not silently switch a batch request to the legacy endpoint.
    form = await request.form()
    if "upload_id" in form or "route" in form:
        from . import phone_upload
        item, created = await phone_upload.save(db, user, cid, file, title, upload_id or "", route or "")
        return {**item_view(item), "created": created}
    c = source_channel(db, user, cid)
    tmp = core.media_dir("incoming") / f"up_{secrets.token_hex(6)}{Path(file.filename or 'v.mp4').suffix or '.mp4'}"
    await _save_upload(file, tmp, MAX_UPLOAD_MB)
    try:
        try:
            media = await asyncio.to_thread(montage.probe, tmp)
        except montage.MontageError as exc:
            raise HTTPException(400, "cannot read the video") from exc
        if not media.width or media.duration <= 0:
            raise HTTPException(400, "not a video")
        item = pipeline.add_manual(db, c, tmp, title=(title or Path(file.filename or "").stem)[:500])
        return item_view(item)
    finally:
        tmp.unlink(missing_ok=True)


# ------------------------------------------------------------------ items & queue
def queue_matches(db: Session, column, term: str):
    if db.get_bind().dialect.name == "sqlite":
        return func.clipflow_casefold(func.coalesce(column, "")).contains(term.casefold(), autoescape=True)
    return column.icontains(term, autoescape=True)


def match_source(db: Session, term: str):
    parsed = video_links.parse(term)
    if parsed:
        return Item.source_vid == parsed.vid
    return (queue_matches(db, Item.title, term) | queue_matches(db, Item.url, term)
            | queue_matches(db, Item.source_vid, term))


def match_post(db: Session, term: str):
    return (match_source(db, term) | queue_matches(db, Post.caption, term)
            | queue_matches(db, Post.youtube_heading, term))


@router.get("/api/app/items")
def items(status: str = "", channel: int = 0, limit: int = Query(50, ge=1, le=200),
          offset: int = Query(0, ge=0), search: str = Query("", max_length=2048),
          user: dict = Depends(viewer), db: Session = Depends(get_db)):
    q = scoped(select(Item, Channel.name, Channel.enabled).join(
        Channel, Item.channel_id == Channel.id), Channel.profile_id, user) \
        .order_by(Item.id.desc())
    if status:
        q = q.where(Item.status.in_(status.split(",")))
    if channel:
        q = q.where(Item.channel_id == channel)
    if search.strip():
        q = q.where(match_source(db, search.strip()))
    return [item_view(i, name, enabled) for i, name, enabled in db.execute(q.offset(offset).limit(limit))]


def retry_blocker(item: Item, channel: Channel) -> str:
    if item.status not in ("failed", "skipped", "new"):
        return "state"
    if not item.url and not (item.raw_path and Path(item.raw_path).is_file()):
        return "missing"
    if channel.max_duration and item.duration > channel.max_duration:
        return "duration"
    if not channel.targets:
        return "targets"
    return ""


@router.get("/api/app/items/{iid}")
def item_details(iid: int, offset: int = Query(0, ge=0), user: dict = Depends(viewer),
                 db: Session = Depends(get_db)):
    """Keep rendered parts accessible even when they have no destination posts."""
    item = db.get(Item, iid)
    if not item:
        _404()
    channel = source_channel(db, user, item.channel_id)
    editor_role = auth.allowed(user["_role"], "editor")
    blocker = retry_blocker(item, channel) if editor_role else "role"
    page = db.scalars(select(Clip).where(Clip.item_id == iid).order_by(
        Clip.part, Clip.id).offset(offset).limit(11)).all()
    clips = {c.id: {"id": c.id, "part": c.part, "parts": c.parts, "duration": c.duration,
                    "files": export_files(c), "posts": []} for c in page[:10]}
    for clip_id, view in clips.items():
        kinds = {entry["kind"] for entry in view["files"]}
        view["video"] = sign("clip", str(clip_id), hours=1) if "export" in kinds else ""
        view["thumb"] = sign("thumb", str(clip_id), hours=1) if "cover" in kinds else ""
    if clips:
        q = (select(Post.id, Post.status, Post.clip_id, Account)
             .join(Account, Account.id == Post.account_id)
             .where(Post.channel_id == channel.id, Post.clip_id.in_(list(clips))).order_by(Post.id))
        if user.get("_allowed") is not None:
            q = q.where(Account.profile_id.in_(user["_allowed"]))
        for pid, state, clip_id, account in db.execute(q):
            clips[clip_id]["posts"].append({"id": pid, "status": state,
                                            "account": pipeline._account_label(account),
                                            "platform": account.platform})
    return {**item_view(item, channel.name, channel.enabled),
            "clips": list(clips.values()), "has_more": len(page) > 10,
            "retention": pipeline.retention_info(db, iid),
            "route": source_route(db, user, channel) if editor_role else None,
            "can_retry": not blocker, "retry_blocker": blocker}


@router.get("/api/app/items/{iid}/archive")
def item_archive(iid: int, response: Response, user: dict = Depends(viewer), db: Session = Depends(get_db)):
    response.headers["Cache-Control"] = "private, no-store"
    item = db.get(Item, iid)
    if not item:
        _404()
    source_channel(db, user, item.channel_id)
    return source_archive.preview(db, item, user)


class ItemAction(BaseModel):
    action: str
    expected_status: str | None = None
    route: dict | None = None


@router.post("/api/app/items/{iid}")
def item_action(iid: int, body: ItemAction, user: dict = Depends(editor), db: Session = Depends(get_db)):
    i = db.get(Item, iid)
    if not i:
        _404()
    channel = source_channel(db, user, i.channel_id)
    if body.expected_status is not None and i.status != body.expected_status:
        raise HTTPException(409, "Video status changed. Check it again.")
    if body.action == "retry" and i.status in ("failed", "skipped", "new"):
        if body.route is not None and (body.route != source_route(db, user, channel) or retry_blocker(i, channel)):
            raise HTTPException(409, "Channel or source changed. Confirm the destinations again.")
        if not pipeline.retry_item(db, i, (i.status,)):
            raise HTTPException(409, "The video is already being processed")
    elif body.action == "skip" and i.status in ("new", "failed"):
        changed = db.execute(update(Item).where(Item.id == iid, Item.status == i.status,
                                                Item.attempts == i.attempts).values(status="skipped"))
        if changed.rowcount != 1:
            raise HTTPException(409, "The video is already being processed")
    else:
        raise HTTPException(400, "not now")
    db.commit()
    return item_view(i)


@router.get("/api/app/posts")
def posts(status: str = "", channel: int = 0, limit: int = Query(60, ge=1, le=200),
          offset: int = Query(0, ge=0), search: str = Query("", max_length=2048),
          account: int = Query(0, ge=0),
          user: dict = Depends(viewer), db: Session = Depends(get_db)):
    # Load titles, channels and part dependencies with the page, including
    # the active account/clip objects used by the detail serializer.
    q = (select(Post, Item.title, Channel.enabled, pipeline.waiting_for_part()).select_from(Post)
         .join(Channel, Post.channel_id == Channel.id)
         .join(Account, Account.id == Post.account_id)
         .join(Clip, Clip.id == Post.clip_id).join(Item, Item.id == Clip.item_id)
         .options(contains_eager(Post.account), contains_eager(Post.clip)))
    q = scoped(q, Channel.profile_id, user)
    if user.get("_allowed") is not None:
        q = q.where(Account.profile_id.in_(user["_allowed"]))
    if status:
        q = q.where(Post.status.in_(status.split(",")))
    if channel:
        q = q.where(Post.channel_id == channel)
    if account:
        q = q.where(Post.account_id == account)
    if search.strip():
        q = q.where(match_post(db, search.strip()))
    if status in ("scheduled", "approval", "approval,scheduled"):
        q = q.order_by(Post.status, Post.scheduled_at, Post.id)
    elif status in ("published", "draft"):
        q = q.order_by(Post.published_at.desc(), Post.id.desc())
    else:
        q = q.order_by(Post.id.desc())
    return [post_view(db, p, metadata=(title, enabled, earlier))
            for p, title, enabled, earlier in db.execute(q.offset(offset).limit(limit))]


@router.get("/api/app/queue/calendar")
def calendar(day: date | None = None, channel: int = Query(0, ge=0), account: int = Query(0, ge=0),
             search: str = Query("", max_length=2048), limit: int = Query(25, ge=1, le=100),
             offset: int = Query(0, ge=0), user: dict = Depends(viewer), db: Session = Depends(get_db)):
    if day and not 1970 <= day.year <= 2100:
        raise HTTPException(400, "Date out of range")
    filters = [Item.channel_id == Channel.id]
    ids = auth.profile_filter(user)
    if ids is not None:
        filters.append(Channel.profile_id.in_(ids))
    if user.get("_allowed") is not None:
        filters.append(Account.profile_id.in_(user["_allowed"]))
    if channel:
        filters.append(Post.channel_id == channel)
    if account:
        filters.append(Post.account_id == account)
    if term := search.strip():
        filters.append(match_post(db, term))
    return planner.week(db, day, filters, offset, limit)


@router.get("/api/app/queue/filters")
def queue_filters(user: dict = Depends(viewer), db: Session = Depends(get_db)):
    channels_q = scoped(select(Channel.id, Channel.name), Channel.profile_id, user)
    accounts_q = scoped(select(Account), Account.profile_id, user)
    return {
        "channels": [{"id": cid, "name": name} for cid, name in db.execute(channels_q.order_by(Channel.name, Channel.id))],
        "accounts": [{"id": a.id, "name": pipeline._account_label(a)}
                     for a in db.scalars(accounts_q.order_by(Account.name, Account.id))],
        "tz": core.tz(db).key,
    }


@router.post("/api/app/queue/series")
def series_plan(body: series.Plan, user: dict = Depends(editor), db: Session = Depends(get_db)):
    return series.arrange(db, user, body)


# ------------------------------------------------------------------ private clip exports
@router.get("/api/app/clips/{cid}/edit")
def edit_source(cid: int, user: dict = Depends(editor), db: Session = Depends(get_db)):
    return edits.source(db, user, cid)


@router.post("/api/app/clips/{cid}/edit", status_code=202)
def edit_submit(cid: int, body: edits.Edit, user: dict = Depends(editor), db: Session = Depends(get_db)):
    return edits.submit(db, user, cid, body)


@router.get("/api/app/edits")
def edit_list(offset: int = Query(0, ge=0), clip: int = Query(0, ge=0),
              user: dict = Depends(editor), db: Session = Depends(get_db)):
    return edits.recent(db, user, offset, clip)


@router.get("/api/app/edits/{jid}")
def edit_details(jid: str, response: Response, user: dict = Depends(editor), db: Session = Depends(get_db)):
    response.headers["Cache-Control"] = "private, no-store"
    return edits.detail(db, user, jid)


@router.delete("/api/app/edits/{jid}")
def edit_delete(jid: str, user: dict = Depends(editor), db: Session = Depends(get_db)):
    return edits.remove(db, user, jid)


@router.get("/api/app/posts/{pid}")
def post_get(pid: int, user: dict = Depends(viewer), db: Session = Depends(get_db)):
    post = own_ch(user, db, db.get(Post, pid))
    own(user, post.account)
    return post_details(db, post, user)


def post_details(db: Session, post: Post, user: dict) -> dict:
    channel = db.get(Channel, post.channel_id)
    item = post.clip.item if post.clip else None
    gid = tg.group_id(db, channel.profile_id)
    allowed = user.get("_allowed")
    can_check = (auth.allowed(user["_role"], "editor") and pipeline.can_check_tiktok(post, now())
                 and (allowed is None or post.account.profile_id in allowed))
    return {**post_view(db, post), "channel_name": channel.name, "tz": core.tz(db).key,
            "files": export_files(post.clip),
            "telegram_url": tg.topic_link(gid, channel.topic_id),
            "source_url": item.url if item and item.url.startswith(("https://", "http://")) else "",
            "can_check_tiktok": can_check}


@router.post("/api/app/posts/{pid}/creator")
def creator_options(pid: int, user: dict = Depends(editor), db: Session = Depends(get_db)):
    post = own_ch(user, db, db.get(Post, pid))
    own(user, post.account)
    return direct.creator(db, post)


@router.post("/api/app/posts/{pid}/direct")
def direct_approve(pid: int, body: direct.Approval, user: dict = Depends(editor), db: Session = Depends(get_db)):
    post = own_ch(user, db, db.get(Post, pid))
    own(user, post.account)
    if pipeline.checking_tiktok(post) or (pipeline.post_needs_review(post) and not body.checked_platform):
        raise HTTPException(409, "Check the original upload first")
    choices = direct.choices(db, post, body, user["id"])
    if not pipeline.schedule_post(db, post, at=now() if body.at_once else 0,
                                  choices=choices, caption=body.caption, restart=True, checked=True):
        raise HTTPException(409, "Reopen the post")
    if post.tg_message:
        tg.edit_markup(post.tg_chat, post.tg_message, None)
    db.refresh(post)
    return post_view(db, post)


@router.post("/api/app/posts/{pid}/check-tiktok")
def post_check_tiktok(pid: int, user: dict = Depends(editor), db: Session = Depends(get_db)):
    post = own_ch(user, db, db.get(Post, pid))
    own(user, post.account)
    result = jobs.check_post_status(db, post)
    db.refresh(post)
    return {"result": result, "post": post_details(db, post, user)}


@router.get("/api/app/posts/{pid}/slot")
def post_slot(pid: int, not_before: int | None = Query(None, gt=0),
              local_time: str | None = Query(None, max_length=16), zone: str = "",
              device_zone: str = Query("", max_length=100),
              user: dict = Depends(editor), db: Session = Depends(get_db)):
    post = own_ch(user, db, db.get(Post, pid))
    own(user, post.account)
    if post.status not in ("scheduled", "failed") or pipeline.post_needs_review(post):
        raise HTTPException(409, "This video cannot be rescheduled now")
    if (not_before is None) == (local_time is None):
        raise HTTPException(422, "Choose one start time")
    if local_time is not None:
        tz = core.tz(db)
        if zone != tz.key:
            raise HTTPException(409, "Schedule time zone changed. Reopen the post.")
        try:
            not_before = planner.local_timestamp(local_time, ZoneInfo(device_zone) if device_zone else tz)
        except (ValueError, ZoneInfoNotFoundError):
            raise HTTPException(400, "Invalid or repeated local time") from None
    return {"at": reschedule_slot(db, post, not_before), "not_before": not_before,
            "original_at": post.scheduled_at, "original_status": post.status}


def reschedule_slot(db: Session, post: Post, not_before: int) -> int:
    if not now() < not_before <= now() + 90 * 86400:
        raise HTTPException(400, "Choose a future date within the next 90 days")
    slot = pipeline.next_post_slot(db, post, not_before=not_before)
    if not slot:
        raise HTTPException(409, "No slot matched the account limits or video part order")
    return slot


class PostAction(BaseModel):
    action: str
    caption: str = Field(default="", max_length=5000)
    youtube_heading: str | None = Field(default=None, max_length=100)
    previous_caption: str | None = Field(default=None, max_length=5000)
    previous_heading: str | None = Field(default=None, max_length=100)
    at: int = 0
    expected_at: int = Field(default=0, ge=0)
    original_at: int | None = Field(default=None, ge=0)
    original_status: str = ""
    zone: str = ""
    checked_platform: bool = False


@router.post("/api/app/posts/{pid}")
def post_action(pid: int, body: PostAction, user: dict = Depends(editor), db: Session = Depends(get_db)):
    p = own_ch(user, db, db.get(Post, pid))
    own(user, p.account)
    a = body.action
    if ((body.original_at is not None and p.scheduled_at != body.original_at)
            or (body.original_status and p.status != body.original_status)):
        raise HTTPException(409, "Schedule changed. Reopen the post.")
    if ((body.previous_caption is not None and p.caption != body.previous_caption)
            or (body.previous_heading is not None and p.youtube_heading != body.previous_heading)):
        raise HTTPException(409, core.t(core.lang(db), "caption_changed"))
    checked = False
    if a in ("now", "retry", "reschedule", "skip") and pipeline.checking_tiktok(p):
        raise HTTPException(409, "ClipFlow is still checking the original TikTok upload")
    if p.status == "failed" and a in ("now", "retry", "reschedule") and pipeline.post_needs_review(p):
        if not body.checked_platform:
            raise HTTPException(409, "Check the account for the original upload before retrying")
        checked = True
    if a in ("approve", "now", "retry", "reschedule") and direct.enabled(p.account) and (
            p.status != "scheduled" or not direct.approved(p)):
        raise HTTPException(409, "Confirm TikTok Direct Post for this video first")
    if a in ("approve", "now") and p.status == "approval":
        # This card shows one account. The Telegram clip prompt and bulk
        # action remain available to approve multiple ordinary destinations.
        if not pipeline.schedule_post(db, p, at=now() if a == "now" else 0):
            raise HTTPException(409, core.t(core.lang(db), "approval_wait"))
        if p.tg_message and not pipeline.awaiting_approval(db, p.clip_id):
            tg.edit_markup(p.tg_chat, p.tg_message, None)
    elif a == "now" and p.status in ("scheduled", "failed"):
        if not pipeline.schedule_post(db, p, at=now(), restart=True, checked=checked):
            raise HTTPException(409, "The video state changed. Reopen its card.")
    elif a == "retry" and p.status == "failed":
        if not pipeline.schedule_post(db, p, restart=True, checked=checked):
            raise HTTPException(409, "The video state changed. Reopen its card.")
    elif a == "reschedule" and p.status in ("scheduled", "failed"):
        lock_schedule(db)
        if body.zone and body.zone != core.tz(db).key:
            raise HTTPException(409, "Schedule changed. Reopen the post.")
        slot = reschedule_slot(db, p, body.at) if body.at else 0
        if body.expected_at and slot != body.expected_at:
            raise HTTPException(409, "The available time changed. Find a new slot before confirming.")
        if not pipeline.schedule_post(db, p, at=slot, checked=checked):
            raise HTTPException(409, "The video state changed. Reopen its card.")
    elif a == "skip" and p.status in ("approval", "scheduled", "failed"):
        changed = db.execute(update(Post).where(
            Post.id == pid, Post.status == p.status, Post.scheduled_at == p.scheduled_at,
            Post.caption == p.caption, Post.youtube_heading == p.youtube_heading,
            Post.tiktok_publish_id == p.tiktok_publish_id, Post.tiktok_check_until == p.tiktok_check_until,
            Post.needs_review == p.needs_review, Post.error == p.error).values(status="skipped", immediate_until=0))
        db.commit()
        if changed.rowcount != 1:
            raise HTTPException(409, "The video state changed. Reopen its card.")
        if p.tg_message and (direct.enabled(p.account) or not pipeline.awaiting_approval(db, p.clip_id)):
            tg.edit_markup(p.tg_chat, p.tg_message, None)
    elif a == "caption" and p.status in ("approval", "scheduled", "failed"):
        if not body.caption.strip():
            raise HTTPException(400, "empty caption")
        if len(body.caption.strip()) > pipeline.PLATFORM_LIMITS.get(p.account.platform, 2200):
            raise HTTPException(400, "Caption exceeds the platform limit")
        values = {"caption": body.caption.strip()}
        if body.youtube_heading is not None and p.account.platform == "youtube":
            values["youtube_heading"] = body.youtube_heading.strip()
        changed = db.execute(update(Post).where(
            Post.id == pid, Post.status == p.status, Post.scheduled_at == p.scheduled_at,
            Post.caption == p.caption, Post.youtube_heading == p.youtube_heading).values(**values))
        if changed.rowcount != 1:
            raise HTTPException(409, "The video state changed. Reopen its card.")
        db.commit()
    else:
        raise HTTPException(400, "not possible for this post now")
    db.refresh(p)
    return post_view(db, p)


# ------------------------------------------------------------------ accounts
class AccountIn(BaseModel):
    platform: str = "tiktok"
    method: str = "web"
    name: str = Field(default="", max_length=120)
    proxy: str | None = Field(default=None, max_length=300)
    paused: bool = False
    options: dict = Field(default_factory=dict)
    api_mode: str = "inbox"
    api_privacy: str | None = None


def _apply_account(a: Account, body: AccountIn) -> None:
    if body.platform not in ("tiktok", "youtube"):
        raise HTTPException(400, "unknown platform")
    if body.method not in ("web", "api") or (body.method == "api" and body.platform != "tiktok"):
        raise HTTPException(400, "the API way exists for TikTok only")
    if body.proxy and not browser.parse_proxy(body.proxy):
        raise HTTPException(400, "proxy: http://user:pass@host:port")
    if a.paused and not body.paused and a.hold_reason in ("review", "reach"):
        raise HTTPException(409, "Use Resume after reviewing this account")
    a.platform, a.method, a.name, a.paused = body.platform, body.method, body.name.strip(), body.paused
    try:
        cap = max(0, min(50, int(body.options.get("per_day") or 0)))
    except (TypeError, ValueError):
        cap = 0
    old = dict(a.options or {})
    if body.proxy is not None:
        a.proxy = body.proxy.strip()
        for key in ("proxies", "proxy_pool", "proxy_index"):
            old.pop(key, None)
    warm = bool(body.options.get("warmup"))
    try:
        reach_min = max(0, min(100000, int(body.options.get("reach_min") or safety.REACH_MIN_VIEWS)))
    except (TypeError, ValueError):
        reach_min = safety.REACH_MIN_VIEWS
    a.options = {**old, "own_brand": bool(body.options.get("own_brand")), "per_day": cap, "warmup": warm,
                 "warmup_start": (old.get("warmup_start") if old.get("warmup") else 0) or (now() if warm else 0),
                 "pause_on_low_reach": bool(body.options.get("pause_on_low_reach")), "reach_min": reach_min,
                 "low_reach": bool(old.get("low_reach"))}
    api = dict(a.api or {})
    api["mode"] = body.api_mode if body.api_mode in ("inbox", "direct") else "inbox"
    if body.api_privacy is not None:
        if body.api_privacy not in ("SELF_ONLY", "PUBLIC_TO_EVERYONE", "FOLLOWER_OF_CREATOR",
                                    "MUTUAL_FOLLOW_FRIENDS"):
            raise HTTPException(400, "Invalid privacy choice")
        api["privacy"] = body.api_privacy
    api.setdefault("privacy", "SELF_ONLY")
    a.api = api


@router.get("/api/app/accounts")
def accounts(user: dict = Depends(viewer), db: Session = Depends(get_db)):
    q = scoped(select(Account).order_by(Account.id), Account.profile_id, user)
    return [account_view(a, include_proxy=auth.allowed(user["_role"], "admin")) for a in db.scalars(q).all()]


@router.get("/api/app/accounts/{aid}/health")
def account_health(aid: int, user: dict = Depends(viewer), db: Session = Depends(get_db)):
    acc = own(user, db.get(Account, aid))
    ts = now()
    sent = pipeline.sent_times(db, acc, ts - 86400 + 1)
    cap = pipeline.rolling_cap(acc)
    pending = db.scalar(select(func.count(Post.id)).where(
        Post.account_id == aid, Post.status == "failed", Post.needs_review.is_(True)))
    return {"sent": len(sent), "cap": cap, "available_at": scheduler.rolling_block(sent, ts, cap),
            "pending": pending, "reach": safety.reach_report(db, acc)}


@router.post("/api/app/accounts")
def account_create(body: AccountIn, user: dict = Depends(admin), db: Session = Depends(get_db)):
    a = Account(platform=body.platform, profile_id=new_profile_id(user, db))
    _apply_account(a, body)
    db.add(a)
    db.commit()
    core.event(db, f"Account added: {pipeline._account_label(a)}", "ok")
    return account_view(a)


@router.put("/api/app/accounts/{aid}")
def account_update(aid: int, body: AccountIn, user: dict = Depends(admin), db: Session = Depends(get_db)):
    a = own(user, db.get(Account, aid))
    _apply_account(a, body)
    db.commit()
    return account_view(a)


@router.delete("/api/app/accounts/{aid}")
def account_delete(aid: int, user: dict = Depends(admin), db: Session = Depends(get_db)):
    a = own(user, db.get(Account, aid))
    browser.session_file(a.id).unlink(missing_ok=True)
    core.event(db, f"Account removed: {pipeline._account_label(a)}", "warn")
    db.delete(a)
    db.commit()
    return {"ok": True}


@router.post("/api/app/accounts/{aid}/check")
async def account_check(aid: int, user: dict = Depends(admin), db: Session = Depends(get_db)):
    own(user, db.get(Account, aid))

    def go():
        from .db import SessionLocal
        with SessionLocal() as s:
            acc = s.get(Account, aid)
            if acc is None:
                return None
            jobs.check_account(s, acc)
            return account_view(acc)
    res = await asyncio.to_thread(go)
    return res or _404()


@router.post("/api/app/accounts/{aid}/resume")
def account_resume(aid: int, user: dict = Depends(admin), db: Session = Depends(get_db)):
    """Lift a cool-down, a low-reach mark and a pause by hand."""
    a = own(user, db.get(Account, aid))
    if not safety.resume(db, a):
        raise HTTPException(409, core.t(core.lang(db), "hold_locked", until=core.fmt_time(a.cooldown_until, db)))
    core.event(db, f"{pipeline._account_label(a)}: resumed by hand", "info")
    return account_view(a)


class CookiesIn(BaseModel):
    text: str = Field(max_length=2_000_000)


@router.post("/api/app/accounts/{aid}/cookies")
def account_cookies(aid: int, body: CookiesIn, user: dict = Depends(admin), db: Session = Depends(get_db)):
    a = own(user, db.get(Account, aid))
    try:
        n = browser.import_cookies(a, body.text)
    except browser.BrowserError as e:
        raise HTTPException(400, str(e))
    a.status, a.status_note = "new", f"{n} cookies imported — press Check"
    db.commit()
    core.event(db, f"{pipeline._account_label(a)}: sign-in imported ({n} cookies)", "ok")
    return account_view(a)


# ------------------------------------------------------------------ farm: bulk intake + bulk profile edit
@router.post("/api/app/accounts/import_bulk")
async def accounts_import_bulk(file: UploadFile = File(...), platform: str = Form("tiktok"),
                               user: dict = Depends(admin), db: Session = Depends(get_db)):
    """Create many accounts at once from a ZIP of cookies files (one per
    account; optional `meta.json` carries proxy, nickname, bio, avatar).
    Also accepts a single cookies file."""
    if platform not in ("tiktok", "youtube"):
        raise HTTPException(400, "unknown platform")
    data = await file.read(32 * 1024 * 1024 + 1)
    if len(data) > 32 * 1024 * 1024:
        raise HTTPException(400, "file is too big")
    rows = farm.parse_bulk(data, file.filename or "")
    if not rows:
        raise HTTPException(400, "nothing parsed from the file")
    report = farm.import_rows(db, rows, profile_id=new_profile_id(user, db),
                              platform=platform)
    core.event(db, f"Bulk import: {report['count']} accounts added, "
               f"{len(report['errors'])} skipped", "ok" if report["count"] else "warn")
    return report


class BulkProfileIn(BaseModel):
    account_ids: list[int] = Field(default_factory=list)
    nickname: str = Field(default="", max_length=30)
    bio: str = Field(default="", max_length=80)
    asset_id: int | None = None       # a picture asset to use as the avatar
    gap_min: int = Field(default=7, ge=1, le=120)
    gap_max: int = Field(default=20, ge=1, le=240)


@router.post("/api/app/accounts/bulk_profile")
def accounts_bulk_profile(body: BulkProfileIn, user: dict = Depends(admin),
                          db: Session = Depends(get_db)):
    """Start a background worker that opens each account's browser in turn
    and applies the asked changes. Avatar can be an uploaded asset or the
    `pending_avatar.jpg` saved alongside the account at import time."""
    ids: list[int] = []
    for aid in body.account_ids:
        a = db.get(Account, aid)
        if a is None:
            continue
        own(user, a)
        if a.platform != "tiktok":
            continue
        ids.append(int(a.id))
    if not ids:
        raise HTTPException(400, "no eligible TikTok accounts selected")
    avatar_path = ""
    if body.asset_id:
        asset = db.get(Asset, int(body.asset_id))
        if asset is None or not Path(asset.path).exists():
            raise HTTPException(400, "asset not found")
        own(user, asset)
        avatar_path = str(asset.path)
    task = farm.start_bulk_edit(ids, nickname=body.nickname, bio=body.bio,
                                avatar_path=avatar_path,
                                gap=(body.gap_min, body.gap_max))
    core.event(db, f"Bulk edit started: {len(ids)} accounts", "info")
    return farm.task_view(task)


@router.get("/api/app/accounts/bulk_profile")
def accounts_bulk_list(user: dict = Depends(admin)):
    return [farm.task_view(t) for t in farm.list_tasks()]


@router.get("/api/app/accounts/bulk_profile/{task_id}")
def accounts_bulk_status(task_id: str, user: dict = Depends(admin)):
    t = farm.get_task(task_id)
    if t is None:
        raise HTTPException(404, "task not found")
    return farm.task_view(t)


@router.delete("/api/app/accounts/bulk_profile/{task_id}")
def accounts_bulk_stop(task_id: str, user: dict = Depends(admin)):
    if not farm.stop_task(task_id):
        raise HTTPException(404, "task not found")
    return {"ok": True}


class ProxyDistributeIn(BaseModel):
    account_ids: list[int] = Field(default_factory=list)
    text: str = Field(default="", max_length=200_000)
    mode: str = "roundrobin"           # one_each | roundrobin | pool


@router.post("/api/app/accounts/distribute_proxies")
def accounts_distribute_proxies(body: ProxyDistributeIn, user: dict = Depends(admin),
                                db: Session = Depends(get_db)):
    """Parse a list of proxies and spread them across the chosen accounts.

    mode=one_each   first proxy to the first account, second to the second…
    mode=roundrobin cycle if there are fewer proxies than accounts
    mode=pool       store a list with the first address selected
    """
    if body.mode not in ("one_each", "roundrobin", "pool"):
        raise HTTPException(400, "unknown mode")
    proxies = farm.parse_proxy_list(body.text)
    if not proxies:
        raise HTTPException(400, "no proxies parsed")
    if any(len(p) > 300 or not browser.parse_proxy(p) for p in proxies):
        raise HTTPException(400, "Invalid proxy list. Check the addresses and ports.")
    ids: list[int] = []
    for aid in body.account_ids:
        a = db.get(Account, aid)
        if a is None:
            continue
        own(user, a)
        ids.append(int(a.id))
    if not ids:
        raise HTTPException(400, "no accounts selected")
    report = farm.distribute_proxies(db, ids, proxies, mode=body.mode)
    core.event(db, f"Proxies distributed: {report['updated']} accounts, "
               f"mode={body.mode}", "ok")
    return report


@router.post("/api/app/accounts/{aid}/login")
async def account_login(aid: int, user: dict = Depends(admin), db: Session = Depends(get_db)):
    a = own(user, db.get(Account, aid))
    if a.method != "web":
        raise HTTPException(400, "this account uses the API")
    if not env.https:
        raise HTTPException(400, "HTTPS is required for sign-in")
    try:
        s = await asyncio.to_thread(browser.start_login, a, int(user["id"]))
    except browser.BrowserError as e:
        raise HTTPException(400, str(e))
    return {"sid": s.id, "width": browser.LOGIN_VIEWPORT["width"], "height": browser.LOGIN_VIEWPORT["height"]}


@router.get("/api/app/login/{sid}/frame")
async def login_frame(sid: str, user: dict = Depends(admin), db: Session = Depends(get_db)):
    try:
        s = browser.get_login(sid, int(user["id"]))
        own(user, db.get(Account, s.account_id))
        data = await asyncio.to_thread(s.call, "frame", 15)
    except browser.BrowserError as e:
        raise HTTPException(410, str(e))
    return Response(data, media_type="image/jpeg", headers={"Cache-Control": "no-store",
                                                            "X-Page-Host": s.url[:300]})


@router.post("/api/app/login/{sid}/{cmd}")
async def login_cmd(sid: str, cmd: str, request: Request, user: dict = Depends(admin),
                    db: Session = Depends(get_db)):
    params = {"tap": ("x", "y"), "drag": ("x1", "y1", "x2", "y2"), "scroll": ("dy",),
              "type": ("text",), "key": ("key",), "back": (), "status": (), "finish": (), "cancel": ()}
    if cmd not in params:
        raise HTTPException(400, "unknown command")
    try:
        body = await request.json()
    except ValueError:
        body = {}
    args = {key: body[key] for key in params[cmd] if key in body} if isinstance(body, dict) else {}
    try:
        s = browser.get_login(sid, int(user["id"]))
        own(user, db.get(Account, s.account_id))
        res = await asyncio.to_thread(s.call, cmd, 30, **args)
    except browser.BrowserError as e:
        raise HTTPException(400, str(e))
    saved_now = not getattr(s, "_notified_save", False) and (
        cmd == "finish" or (cmd == "status" and isinstance(res, dict) and res.get("auto_saved")))
    if saved_now:
        a = db.get(Account, s.account_id)
        if a is not None:
            a.status, a.status_note = "checking", "signed in — checking"
            db.commit()
            core.event(db, f"{pipeline._account_label(a)}: signed in from the app", "ok")
            s._notified_save = True
            # Background check so the handle shows up without the user
            # doing anything else. Runs in a worker thread because
            # jobs.check_account spins up a sync Playwright context.
            def _check_bg(aid: int):
                from .db import SessionLocal as SL
                with SL() as sdb:
                    acc = sdb.get(Account, aid)
                    if acc is not None:
                        try:
                            jobs.check_account(sdb, acc)
                        except Exception as e:  # noqa: BLE001
                            sdb.rollback()
                            acc.status, acc.status_note = "error", "account check failed"
                            sdb.commit()
                            core.log.warning("post-login check failed: %s", type(e).__name__)
            threading.Thread(target=_check_bg, args=(a.id,),
                             name=f"post-login-check-{a.id}", daemon=True).start()
    return {"ok": True, "result": res if isinstance(res, (dict, bool)) else True}


@router.get("/api/app/accounts/{aid}/tiktok-auth")
def tiktok_auth(aid: int, user: dict = Depends(admin), db: Session = Depends(get_db)):
    from .uploaders import UploadError, tiktok_api
    a = own(user, db.get(Account, aid))
    if a.method != "api":
        raise HTTPException(400, "this account signs in through the browser")
    if not env.https:
        raise HTTPException(400, "needs an https address")
    state = tiktok_api.new_state()
    _oauth_states[state] = (a.id, time.time())
    try:
        return {"url": tiktok_api.authorize_url(state), "redirect_uri": tiktok_api.redirect_uri()}
    except UploadError as e:
        raise HTTPException(400, str(e))


@router.get("/api/tiktok/callback", response_class=HTMLResponse)
def tiktok_callback(code: str = "", state: str = "", error: str = "", db: Session = Depends(get_db)):
    from .uploaders import UploadError, tiktok_api
    entry = _oauth_states.pop(state, None)
    page = ("<!doctype html><meta name=viewport content='width=device-width'>"
            "<body style='background:#0b0b0f;color:#eee;font:16px system-ui;padding:32px'>{}</body>")
    if error or not entry or time.time() - entry[1] > 900:
        return HTMLResponse(page.format("TikTok: " + html.escape(error or "link expired — start again in the app")),
                            status_code=400)
    a = db.get(Account, entry[0])
    if a is None:
        return HTMLResponse(page.format("account not found"), status_code=404)
    try:
        tokens = tiktok_api.exchange_code(code)
    except UploadError as e:
        return HTMLResponse(page.format(html.escape(str(e))), status_code=400)
    api = dict(a.api or {})
    api.update(tokens)
    a.api, a.status, a.status_note = api, "ok", ""
    db.commit()
    core.event(db, f"{pipeline._account_label(a)}: connected to the TikTok API", "ok")
    return HTMLResponse(page.format("Готово. TikTok подключён — вернитесь в Telegram.<br>"
                                    "Done. TikTok is connected — go back to Telegram."))


# ------------------------------------------------------------------ presets & assets
class PresetIn(BaseModel):
    name: str = Field(default="", max_length=120)
    settings: dict = Field(default_factory=dict)


@router.get("/api/app/presets")
def presets(user: dict = Depends(viewer), db: Session = Depends(get_db)):
    return [{"id": p.id, "name": p.name, "settings": montage.merged(p.settings)}
            for p in db.scalars(scoped(select(Preset).order_by(Preset.id), Preset.profile_id, user)).all()]


@router.get("/api/app/presets/defaults")
def preset_defaults(user: dict = Depends(viewer)):
    from . import subtitles
    return {"settings": montage.merged({}), "available": subtitles.available()}


@router.post("/api/app/presets")
def preset_create(body: PresetIn, user: dict = Depends(editor), db: Session = Depends(get_db)):
    p = Preset(name=body.name.strip() or "Preset", settings=montage.merged(body.settings),
               profile_id=new_profile_id(user, db))
    db.add(p)
    db.commit()
    return {"id": p.id, "name": p.name, "settings": p.settings}


@router.put("/api/app/presets/{pid}")
def preset_update(pid: int, body: PresetIn, user: dict = Depends(editor), db: Session = Depends(get_db)):
    p = own(user, db.get(Preset, pid))
    p.name = body.name.strip() or p.name
    p.settings = montage.merged(body.settings)
    db.commit()
    return {"id": p.id, "name": p.name, "settings": p.settings}


@router.delete("/api/app/presets/{pid}")
def preset_delete(pid: int, user: dict = Depends(editor), db: Session = Depends(get_db)):
    p = own(user, db.get(Preset, pid))
    db.delete(p)
    db.commit()
    return {"ok": True}


class PreviewIn(BaseModel):
    settings: dict = Field(default_factory=dict)
    item_id: int = Field(default=0, ge=0)
    seconds: int = 12


@router.get("/api/app/presets/preview-sources")
def preset_preview_sources(user: dict = Depends(editor), db: Session = Depends(get_db)):
    q = scoped(select(Item, Channel.name).join(Channel).where(Item.raw_path != "")
               .order_by(Item.id.desc()).limit(100), Channel.profile_id, user)
    sources = []
    for item, channel in db.execute(q):
        if Path(item.raw_path).is_file():
            sources.append({"id": item.id, "title": item.title, "channel": channel})
            if len(sources) == 20:
                break
    return sources


@router.post("/api/app/presets/preview")
async def preset_preview(body: PreviewIn, user: dict = Depends(editor), db: Session = Depends(get_db)):
    """Render the settings on a test clip (or one of the channel's videos)."""
    src_item = own_ch(user, db, db.get(Item, body.item_id)) if body.item_id else None
    source = Path(src_item.raw_path) if src_item and src_item.raw_path else None
    if src_item and (source is None or not source.is_file()):
        raise HTTPException(404, "The source video is no longer available")
    if not _preview_lock.acquire(blocking=False):
        raise HTTPException(429, "a preview is already being made")
    try:
        assets = pipeline.assets_map(db, user.get("_allowed"))
        title = src_item.title if src_item else "Проверка монтажа: заголовок ролика"
        ident = secrets.token_hex(6)
        work = core.media_dir("previews", f"w_{ident}")
        cfg = montage.merged(body.settings)
        if source is None:
            cfg["parts"]["enabled"] = False

        def go():
            src = source or montage.test_video(work / "test.mp4", min(30, max(6, body.seconds)),
                                               horizontal=cfg.get("format") == "vertical_fill")
            transcriber = pipeline._transcriber(cfg) if source else None
            tts = pipeline._tts(cfg)
            if source and cfg["subtitles"].get("enabled") and transcriber is None:
                raise montage.MontageError("faster-whisper is required to preview subtitles")
            outs = montage.render(src, work, cfg, title=title, assets=assets, seed=body.item_id or 1,
                                  transcriber=transcriber, tts=tts, first_part_only=True)
            if not outs:
                raise montage.MontageError("The preset did not produce a video")
            dest = core.media_dir("previews") / f"{ident}.mp4"
            shutil.move(str(outs[0].path), dest)
            return outs[0].parts
        try:
            parts = await asyncio.to_thread(go)
        except montage.MontageError as e:
            raise HTTPException(400, str(e))
        finally:
            shutil.rmtree(work, ignore_errors=True)
        for old in core.media_dir("previews").glob("*.mp4"):
            if old.stat().st_mtime < time.time() - 3600:
                old.unlink(missing_ok=True)
        return {"url": sign("preview", ident, hours=2), "parts": parts}
    finally:
        _preview_lock.release()


@router.get("/api/app/assets")
def assets(user: dict = Depends(viewer), db: Session = Depends(get_db)):
    q = scoped(select(Asset).order_by(Asset.id.desc()), Asset.profile_id, user)
    return [asset_view(a) for a in db.scalars(q).all()]


@router.post("/api/app/assets")
async def asset_upload(file: UploadFile = File(...), user: dict = Depends(editor),
                       db: Session = Depends(get_db)):
    name = Path(file.filename or "file").name
    ext = Path(name).suffix.lower()
    kind = ("image" if ext in (".png", ".jpg", ".jpeg", ".webp", ".gif") else
            "video" if ext in (".mp4", ".mov", ".webm", ".mkv") else
            "audio" if ext in (".mp3", ".wav", ".m4a", ".ogg", ".aac") else
            "font" if ext in (".ttf", ".otf") else "")
    if not kind:
        raise HTTPException(400, "PNG/JPG/WEBP, MP4/MOV/WEBM, MP3/WAV/M4A or TTF/OTF")
    tmp = core.media_dir("assets") / f"tmp_{secrets.token_hex(6)}{ext}"
    await _save_upload(file, tmp, 200)
    a = Asset(name=name[:200], kind=kind, path="", size=tmp.stat().st_size, profile_id=new_profile_id(user, db))
    db.add(a)
    db.flush()
    dest = core.media_dir("assets") / f"{a.id}{ext}"
    tmp.replace(dest)
    a.path = str(dest)
    if kind in ("image", "video", "audio"):
        try:
            m = montage.probe(dest)
            a.width, a.height, a.duration = m.width, m.height, m.duration
        except montage.MontageError:
            pass
        if kind == "image" and not a.width:
            dest.unlink(missing_ok=True)
            db.rollback()
            raise HTTPException(400, "cannot read the picture")
    db.commit()
    return asset_view(a)


class BannerIn(BaseModel):
    text: str = Field(default="", max_length=400)
    bg: str = "#D4FF3A"
    fg: str = "#0B0B0F"
    shape: str = "pill"             # pill | card | ribbon
    font_size: int = Field(default=72, ge=24, le=200)
    width: int = Field(default=900, ge=200, le=1600)
    padding: int = Field(default=44, ge=8, le=200)
    radius: int = Field(default=48, ge=0, le=200)
    border: str = ""
    border_width: int = Field(default=0, ge=0, le=20)
    shadow: bool = True
    emoji: str = Field(default="", max_length=8)
    max_lines: int = Field(default=3, ge=1, le=6)
    bold: bool = True
    name: str = Field(default="", max_length=200)


@router.get("/api/app/assets/banner/presets")
def banner_presets(user: dict = Depends(viewer)):
    from . import banner_gen
    return {"presets": banner_gen.PRESETS, "shapes": list(banner_gen.SHAPES)}


@router.post("/api/app/assets/banner")
def asset_banner(body: BannerIn, user: dict = Depends(editor),
                 db: Session = Depends(get_db)):
    """Make a PNG banner from text and record it as an Asset."""
    from . import banner_gen
    if body.shape not in banner_gen.SHAPES:
        raise HTTPException(400, "unknown shape")
    if not body.text.strip() and not body.emoji:
        raise HTTPException(400, "text or emoji required")
    try:
        a = banner_gen.save_as_asset(db, body.text,
                                     body.model_dump(exclude={"text", "name"}),
                                     name=body.name,
                                     profile_id=new_profile_id(user, db))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(400, f"banner render failed: {str(e)[:200]}") from e
    return asset_view(a)


@router.delete("/api/app/assets/{aid}")
def asset_delete(aid: int, user: dict = Depends(editor), db: Session = Depends(get_db)):
    a = own(user, db.get(Asset, aid))
    Path(a.path).unlink(missing_ok=True)
    db.delete(a)
    db.commit()
    return {"ok": True}


# ------------------------------------------------------------------ statistics
def _csv_name(days: int, platform: str, end: str) -> str:
    return f"ClipFlow-{platform or 'all'}-{days}d-{end}.csv"


def _csv_download(db: Session, ident: str) -> Response:
    # Telegram's native download manager cannot set an initData header.
    # A link is bound to the issuing member, profile, date and platform.
    from datetime import datetime
    try:
        actor, profile, value, platform, lang, end = ident.split(".")
        days, current = int(value), int(profile)
    except ValueError:
        raise HTTPException(404, "unknown report") from None
    if platform == "all":
        platform = ""
    if not 1 <= days <= 90 or platform not in ("", "tiktok", "youtube") or lang not in ("ru", "en"):
        raise HTTPException(404, "unknown report")
    zone = core.tz(db)
    if datetime.fromtimestamp(now(), zone).date().isoformat() != end:
        raise HTTPException(409, "refresh report")
    allowed = auth.download_scope(db, f"stats:{current}:{zone.key}", actor, bind_profiles=True)
    if current and allowed is not None and current not in allowed:
        raise HTTPException(403, "access changed")
    data = stats.export_csv(db, days, [current] if current else allowed, platform, lang, allowed_profiles=allowed)
    name = _csv_name(days, platform, end)
    return Response(data, media_type="text/csv", headers={
        "Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "private, no-store",
        "Access-Control-Allow-Origin": "https://web.telegram.org"})


@router.get("/api/app/stats")
def stats_get(response: Response, days: int = Query(7, ge=1, le=90),
              platform: str = Query("", pattern="^(tiktok|youtube)?$"),
              user: dict = Depends(viewer), db: Session = Depends(get_db)):
    response.headers["Cache-Control"] = "private, no-store"
    current, allowed = user.get("_profile", 0), user.get("_allowed")
    data = stats.summary(db, days, auth.profile_filter(user), platform, allowed_profiles=allowed)
    end, lang = data["end"], core.lang(db)
    actor = auth.download_actor(f"stats:{current}:{data['timezone']}", int(user["id"]), allowed or [])
    ident = f"{actor}.{current}.{days}.{platform or 'all'}.{lang}.{end}"
    data["csv"] = {"name": _csv_name(days, platform, end), "url": sign("stats", ident, hours=1)}
    return data


@router.post("/api/app/stats/refresh")
async def stats_refresh(platform: str = Query("", pattern="^(tiktok|youtube)?$"), user: dict = Depends(editor)):
    def go():
        from .db import SessionLocal
        with SessionLocal() as s:
            return stats.refresh(s, limit=40, pause=0.5, profile_ids=auth.profile_filter(user), force=True,
                                 platform=platform, allowed_profiles=user.get("_allowed"))
    return {"updated": await asyncio.to_thread(go)}


@router.post("/api/app/report")
def report_now(user: dict = Depends(admin), db: Session = Depends(get_db)):
    from . import stats
    return {"sent": stats.daily_report(db, force=True)}


@router.post("/api/app/approve-all")
def approve_all(channel: int = Query(0, ge=0), user: dict = Depends(editor), db: Session = Depends(get_db)):
    q = scoped(select(Post.clip_id).join(Channel, Post.channel_id == Channel.id).where(
        Post.status == "approval"), Channel.profile_id, user).distinct()
    if channel:
        q = q.where(Post.channel_id == channel)
    n = 0
    for clip_id in db.scalars(q.order_by(Post.clip_id)).all():
        posts = pipeline.approve_clip(db, clip_id, allowed_profiles=user.get("_allowed"))
        if posts and not pipeline.awaiting_approval(db, clip_id):
            for chat, message in {(p.tg_chat, p.tg_message) for p in posts if p.tg_message}:
                tg.edit_markup(chat, message, None)
        n += len(posts)
    return {"approved": n}


# ------------------------------------------------------------------ history
@router.get("/api/app/events")
def events(level: str = "", channel: int = 0, before: int = 0, limit: int = Query(80, le=300),
           user: dict = Depends(viewer), db: Session = Depends(get_db)):
    q = select(Event).order_by(Event.id.desc()).limit(limit)
    ids = auth.profile_filter(user)
    if ids is not None:
        chans = select(Channel.id).where(Channel.profile_id.in_(ids))
        q = q.where(Event.channel_id.in_(chans)) if user.get("_allowed") is not None \
            else q.where((Event.channel_id == 0) | Event.channel_id.in_(chans))
    if level:
        q = q.where(Event.level.in_(level.split(",")))
    if channel:
        q = q.where(Event.channel_id == channel)
    if before:
        q = q.where(Event.id < before)
    return [{"id": e.id, "at": e.at, "level": e.level, "channel_id": e.channel_id, "post_id": e.post_id,
             "text": e.text} for e in db.scalars(q).all()]


# ------------------------------------------------------------------ settings
EDITABLE = ("timezone", "keep_days", "max_attempts", "lang", "notify_published", "report_hour",
            "tiktok_client_key", "tiktok_client_secret", "tiktok_pull")


@router.get("/api/app/settings")
def settings_get(user: dict = Depends(viewer), db: Session = Depends(get_db)):
    from . import subtitles
    gid = tg.group_id(db, user.get("_profile") or None)
    prof = db.get(Profile, user["_profile"]) if user.get("_profile") else None
    group = {"id": gid, "title": "", "own": bool(prof and prof.group_id), "profile": prof.name if prof else ""}
    if gid:
        res = tg.call("getChat", {"chat_id": gid}, timeout=8)
        group["title"] = (res.get("result") or {}).get("title", "") if res.get("ok") else ""
    secret = core.get(db, "tiktok_client_secret")
    return {
        "values": {k: core.get(db, k) for k in EDITABLE if k != "tiktok_client_secret"},
        "tiktok_secret_set": bool(secret), "group": group,
        "owners": sorted(env.owner_ids), "public_url": env.public_url,
        "tunnel": bool(env.tunnel_metrics_url), "tz_env": env.timezone,
        "download_cookies": (env.data_dir / "download_cookies.txt").exists(),
        "download_proxy": bool(env.download_proxy),
        "tools": {"ffmpeg": shutil.which("ffmpeg") is not None, "ytdlp": sources.ytdlp_version(),
                  "playwright": _has("playwright"), **subtitles.available()},
        "disk_free_mb": pipeline.free_space_mb(), "version": updates.version(),
        "redirect_uri": f"{env.public_url}/api/tiktok/callback",
        "jobs": {k: v for k, v in sorted(jobs.STATE.items())},
    }


class SettingsIn(BaseModel):
    values: dict = Field(default_factory=dict)


@router.put("/api/app/settings")
def settings_put(body: SettingsIn, user: dict = Depends(admin), db: Session = Depends(get_db)):
    if body.values.get("tiktok_pull") == "1" and (not env.https or env.tunnel_metrics_url):
        raise HTTPException(400, "TikTok URL transfer needs a stable verified HTTPS domain")
    for k, v in body.values.items():
        if k not in EDITABLE:
            continue
        v = str(v if v is not None else "").strip()[:500]
        if k == "timezone" and v:
            from zoneinfo import ZoneInfo
            try:
                ZoneInfo(v)
            except Exception:  # noqa: BLE001
                raise HTTPException(400, "unknown time zone, e.g. Europe/Moscow")
        if k == "report_hour" and not re.fullmatch(r"-1|\d{1,2}", v or "x"):
            raise HTTPException(400, "report hour: 0–23, or -1 for none")
        if k in ("keep_days", "max_attempts") and not v.isdigit():
            raise HTTPException(400, f"{k}: a number")
        if k == "tiktok_client_secret" and not v:
            continue                          # empty = keep the stored one
        core.put(db, k, v)
    return settings_get(user, db)


@router.post("/api/app/settings/download-cookies")
def download_cookies(body: CookiesIn, user: dict = Depends(admin)):
    text = body.text.strip()
    path = env.data_dir / "download_cookies.txt"
    if not text:
        path.unlink(missing_ok=True)
        return {"ok": True, "set": False}
    try:
        cookies = browser.parse_cookies(text)
    except browser.BrowserError as e:
        raise HTTPException(400, str(e))
    lines = ["# Netscape HTTP Cookie File"]
    for c in cookies:
        exp = int(c["expires"]) if c["expires"] and c["expires"] > 0 else 0
        dom = c["domain"]
        lines.append("\t".join([dom, "TRUE" if dom.startswith(".") else "FALSE", c["path"],
                                "TRUE" if c["secure"] else "FALSE", str(exp), c["name"], c["value"]]))
    path.write_text("\n".join(lines) + "\n")
    path.chmod(0o600)
    return {"ok": True, "set": True}


@router.post("/api/app/ytdlp/update")
async def ytdlp_update(user: dict = Depends(admin), db: Session = Depends(get_db)):
    try:
        version = await asyncio.to_thread(sources.update_ytdlp)
    except sources.SourceError as e:
        raise HTTPException(400, str(e))
    core.event(db, f"yt-dlp updated to {version} — takes effect after a restart", "ok")
    return {"version": version}


@router.get("/api/app/group")
def group_overview(user: dict = Depends(viewer), db: Session = Depends(get_db)):
    selected = user.get("_profile") or 0
    allowed = scoped(select(Profile).order_by(Profile.sort, Profile.id), Profile.id, user)
    visible = db.scalars(allowed).all()
    common = tg.group_id(db)
    groups = {}
    for prof in visible:
        gid = prof.group_id or common
        if not gid:
            continue
        if gid not in groups:
            groups[gid] = {"id": gid, "title": core.get(db, f"group_title:{gid}"),
                           "url": tg.topic_link(gid), "profiles": [], "topics": [], "tools": [],
                           "disconnectable": (bool(prof.group_id) if selected else gid == common)}
        group = groups[gid]
        group["profiles"].append(prof.name)
        errors, logs = tg.group_threads(db, prof.id)
        for kind, thread in (("errors", errors), ("logs", logs)):
            if thread and not any(t["thread"] == thread for t in group["tools"]):
                group["tools"].append({"kind": kind, "thread": thread,
                                       "url": tg.topic_link(gid, thread)})
    q = scoped(select(Channel).order_by(Channel.name, Channel.id), Channel.profile_id, user)
    for ch in db.scalars(q):
        gid = tg.group_id(db, ch.profile_id)
        if gid in groups:
            groups[gid]["topics"].append({"name": tg.topic_name(db, ch), "ready": bool(ch.topic_id),
                                          "url": tg.topic_link(gid, ch.topic_id)})
    active = next(iter(groups.values()), None) if len(groups) == 1 else None
    if active and not active["title"]:
        result = tg.call("getChat", {"chat_id": active["id"]}, timeout=5)
        if result.get("ok"):
            active["title"] = (result.get("result") or {}).get("title", "")
            if active["title"]:
                core.put(db, f"group_title:{active['id']}", active["title"])
    return {"groups": list(groups.values()), "bot": tg.username()}


@router.post("/api/app/group/disconnect")
def group_disconnect(user: dict = Depends(owner), db: Session = Depends(get_db)):
    prof = db.get(Profile, user["_profile"]) if user.get("_profile") else None
    if prof is not None and prof.group_id:
        prof.group_id, prof.errors_topic, prof.logs_topic = 0, 0, 0
        chans = db.scalars(select(Channel).where(Channel.profile_id == prof.id)).all()
    elif prof is not None:
        raise HTTPException(400, "switch to All profiles to disconnect the common group")
    else:
        core.put(db, "group_id", "0")
        core.put(db, "errors_topic", "0")
        core.put(db, "logs_topic", "0")
        own_ids = {p.id for p in db.scalars(select(Profile).where(Profile.group_id != 0)).all()}
        chans = [c for c in db.scalars(select(Channel)).all() if c.profile_id not in own_ids]
    for c in chans:
        c.topic_id = 0
    db.commit()
    return {"ok": True}



# ------------------------------------------------------------------ profiles
class ProfileIn(BaseModel):
    name: str = Field(default="", max_length=80)
    color: str = Field(default="", max_length=9)
    hashtags: str = Field(default="", max_length=500)


@router.get("/api/app/profiles")
def profiles_list(user: dict = Depends(viewer), db: Session = Depends(get_db)):
    q = select(Profile).order_by(Profile.sort, Profile.id)
    allowed = user.get("_allowed")
    if allowed is not None:
        q = q.where(Profile.id.in_(allowed))
    return [profiles.view(db, p) for p in db.scalars(q).all()]


@router.post("/api/app/profiles")
def profile_create(body: ProfileIn, user: dict = Depends(admin), db: Session = Depends(get_db)):
    n = profiles.count(db)
    p = Profile(name=body.name.strip() or f"Профиль {n + 1}",
                color=body.color if re.fullmatch(r"#[0-9a-fA-F]{6}", body.color or "")
                else profiles.COLORS[n % len(profiles.COLORS)], hashtags=body.hashtags.strip(), sort=n)
    db.add(p)
    db.commit()
    db.add(Preset(name="Основной", settings=montage.merged({}), profile_id=p.id))
    db.commit()
    core.event(db, f"Profile «{p.name}» created", "ok")
    return profiles.view(db, p)


@router.put("/api/app/profiles/{pid}")
def profile_update(pid: int, body: ProfileIn, user: dict = Depends(admin), db: Session = Depends(get_db)):
    p = db.get(Profile, pid) or _404()
    if user.get("_allowed") is not None and pid not in user["_allowed"]:
        _404()
    renamed = p.name != body.name.strip() and body.name.strip()
    p.name = body.name.strip() or p.name
    if re.fullmatch(r"#[0-9a-fA-F]{6}", body.color or ""):
        p.color = body.color
    p.hashtags = body.hashtags.strip()
    db.commit()
    if renamed:
        for c in db.scalars(select(Channel).where(Channel.profile_id == pid)).all():
            tg.rename_topic(db, c)
    return profiles.view(db, p)


@router.delete("/api/app/profiles/{pid}")
def profile_delete(pid: int, user: dict = Depends(owner), db: Session = Depends(get_db)):
    p = db.get(Profile, pid) or _404()
    if profiles.count(db) < 2:
        raise HTTPException(400, "the last profile stays")
    busy = (db.scalar(select(func.count(Channel.id)).where(Channel.profile_id == pid)) or 0) + \
        (db.scalar(select(func.count(Account.id)).where(Account.profile_id == pid)) or 0)
    if busy:
        raise HTTPException(400, "delete or move its channels and accounts first")
    for model in (Preset, Asset):
        for row in db.scalars(select(model).where(model.profile_id == pid)).all():
            db.delete(row)
    core.event(db, f"Profile «{p.name}» deleted", "warn")
    db.delete(p)
    db.commit()
    return {"ok": True}


class MoveIn(BaseModel):
    profile_id: int


@router.post("/api/app/{kind}/{oid}/move")
def move_to_profile(kind: str, oid: int, body: MoveIn, user: dict = Depends(admin),
                    db: Session = Depends(get_db)):
    """Move a channel, an account, a preset or a file to another profile."""
    model = {"channels": Channel, "accounts": Account, "presets": Preset, "assets": Asset}.get(kind)
    if model is None or db.get(Profile, body.profile_id) is None:
        _404()
    obj = own(user, db.get(model, oid))
    if user.get("_allowed") is not None and body.profile_id not in user["_allowed"]:
        _404()
    obj.profile_id = body.profile_id
    if model is Channel:
        old_topic = obj.topic_id
        obj.topic_id = 0
        db.commit()
        if old_topic:
            tg.ensure_topic(db, obj)
    db.commit()
    return {"ok": True}


# team
class MemberIn(BaseModel):
    tg_id: int
    name: str = Field(default="", max_length=120)
    role: str = "editor"
    profiles: list[int] = Field(default_factory=list)


@router.get("/api/app/team")
def team(user: dict = Depends(viewer), db: Session = Depends(get_db)):
    return [{"tg_id": m.tg_id, "name": m.name, "role": m.role, "profiles": m.profiles or []}
            for m in db.scalars(select(Member).order_by(Member.created_at)).all()]


@router.post("/api/app/team")
def team_add(body: MemberIn, user: dict = Depends(owner), db: Session = Depends(get_db)):
    if body.role not in ("admin", "editor", "viewer"):
        raise HTTPException(400, "role: admin, editor or viewer")
    if body.tg_id in env.owner_ids:
        raise HTTPException(400, "this is an owner already")
    m = db.get(Member, body.tg_id) or Member(tg_id=body.tg_id)
    m.name, m.role = body.name.strip(), body.role
    m.profiles = [i for i in dict.fromkeys(body.profiles) if db.get(Profile, i)]
    db.merge(m)
    db.commit()
    core.event(db, f"Team: {body.tg_id} is {body.role}", "ok")
    return team(user, db)


@router.delete("/api/app/team/{tg_id}")
def team_remove(tg_id: int, user: dict = Depends(owner), db: Session = Depends(get_db)):
    m = db.get(Member, tg_id)
    if m:
        db.delete(m)
        db.commit()
    return team(user, db)


# updates
@router.get("/api/app/updates")
def updates_get(user: dict = Depends(viewer), db: Session = Depends(get_db)):
    return updates.view(db)


@router.post("/api/app/updates/check")
async def updates_check(user: dict = Depends(admin)):
    def go():
        from .db import SessionLocal
        with SessionLocal() as s:
            return updates.check(s, tell=False)
    return await asyncio.to_thread(go)


@router.post("/api/app/updates/run")
def updates_run(user: dict = Depends(owner), db: Session = Depends(get_db)):
    try:
        return updates.request(db, str(user.get("first_name") or user["id"]))
    except ValueError as e:
        raise HTTPException(400, str(e))


# ------------------------------------------------------------------ helpers
def _404():
    raise HTTPException(404, "not found")


def _has(module: str) -> bool:
    try:
        __import__(module)
        return True
    except ImportError:
        return False


async def _save_upload(file: UploadFile, dest: Path, max_mb: int, *, digest=None) -> None:
    size = 0
    complete = False
    try:
        with dest.open("wb") as output:
            while chunk := await file.read(1024 * 1024):
                size += len(chunk)
                if size > max_mb * 1024 * 1024:
                    raise HTTPException(413, f"bigger than {max_mb} MB")
                await asyncio.to_thread(output.write, chunk)
                if digest is not None:
                    digest.update(chunk)
        complete = True
    finally:
        if not complete:
            dest.unlink(missing_ok=True)
