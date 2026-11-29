"""
The Telegram webhook: /start, files sent to the bot, the group set-up and
the buttons under clips waiting for approval.
"""

from __future__ import annotations

import html
import re
import secrets
import threading
import time
from pathlib import Path

from fastapi import APIRouter, BackgroundTasks, Header, HTTPException, Request
from sqlalchemy import select

from . import auth, core, pipeline, tg
from .config import settings as env
from .db import SessionLocal
from . import profiles
from .models import Account, Channel, Clip, Post, Profile

router = APIRouter()
E = html.escape

_pending_files: dict[str, dict] = {}          # token -> file waiting for a channel
_edit_prompts: dict[tuple[int, int], int] = {}  # (chat, prompt message) -> clip id
_lock = threading.Lock()
PENDING_TTL = 3600


@router.post("/api/bot/webhook")
async def webhook(request: Request, background: BackgroundTasks,
                  x_telegram_bot_api_secret_token: str = Header(default="")):
    if x_telegram_bot_api_secret_token != tg.webhook_secret():
        raise HTTPException(403, "bad secret")
    try:
        update = await request.json()
    except ValueError:
        return {"ok": True}
    background.add_task(handle, update)
    return {"ok": True}


def handle(update: dict) -> None:
    try:
        if "callback_query" in update:
            on_callback(update["callback_query"])
        elif "message" in update:
            on_message(update["message"])
        elif "my_chat_member" in update:
            on_member(update["my_chat_member"])
    except Exception:  # noqa: BLE001 — one bad update must not break the next
        core.log.exception("update failed")


# ------------------------------------------------------------------ messages
def _lang() -> str:
    with SessionLocal() as db:
        return core.lang(db)


def _command(msg: dict) -> str:
    text = (msg.get("text") or "").strip()
    if not text.startswith("/"):
        return ""
    cmd = text.split()[0][1:]
    if "@" in cmd:
        cmd, _, who = cmd.partition("@")
        if who and tg.username() and who.lower() != tg.username().lower():
            return ""
    return cmd.lower()


def on_message(msg: dict) -> None:
    chat = msg.get("chat") or {}
    user = msg.get("from") or {}
    uid = int(user.get("id") or 0)
    role = auth.role_of(uid) if uid else ""
    lang = _lang()
    cmd = _command(msg)

    reply = msg.get("reply_to_message") or {}
    if reply and (chat.get("id"), reply.get("message_id")) in _edit_prompts:
        on_caption_reply(msg, role, lang)
        return

    if chat.get("type") in ("group", "supergroup"):
        # Commands in the forum group — anyone whose Telegram ID has a role.
        # Setup takes the group over; the rest manage it from inside.
        if cmd == "setup":
            setup_group(msg, role, lang)
            return
        if not role:
            return
        if cmd == "status":
            tg.send(chat["id"], status_text(lang),
                    thread=msg.get("message_thread_id", 0))
            return
        if cmd in ("pause", "resume") and auth.allowed(role, "editor"):
            with SessionLocal() as db:
                core.put(db, "paused", "1" if cmd == "pause" else "0")
                core.event(db, ("Paused" if cmd == "pause" else "Resumed")
                           + f" from the group by {uid}", "warn")
            tg.send(chat["id"], core.t(lang, "paused_on" if cmd == "pause" else "paused_off"),
                    thread=msg.get("message_thread_id", 0))
            return
        if cmd == "list":
            on_group_list(chat["id"], msg.get("message_thread_id", 0))
            return
        if cmd == "stats":
            on_group_stats(chat["id"], msg.get("message_thread_id", 0))
            return
        if cmd == "login" and auth.allowed(role, "admin"):
            on_group_login(msg, chat["id"], msg.get("message_thread_id", 0), lang)
            return
        if cmd == "resumeacc" and auth.allowed(role, "admin"):
            on_group_resume_acc(msg, chat["id"], msg.get("message_thread_id", 0))
            return
        if cmd == "help":
            tg.send(chat["id"], core.t(lang, "group_help"),
                    thread=msg.get("message_thread_id", 0))
            return
        url = re.search(r"https?://(?:www\.|m\.|vm\.)?(?:youtube\.com|youtu\.be|tiktok\.com)/\S+",
                        msg.get("text") or "")
        if url and auth.allowed(role, "editor"):
            on_link(msg, url.group(0), lang)
            return
        return

    if chat.get("type") != "private":
        return
    if cmd == "start" or (not role and cmd == ""):
        if role:
            tg.send(chat["id"], core.t(lang, "start_owner"),
                    markup=tg.open_button(core.t(lang, "open")) if env.https else None)
        else:
            tg.send(chat["id"], core.t(lang, "start_stranger", id=uid))
        return
    if not role:
        return
    video = msg.get("video") or (msg.get("document") if str((msg.get("document") or {})
                                                            .get("mime_type", "")).startswith("video/") else None)
    if video and auth.allowed(role, "editor"):
        on_video(msg, video, lang)
        return
    if cmd == "id":
        tg.send(chat["id"], f"<code>{chat['id']}</code>")
        return
    if cmd == "status":
        tg.send(chat["id"], status_text(lang),
                markup=tg.open_button(core.t(lang, "open")) if env.https else None)
        return
    if cmd in ("pause", "resume") and auth.allowed(role, "editor"):
        with SessionLocal() as db:
            core.put(db, "paused", "1" if cmd == "pause" else "0")
            core.event(db, ("Paused" if cmd == "pause" else "Resumed") + f" from the bot by {uid}", "warn")
        tg.send(chat["id"], core.t(lang, "paused_on" if cmd == "pause" else "paused_off"))
        return
    url = re.search(r"https?://(?:www\.|m\.|vm\.)?(?:youtube\.com|youtu\.be|tiktok\.com)/\S+", msg.get("text") or "")
    if url and auth.allowed(role, "editor"):
        on_link(msg, url.group(0), lang)
        return
    tg.send(chat["id"], core.t(lang, "unknown"),
            markup=tg.open_button(core.t(lang, "open")) if env.https else None)


