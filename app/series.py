"""Preview and confirm a set of ordinary posts without partially changing the queue."""
from __future__ import annotations

import hashlib
import hmac
import json
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Annotated, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session, contains_eager, lazyload

from . import auth, core, direct, pipeline, planner, safety, scheduler, tg
from .config import settings as env
from .db import lock_schedule
from .models import Account, Channel, ChannelCheck, ChannelTarget, Clip, Event, Item, Post, now

MAX_POSTS = 25
BOOKED = ("scheduled", "publishing", *pipeline.SENT_STATUSES)


class Plan(BaseModel):
    ids: list[Annotated[int, Field(gt=0, le=2147483647)]] = Field(min_length=1, max_length=MAX_POSTS)
    status: Literal["approval", "scheduled"]
    local_time: str = Field(min_length=16, max_length=16)
    zone: str = Field(max_length=100)
    device_zone: str = Field(default="", max_length=100)
    gap: int = Field(ge=1, le=10080)
    confirm: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")


def conflict(reason: str, pid: int = 0):
    raise HTTPException(409, {"reason": reason, "post_id": pid})


def _selection(db: Session, user: dict, plan: Plan):
    """On confirmation, lock in stable order before reading the reservations."""
    if len(set(plan.ids)) != len(plan.ids):
        raise HTTPException(422, "Duplicate post ID")
    if plan.confirm:
        lock_schedule(db)
    q = (select(Post, Channel).select_from(Post)
         .join(Channel, Post.channel_id == Channel.id)
         .join(Account, Account.id == Post.account_id)
         .join(ChannelTarget, and_(ChannelTarget.channel_id == Channel.id,
                                   ChannelTarget.account_id == Account.id))
         .join(Clip, Clip.id == Post.clip_id)
         .join(Item, and_(Item.id == Clip.item_id, Item.channel_id == Channel.id))
         .options(contains_eager(Post.account), contains_eager(Post.clip).contains_eager(Clip.item),
                  lazyload(Channel.targets))
         .where(Post.id.in_(plan.ids)).order_by(Account.id, Channel.id, Post.id))
    scope = auth.profile_filter(user)
    if scope is not None:
        q = q.where(Channel.profile_id.in_(scope))
    if user.get("_allowed") is not None:
        q = q.where(Account.profile_id.in_(user["_allowed"]))
    if plan.confirm:
        q = q.with_for_update(of=(Account, Channel, ChannelTarget, Post), key_share=True)
    by_id = {p.id: (p, ch) for p, ch in db.execute(q)}
    if len(by_id) != len(plan.ids):
        raise HTTPException(404, "Post or destination unavailable")
    for pid in plan.ids:
        p, _ = by_id[pid]
        if p.status != plan.status or pipeline.post_needs_review(p) or p.tiktok_publish_id:
            conflict("changed", pid)
        if direct.enabled(p.account):
            conflict("direct", pid)
    # Keep queue order, except that parts of one source must stay in sequence.
    groups = defaultdict(list)
    for p, _ in by_id.values():
        groups[p.account_id, p.clip.item_id].append(p)
    for group in groups.values():
        group.sort(key=lambda p: (p.clip.part, p.id), reverse=True)
    ordered = []
    for pid in plan.ids:
        p, _ = by_id[pid]
        ordered.append(by_id[groups[p.account_id, p.clip.item_id].pop().id])
    return ordered


def _bookings(db: Session, rows, stamp: int):
    """Bound reads by tables, not by the number of selected posts or parts."""
    accounts = {p.account_id: p.account for p, _ in rows}
    gap = max(scheduler.normalized(ch.schedule)["gap"] for _, ch in rows)
    cutoff = stamp - max(2 * 86400, 60 * gap)
    times = defaultdict(list)
    parts = defaultdict(list)
    peers = defaultdict(list)
    addresses = {safety.address_of(a) for a in accounts.values() if a.method == "web"}
    web = {}
    if addresses:
        for a in db.scalars(select(Account).where(Account.method == "web")):
            address = safety.address_of(a)
            if address in addresses:
                web[a.id] = address
    selected = [p.id for p, _ in rows]
    sources = {p.clip.item_id for p, _ in rows}
    recent = or_(Post.scheduled_at >= cutoff, Post.published_at >= cutoff, Post.tiktok_sent_at >= cutoff)
    q = (select(Post.account_id, Post.status, Post.scheduled_at, Post.published_at,
                Post.tiktok_sent_at, Clip.item_id, Clip.part)
         .join(Clip, Clip.id == Post.clip_id)
         .where(Post.id.not_in(selected), or_(
             and_(Post.account_id.in_(list(accounts)), or_(
                 and_(Post.status.in_(BOOKED), recent),
                 and_(Clip.item_id.in_(sources), Post.status != "skipped"))),
             and_(Post.account_id.in_(list(web)), Post.status.in_(("publishing", "scheduled")),
                  Post.scheduled_at >= stamp - safety.SAME_ADDRESS_GAP))))
    for aid, state, scheduled, published, sent, iid, part in db.execute(q):
        at = sent or published or scheduled
        if aid in accounts:
            if state in BOOKED and at >= cutoff:
                times[aid].append(at)
            if iid in sources:
                parts[aid, iid].append((part, state, at))
        if aid in web and state in ("publishing", "scheduled") and scheduled:
            peers[web[aid]].append((aid, scheduled))
    for aid, sent in db.execute(select(ChannelCheck.account_id, ChannelCheck.sent_at).where(
            ChannelCheck.account_id.in_(list(accounts)), ChannelCheck.sent_at > 0, ChannelCheck.sent_at >= cutoff)):
        times[aid].append(sent)
    return times, parts, peers


