"""Private, short-lived video edits. No post is created or modified here."""
from __future__ import annotations

import re
import secrets
import shutil
from pathlib import Path
from typing import Literal

from fastapi import HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from . import auth, core, cut, montage
from .config import settings as env
from .db import lock_schedule
from .models import Channel, Clip, ClipExport, Item, Member, now

LIFETIME = 24 * 3600
ACTIVE = ("queued", "rendering")
KINDS = {"cutplay": "video.mp4", "cutvideo": "video.mp4", "cutcover": "cover.jpg"}


class Edit(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    start_ms: int = Field(ge=0, le=2_147_483_647)
    end_ms: int = Field(gt=0, le=2_147_483_647)
    cover_ms: int = Field(ge=0, le=2_147_483_647)
    layout: Literal["keep", "fill", "blur"]
    focus: int = Field(ge=0, le=100)
    mute: bool
    stamp: str = Field(min_length=1, max_length=128)


def _root() -> Path:
    return env.data_dir / "media" / "cuts"


def _folder(job_id: str) -> Path:
    if not re.fullmatch("[a-f0-9]{32}", job_id):
        raise HTTPException(404, "missing")
    return _root() / job_id


def _stamp(path: str) -> str:
    file = Path(path)
    try:
        s = file.stat()
        if file.is_file() and s.st_size:
            return f"{s.st_size:x}-{s.st_mtime_ns:x}-{s.st_ino:x}"
    except OSError:
        pass
    return ""


def _access(db: Session, uid: int, profile_id: int | None) -> bool:
    if uid in env.owner_ids:
        return True
    member = db.get(Member, uid)
    return bool(member and auth.allowed(member.role, "editor")
                and (not member.profiles or profile_id in member.profiles))


def _query(user=None):
    query = (select(ClipExport, Item.title, Channel.profile_id)
             .join(Clip, Clip.id == ClipExport.clip_id).join(Item, Item.id == Clip.item_id)
             .join(Channel, Channel.id == Item.channel_id).where(ClipExport.expires_at > now()))
    if user is not None:
        query = query.where(ClipExport.editor_id == int(user["id"]))
        scope = auth.profile_filter(user)
        if scope is not None:
            query = query.where(Channel.profile_id.in_(scope))
    return query


def _clip(db: Session, user: dict, cid: int, lock: bool = False):
    if lock and db.get_bind().dialect.name == "sqlite":
        lock_schedule(db)  # BEGIN IMMEDIATE before looking for a matching request.
    q = (select(Clip, Item.title).join(Item, Item.id == Clip.item_id)
         .join(Channel, Channel.id == Item.channel_id).where(Clip.id == cid))
    scope = auth.profile_filter(user)
    if scope is not None:
        q = q.where(Channel.profile_id.in_(scope))
    if lock:
        q = q.with_for_update(of=Clip)
    row = db.execute(q).one_or_none()
    if not row:
        raise HTTPException(404, "missing")
    clip, title = row
    stamp = _stamp(clip.path)
    if not stamp:
        raise HTTPException(410, "missing")
    return clip, title, stamp


def source(db: Session, user: dict, cid: int) -> dict:
    from .api import sign
    clip, title, stamp = _clip(db, user, cid)
    return {"id": cid, "title": title, "part": clip.part, "parts": clip.parts,
            "stamp": stamp, "duration_ms": round(clip.duration * 1000), "fps": montage.FPS,
            "min_ms": cut.MIN_MS, "max_ms": cut.MAX_MS, "video": sign("clip", str(cid), hours=1),
            "thumb": sign("thumb", str(cid), hours=1) if _stamp(clip.thumb) else ""}


def _name(job: ClipExport, kind: str) -> str:
    suffix = "-cover.jpg" if kind == "cutcover" else ".mp4"
    return f"ClipFlow-{job.clip_id}-{job.id[:8]}{suffix}"


def _view(job: ClipExport, title: str) -> dict:
    from .api import sign
    v = {"id": job.id, "clip_id": job.clip_id, "title": title, "settings": job.settings,
         "status": job.status, "error": job.error, "created_at": job.created_at,
         "expires_at": job.expires_at, "info": job.info, "files": []}
    if job.status == "ready":
        for kind, key in (("cutvideo", "export"), ("cutcover", "cover")):
            path = _folder(job.id) / KINDS[kind]
            try:
                size = path.stat().st_size
            except OSError:
                size = 0
            if not size:
                return {**v, "status": "failed", "error": "missing", "files": []}
            v["files"].append({"kind": key, "name": _name(job, kind), "size": size,
                               "url": sign(kind, job.id, hours=1)})
        v["video"] = sign("cutplay", job.id, hours=1)
    return v


def submit(db: Session, user: dict, cid: int, body: Edit) -> dict:
    clip, title, stamp = _clip(db, user, cid, lock=True)
    if stamp != body.stamp:
        raise HTTPException(409, "changed")
    length = body.end_ms - body.start_ms
    total = round(clip.duration * 1000)
    if (not 0 < length <= cut.MAX_MS or (total and body.end_ms > total + cut.END_TOLERANCE_MS)
            or (total and min(body.end_ms, total) - body.start_ms < min(cut.MIN_MS, total))
            or (not total and length < cut.MIN_MS)):
        raise HTTPException(422, "range")
    if not body.start_ms <= body.cover_ms <= body.end_ms:
        raise HTTPException(422, "cover")
    settings = body.model_dump(exclude={"stamp"})
    if body.layout != "fill":
        settings["focus"] = 50
    current = db.scalars(select(ClipExport).where(
        ClipExport.clip_id == cid, ClipExport.editor_id == int(user["id"]),
        ClipExport.expires_at > now(), ClipExport.status != "failed").order_by(ClipExport.created_at.desc()))
    active = 0
    for old in current:
        active += old.status in ACTIVE
        if old.settings == settings and old.source_stamp == stamp:
            view = _view(old, title)
            if view["status"] != "failed":
                return view
    if active >= 3:
        raise HTTPException(429, "busy")
    job = ClipExport(id=secrets.token_hex(16), clip_id=cid, editor_id=int(user["id"]),
                     settings=settings, source_stamp=stamp, expires_at=now() + LIFETIME)
    db.add(job)
    db.commit()
    return _view(job, title)


def recent(db: Session, user: dict, offset: int, clip_id: int) -> dict:
    q = _query(user)
    if clip_id:
        q = q.where(ClipExport.clip_id == clip_id)
    rows = db.execute(q.order_by(ClipExport.created_at.desc(), ClipExport.id.desc()).offset(offset).limit(11)).all()
    return {"rows": [_view(job, title) for job, title, _ in rows[:10]], "more": len(rows) > 10}


def _mine(db: Session, user: dict, jid: str):
    row = db.execute(_query(user).where(ClipExport.id == jid)).one_or_none()
    if not row:
        raise HTTPException(404, "missing")
    return row


def detail(db: Session, user: dict, jid: str) -> dict:
    job, title, _ = _mine(db, user, jid)
    return _view(job, title)


def remove(db: Session, user: dict, jid: str) -> dict:
    job, _, _ = _mine(db, user, jid)
    # Do not unlink underneath FFmpeg. An active render will discard its
    # folder when the final compare-and-set sees the deleted row.
    db.execute(delete(ClipExport).where(ClipExport.id == jid))
    db.commit()
    if job.status != "rendering":
        shutil.rmtree(_folder(jid), ignore_errors=True)
    return {"ok": True}


def download(db: Session, kind: str, jid: str):
    path = _folder(jid) / KINDS[kind]
    row = db.execute(_query().where(ClipExport.id == jid, ClipExport.status == "ready")).one_or_none()
    if not row or not _access(db, row[0].editor_id, row[2]) or not path.is_file():
        raise HTTPException(404, "missing")
    name = _name(row[0], kind) if kind != "cutplay" else None
    db.rollback()
    return FileResponse(path, filename=name, media_type="image/jpeg" if kind == "cutcover" else "video/mp4",
                        headers={"Cache-Control": "private, no-store",
                                 "Access-Control-Allow-Origin": "https://web.telegram.org"})


def run_one(db: Session) -> None:
    jid = db.scalar(select(ClipExport.id).where(ClipExport.status == "queued", ClipExport.expires_at > now())
                    .order_by(ClipExport.created_at, ClipExport.id).limit(1))
    if not jid:
        return
    claimed = db.execute(update(ClipExport).where(
        ClipExport.id == jid, ClipExport.status == "queued").values(status="rendering"))
    if claimed.rowcount != 1:
        db.rollback()
        return
    folder = _folder(jid)
    keep = False
    try:
        db.commit()
        row = db.execute(_query().where(ClipExport.id == jid)).one_or_none()
        if not row:
            return
        job, _, profile_id = row
        clip = db.get(Clip, job.clip_id)
        src = Path(clip.path) if clip else None
        options = dict(job.settings)
        error, info = "", {}
        if not _access(db, job.editor_id, profile_id):
            error = "access"
        elif not src or _stamp(str(src)) != job.source_stamp:
            error = "missing"
        # A render may take minutes. Do not hold locks or a connection.
        db.rollback()
        if not error:
            try:
                # A process restart may leave both partial and complete outputs.
                if folder.exists():
                    shutil.rmtree(folder)
                folder.mkdir(parents=True)
                result = cut.render(src, folder, **options)
                info = {k: result[k] for k in ("width", "height", "duration")}
                if not all(_stamp(str(folder / f)) for f in ("video.mp4", "cover.jpg")):
                    error = "render"
            except cut.CutError as exc:
                error = exc.code
            except OSError:
                error = "storage"
            except Exception:
                core.log.exception("Clip export %s failed", jid)
                error = "render"
        finished = db.execute(update(ClipExport).where(
            ClipExport.id == jid, ClipExport.status == "rendering").values(
                status="failed" if error else "ready", error=error, info=info, expires_at=now() + LIFETIME))
        db.commit()
        keep = not error and finished.rowcount == 1
    except Exception:
        db.rollback()
        # Resolve a lost COMMIT reply before deciding whether files are orphaned.
        state = db.scalar(select(ClipExport.status).where(ClipExport.id == jid))
        keep = state == "ready"
        if state == "rendering":
            db.execute(update(ClipExport).where(ClipExport.id == jid, ClipExport.status == "rendering")
                       .values(status="failed", error="render"))
            db.commit()
        raise
    finally:
        if not keep:
            shutil.rmtree(folder, ignore_errors=True)


def recover(db: Session) -> None:
    db.execute(update(ClipExport).where(ClipExport.status == "rendering").values(status="queued"))
    db.commit()


def cleanup(db: Session) -> None:
    ts = now()
    db.execute(delete(ClipExport).where(ClipExport.expires_at <= ts))
    db.commit()
    if not _root().is_dir():
        return
    folders = {p.name: p for p in _root().iterdir() if p.is_dir() and re.fullmatch("[a-f0-9]{32}", p.name)}
    if not folders:
        return
    active = set(db.scalars(select(ClipExport.id)))
    db.rollback()
    for jid, path in folders.items():
        if jid not in active:
            shutil.rmtree(path, ignore_errors=True)