def on_video(msg: dict, video: dict, lang: str) -> None:
    chat_id = msg["chat"]["id"]
    size = int(video.get("file_size") or 0)
    limit = 20 if "api.telegram.org" in env.tg_api_base else 2000
    if size > limit * 1024 * 1024:
        tg.send(chat_id, core.t(lang, "too_big", mb=limit))
        return
    with SessionLocal() as db:
        channels = db.scalars(select(Channel).where(Channel.enabled.is_(True)).order_by(Channel.id)).all()
    if not channels:
        tg.send(chat_id, core.t(lang, "manual_no_channels"))
        return
    token = secrets.token_urlsafe(6)
    with _lock:
        now_ = time.time()
        for k in [k for k, v in _pending_files.items() if now_ - v["at"] > PENDING_TTL]:
            _pending_files.pop(k, None)
        _pending_files[token] = {"file_id": video["file_id"], "name": video.get("file_name") or "video.mp4",
                                 "caption": msg.get("caption") or "", "at": now_, "chat": chat_id}
    rows = [[{"text": ch.name[:40] or f"#{ch.id}", "callback_data": f"mv:{ch.id}:{token}"}]
            for ch in channels[:12]]
    tg.send(chat_id, core.t(lang, "manual_pick"), markup={"inline_keyboard": rows},
            reply_to=msg.get("message_id", 0))


def status_text(lang: str) -> str:
    from sqlalchemy import func
    with SessionLocal() as db:
        counts = dict(db.execute(select(Post.status, func.count(Post.id)).group_by(Post.status)).all())
        nxt = db.scalar(select(Post).where(Post.status == "scheduled").order_by(Post.scheduled_at).limit(1))
        paused = core.get(db, "paused") == "1"
        when = core.fmt_time(nxt.scheduled_at, db) if nxt else "—"
    return core.t(lang, "status", approval=counts.get("approval", 0), scheduled=counts.get("scheduled", 0),
                  published=counts.get("published", 0), failed=counts.get("failed", 0), next=when) + \
        ("\n" + core.t(lang, "paused_on") if paused else "")


def on_link(msg: dict, url: str, lang: str) -> None:
    chat_id = msg["chat"]["id"]
    with SessionLocal() as db:
        channels = db.scalars(select(Channel).where(Channel.enabled.is_(True)).order_by(Channel.id)).all()
    if not channels:
        tg.send(chat_id, core.t(lang, "manual_no_channels"))
        return
    token = secrets.token_urlsafe(6)
    with _lock:
        _pending_files[token] = {"url": url, "at": time.time(), "chat": chat_id, "name": "", "caption": ""}
    rows = [[{"text": ch.name[:40] or f"#{ch.id}", "callback_data": f"mv:{ch.id}:{token}"}]
            for ch in channels[:12]]
    tg.send(chat_id, core.t(lang, "manual_pick"), markup={"inline_keyboard": rows},
            reply_to=msg.get("message_id", 0))