def _propose(db: Session, rows, plan: Plan, tz: ZoneInfo, start: int, stamp: int):
    times, parts, peers = _bookings(db, rows, stamp)
    last = {}
    result, revisions = [], []
    for p, ch in rows:
        clip, account, aid = p.clip, p.account, p.account_id
        try:
            file = Path(clip.path)
            if not file.is_file() or not (media := file.stat()).st_size:
                conflict("missing", p.id)
        except OSError:
            conflict("missing", p.id)
        sched = pipeline.account_schedule(ch, account)
        sched["jitter"] = 0
        delay = scheduler.normalized(sched)["delay"] * 60
        after = max(start, stamp + 60, account.cooldown_until, last.get(aid, 0) + plan.gap * 60)
        if delay and clip.item.published_at:
            after = max(after, clip.item.published_at + delay)
        bounds = parts[aid, clip.item_id]
        for part, state, at in bounds:
            if part < clip.part:
                if state not in BOOKED or not at:
                    conflict("previous", p.id)
                after = max(after, at + 60)
        neighbours = peers[safety.address_of(account)] if account.method == "web" else []
        slot = scheduler.next_slot(sched, times[aid], after, tz, strict=True,
                                   others=[at for other, at in neighbours if other != aid],
                                   others_gap=safety.SAME_ADDRESS_GAP, rolling_cap=pipeline.rolling_cap(account))
        if not slot or slot >= start + 60 * 86400:
            conflict("full", p.id)
        if any(part > clip.part and state in BOOKED and at <= slot for part, state, at in bounds):
            conflict("following", p.id)
        last[aid] = slot
        times[aid].append(slot)
        neighbours.append((aid, slot))
        result.append({"id": p.id, "title": clip.item.title, "part": clip.part, "parts": clip.parts,
                       "channel": ch.name, "account": pipeline._account_label(account),
                       "caption": p.caption, "heading": p.youtube_heading,
                       "inbox": account.method == "api", "wait": planner.wait_reason(ch.enabled, account, False),
                       "visibility": (ch.options or {}).get("visibility", "public") if account.platform == "youtube" else "",
                       "old": p.scheduled_at if p.status == "scheduled" else 0, "at": slot})
        # Keep private settings out of API output. Bind the review to the file,
        # destination identity and the schedule, even if the next slot is unchanged.
        revisions.append([p.clip_id, p.channel_id, aid, ch.profile_id, account.profile_id, account.method,
                          account.platform, (account.api or {}).get("open_id"), ch.options, ch.schedule,
                          (account.options or {}).get("per_day"), account.cooldown_until, pipeline.rolling_cap(account),
                          p.attempts, p.error, p.immediate_until, media.st_size, media.st_mtime_ns])
    return result, revisions


def _clear_prompts(db: Session, prompts) -> None:
    # Network errors after the transaction must never invite a second booking.
    for clip_id, chat, message in prompts:
        try:
            if not pipeline.awaiting_approval(db, clip_id):
                tg.edit_markup(chat, message, None)
        except Exception:
            db.rollback()
            core.log.exception("Cleaning approval prompt for clip %s", clip_id)


def arrange(db: Session, user: dict, plan: Plan) -> dict:
    rows = _selection(db, user, plan)
    tz, stamp = core.tz(db), now()
    if plan.zone != tz.key:
        conflict("zone")
    try:
        start = planner.local_timestamp(plan.local_time, ZoneInfo(plan.device_zone) if plan.device_zone else tz)
    except (ValueError, ZoneInfoNotFoundError):
        conflict("clock")
    if not stamp < start <= stamp + 90 * 86400:
        conflict("range")
    result, revisions = _propose(db, rows, plan, tz, start, stamp)
    paused = core.get(db, "paused") == "1"
    payload = json.dumps([user["id"], user.get("_profile"), plan.model_dump(exclude={"confirm"}),
                          paused, result, revisions], sort_keys=True, separators=(",", ":"))
    proof = hmac.new(env.secret_key.encode(), payload.encode(), hashlib.sha256).hexdigest()
    response = {"rows": result, "zone": tz.key, "paused": paused, "saved": False}
    if not plan.confirm:
        return {**response, "confirm": proof}
    if not hmac.compare_digest(proof, plan.confirm):
        conflict("changed")
    prompts = set()
    for (p, ch), row in zip(rows, result, strict=True):
        if p.status == "scheduled" and p.scheduled_at == row["at"] and not p.immediate_until:
            continue
        if p.status == "approval":
            p.error = ""
            if p.tg_message:
                prompts.add((p.clip_id, p.tg_chat, p.tg_message))
        p.scheduled_at, p.status, p.immediate_until = row["at"], "scheduled", 0
        when = datetime.fromtimestamp(row["at"], tz).strftime("%d.%m %H:%M")
        db.add(Event(text=f"Post #{p.id} scheduled in batch for {when}",
                     channel_id=ch.id, post_id=p.id, level="info", at=stamp))
    db.commit()
    _clear_prompts(db, prompts)
    return {**response, "saved": True}