def on_caption_reply(msg: dict, role: str, lang: str) -> None:
    chat_id = msg["chat"]["id"]
    key = (chat_id, msg["reply_to_message"]["message_id"])
    if not auth.allowed(role, "editor"):
        tg.send(chat_id, core.t(lang, "no_rights"), thread=msg.get("message_thread_id", 0))
        return
    text = (msg.get("text") or msg.get("caption") or "").strip()
    if not text:
        return
    clip_id = _edit_prompts.pop(key)
    with SessionLocal() as db:
        n = pipeline.set_caption(db, clip_id, text)
        post = db.scalar(select(Post).where(Post.clip_id == clip_id).limit(1))
        if post and post.tg_message and post.status == "approval":
            clip = db.get(Clip, clip_id)
            posts = db.scalars(select(Post).where(Post.clip_id == clip_id, Post.status == "approval")).all()
            tg.edit_caption(post.tg_chat, post.tg_message, pipeline.approval_text(db, clip, posts),
                            pipeline.approval_markup(lang, clip_id))
    if n:
        tg.send(chat_id, core.t(lang, "caption_saved"), thread=msg.get("message_thread_id", 0),
                reply_to=msg.get("message_id", 0))


def setup_group(msg: dict, role: str, lang: str) -> None:
    chat = msg["chat"]
    thread = msg.get("message_thread_id", 0)
    if role != "owner":
        tg.send(chat["id"], core.t(lang, "setup_denied"), thread=thread)
        return
    info = tg.call("getChat", {"chat_id": chat["id"]})
    if not (info.get("ok") and info["result"].get("is_forum")):
        tg.send(chat["id"], core.t(lang, "setup_not_forum"), thread=thread)
        return
    me = tg.call("getChatMember", {"chat_id": chat["id"], "user_id": tg.bot_id()})
    member = me.get("result") or {}
    if member.get("status") != "administrator" or not member.get("can_manage_topics"):
        tg.send(chat["id"], core.t(lang, "setup_no_rights"), thread=thread)
        return
    with SessionLocal() as db:
        if profiles.count(db) > 1:
            rows = [[{"text": p.name[:40], "callback_data": f"pg:{p.id}"}]
                    for p in db.scalars(select(Profile).order_by(Profile.sort, Profile.id)).all()]
            rows.append([{"text": core.t(lang, "group_common"), "callback_data": "pg:0"}])
            tg.send(chat["id"], core.t(lang, "setup_pick_profile"), thread=thread,
                    markup={"inline_keyboard": rows})
            return
        bind_group(db, chat["id"], 0, chat.get("title", ""))
    tg.send(chat["id"], core.t(lang, "setup_done"), thread=thread)


def bind_group(db, chat_id: int, profile_id: int, title: str = "") -> None:
    """This group serves one profile (profile_id) or everything else (0)."""
    if profile_id:
        prof = db.get(Profile, profile_id)
        if prof is None:
            return
        if prof.group_id != chat_id:
            prof.group_id, prof.errors_topic = chat_id, 0
            for ch in db.scalars(select(Channel).where(Channel.profile_id == profile_id)).all():
                ch.topic_id = 0
            db.commit()
        channels = db.scalars(select(Channel).where(Channel.profile_id == profile_id)).all()
    else:
        old = core.get_int(db, "group_id", 0)
        core.put(db, "group_id", str(chat_id))
        own = {p.id for p in db.scalars(select(Profile).where(Profile.group_id != 0)).all()}
        channels = [c for c in db.scalars(select(Channel)).all() if c.profile_id not in own]
        if old != chat_id:
            core.put(db, "errors_topic", "0")
            for ch in channels:
                ch.topic_id = 0
            db.commit()
    tg.errors_topic(db, profile_id or None)
    for ch in sorted(channels, key=lambda c: c.id):
        tg.ensure_topic(db, ch)
    core.event(db, f"Telegram group connected: {title or chat_id}"
                   + (f" (profile #{profile_id})" if profile_id else ""), "ok")


def on_member(update: dict) -> None:
    chat = update.get("chat") or {}
    new = (update.get("new_chat_member") or {}).get("status")
    if new in ("left", "kicked"):
        with SessionLocal() as db:
            touched = False
            if tg.group_id(db) == chat.get("id"):
                core.put(db, "group_id", "0")
                core.put(db, "errors_topic", "0")
                touched = True
            for prof in db.scalars(select(Profile).where(Profile.group_id == chat.get("id"))).all():
                prof.group_id, prof.errors_topic = 0, 0
                touched = True
            if touched:
                for ch in db.scalars(select(Channel)).all():
                    ch.topic_id = 0
                db.commit()
                core.event(db, "The bot was removed from a group — its messages go elsewhere now", "warn")


# ------------------------------------------------------------------ buttons
def on_callback(cq: dict) -> None:
    data = cq.get("data") or ""
    uid = int((cq.get("from") or {}).get("id") or 0)
    role = auth.role_of(uid)
    lang = _lang()
    msg = cq.get("message") or {}
    chat_id = (msg.get("chat") or {}).get("id", 0)
    if not auth.allowed(role, "editor"):
        tg.answer(cq["id"], core.t(lang, "no_rights"), alert=True)
        return
    kind, _, rest = data.partition(":")
    if kind == "pg":
        if role != "owner":
            tg.answer(cq["id"], core.t(lang, "setup_denied"), alert=True)
            return
        with SessionLocal() as db:
            bind_group(db, chat_id, int(rest or 0), (msg.get("chat") or {}).get("title", ""))
        tg.answer(cq["id"])
        tg.call("editMessageText", {"chat_id": chat_id, "message_id": msg.get("message_id", 0),
                                    "text": core.t(lang, "setup_done")})
        return
    if kind == "mv":
        channel_id, _, token = rest.partition(":")
        take_manual(cq, int(channel_id), token, lang)
        return
    try:
        target = int(rest)
    except ValueError:
        tg.answer(cq["id"])
        return
    with SessionLocal() as db:
        if kind in ("ap", "an"):
            posts = pipeline.approve_clip(db, target, at_once=(kind == "an"))
            if posts:
                when = core.fmt_time(min(p.scheduled_at for p in posts), db)
                tg.answer(cq["id"], core.t(lang, "approved", when=when))
                _mark(msg, chat_id, core.t(lang, "approved", when=when))
            else:
                tg.answer(cq["id"])
                tg.edit_markup(chat_id, msg.get("message_id", 0), None)
        elif kind == "as":
            pipeline.skip_clip(db, target)
            tg.answer(cq["id"], core.t(lang, "skipped"))
            _mark(msg, chat_id, core.t(lang, "skipped"))
        elif kind == "ae":
            prompt = tg.send(chat_id, core.t(lang, "edit_prompt", id=target),
                             thread=msg.get("message_thread_id", 0),
                             markup={"force_reply": True, "selective": True},
                             reply_to=msg.get("message_id", 0))
            if prompt.get("ok"):
                with _lock:
                    _edit_prompts[(chat_id, prompt["result"]["message_id"])] = target
            tg.answer(cq["id"])
        elif kind == "rt":
            post = db.get(Post, target)
            if post and post.status == "failed":
                post.attempts = 0
                pipeline.schedule_post(db, post, at=core.now_ts())
                tg.answer(cq["id"], core.t(lang, "approved", when=core.fmt_time(post.scheduled_at, db)))
            else:
                tg.answer(cq["id"])
        else:
            tg.answer(cq["id"])


def _mark(msg: dict, chat_id: int, note: str) -> None:
    """Replace the buttons with a status line under the clip."""
    caption = msg.get("caption") or msg.get("text") or ""
    base = caption.split("\n\n—")[0]
    tg.edit_caption(chat_id, msg.get("message_id", 0), E(base)[:900] + f"\n\n— {E(note)}", None)


def take_manual(cq: dict, channel_id: int, token: str, lang: str) -> None:
    with _lock:
        pending = _pending_files.pop(token, None)
    msg = cq.get("message") or {}
    if pending is None:
        tg.answer(cq["id"], "—")
        tg.edit_markup(msg.get("chat", {}).get("id", 0), msg.get("message_id", 0), None)
        return
    tg.answer(cq["id"])
    with SessionLocal() as db:
        ch = db.get(Channel, channel_id)
        if ch is None:
            return
        if pending.get("url"):
            pipeline.add_url(db, ch, pending["url"])
            tg.call("editMessageText", {"chat_id": pending["chat"], "message_id": msg.get("message_id", 0),
                                        "text": core.t(lang, "manual_added", channel=E(ch.name)),
                                        "parse_mode": "HTML"})
            return
        tmp = core.media_dir("incoming") / f"tg_{token}{Path(pending['name']).suffix or '.mp4'}"
        path = tg.file_bytes(pending["file_id"], tmp,
                             max_mb=20 if "api.telegram.org" in env.tg_api_base else 2000)
        if path is None:
            tg.send(pending["chat"], core.t(lang, "too_big", mb=20))
            return
        caption = pending["caption"].strip()
        title, _, desc = caption.partition("\n")
        pipeline.add_manual(db, ch, path, title=title or Path(pending["name"]).stem, description=desc)
        tg.call("editMessageText", {"chat_id": pending["chat"], "message_id": msg.get("message_id", 0),
                                    "text": core.t(lang, "manual_added", channel=E(ch.name)),
                                    "parse_mode": "HTML"})


# ---------------------------------------------------------------- group commands
def on_group_list(chat_id: int, thread: int) -> None:
    """`/list` — short overview of accounts and their status."""
    from .pipeline import _account_label
    with SessionLocal() as db:
        rows = db.scalars(select(Account).order_by(Account.id)).all()
    if not rows:
        tg.send(chat_id, "— no accounts —", thread=thread)
        return
    lines: list[str] = []
    for a in rows:
        bits = [_account_label(a), a.status]
        if a.paused:
            bits.append("paused")
        if a.cooldown_until and a.cooldown_until > int(time.time()):
            mins = max(1, (a.cooldown_until - int(time.time())) // 60)
            bits.append(f"cool {mins}m")
        if (a.options or {}).get("low_reach"):
            bits.append("low reach")
        lines.append(" · ".join(bits))
    tg.send(chat_id, "<pre>" + "\n".join(lines)[:3500] + "</pre>", thread=thread)


def on_group_stats(chat_id: int, thread: int) -> None:
    """`/stats` — 7-day totals from the stats refresh."""
    from sqlalchemy import func
    with SessionLocal() as db:
        posts = db.query(func.count(Post.id)).filter(
            Post.status == "published",
            Post.published_at > int(time.time()) - 7 * 86400).scalar() or 0
        views = db.query(func.coalesce(func.sum(Post.views), 0)).filter(
            Post.published_at > int(time.time()) - 7 * 86400).scalar() or 0
        failed = db.query(func.count(Post.id)).filter(
            Post.status == "failed",
            Post.scheduled_at > int(time.time()) - 7 * 86400).scalar() or 0
    tg.send(chat_id,
            f"7 days:\n  published: {posts}\n  views: {views}\n  failed: {failed}",
            thread=thread)


def on_group_login(msg: dict, chat_id: int, thread: int, lang: str) -> None:
    """`/login <id or @handle>` — send a one-tap deeplink to the sign-in page."""
    text = (msg.get("text") or "")
    m = re.search(r"/login(?:@\w+)?\s+(\S+)", text)
    if not m:
        tg.send(chat_id, "Usage: /login <account id or @handle>", thread=thread)
        return
    needle = m.group(1).lstrip("@").lower()
    with SessionLocal() as db:
        q = select(Account)
        if needle.isdigit():
            q = q.where(Account.id == int(needle))
        else:
            q = q.where((Account.handle.ilike(f"%{needle}%")) | (Account.name.ilike(f"%{needle}%")))
        a = db.scalars(q).first()
        if a is None:
            tg.send(chat_id, f"Account not found: {needle}", thread=thread)
            return
        label = (a.handle or a.name or f"#{a.id}")
    # Mini-app deeplink carrying the account id so the app jumps straight
    # to its sign-in screen.
    markup = tg.open_button(f"Sign in {label}", query=f"login={a.id}") if env.https else None
    safe = (label or "").replace("<", "").replace(">", "")
    tg.send(chat_id, f"Opening sign-in for <b>{safe}</b>…", thread=thread, markup=markup)


def on_group_resume_acc(msg: dict, chat_id: int, thread: int) -> None:
    """`/resumeacc <id>` — lift cool-down / pause / low-reach marks by hand."""
    text = (msg.get("text") or "")
    m = re.search(r"/resumeacc(?:@\w+)?\s+(\d+)", text)
    if not m:
        tg.send(chat_id, "Usage: /resumeacc <account id>", thread=thread)
        return
    aid = int(m.group(1))
    with SessionLocal() as db:
        a = db.get(Account, aid)
        if a is None:
            tg.send(chat_id, f"Account not found: {aid}", thread=thread)
            return
        opts = dict(a.options or {}); opts["low_reach"] = False
        a.options, a.cooldown_until, a.fails, a.paused = opts, 0, 0, False
        db.commit()
    tg.send(chat_id, f"Resumed account #{aid}", thread=thread)
