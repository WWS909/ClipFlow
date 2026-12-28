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
from collections import Counter
from pathlib import Path

from fastapi import APIRouter, BackgroundTasks, Header, HTTPException, Request
from sqlalchemy import func, select

from . import auth, core, direct, pipeline, safety, tg, video_links
from .config import settings as env
from .db import SessionLocal
from . import profiles
from .models import Account, Channel, Clip, Item, Post, Profile

router = APIRouter()
E = html.escape

_pending_files: dict[str, dict] = {}          # token -> file waiting for a channel
_edit_prompts: dict[tuple[int, int], int] = {}  # (chat, prompt message) -> clip id
_lock = threading.Lock()
PENDING_TTL = 3600
PAGE_SIZE = 12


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
        if cmd == "setup":
            setup_group(msg, role, lang)
            return
        if not role:
            return
        thread = msg.get("message_thread_id", 0)
        if cmd in ("menu", "help", "status", "list", "stats"):
            action = {"status": "queue", "list": "accounts"}.get(cmd, "stats" if cmd == "stats" else "menu")
            forum_menu(msg, uid, role, lang, action)
            return
        if cmd in ("pause", "resume") and auth.allowed(role, "editor"):
            forum_menu(msg, uid, role, lang, cmd)
            return
        if cmd in ("login", "resumeacc") and auth.allowed(role, "admin"):
            with SessionLocal() as db:
                ids = forum_profiles(db, chat["id"], uid, role)
            if not ids:
                tg.send(chat["id"], core.t(lang, "group_unlinked"), thread=thread)
            elif cmd == "login":
                on_group_login(msg, chat["id"], thread, lang, ids)
            else:
                on_group_resume_acc(msg, chat["id"], thread, lang, ids)
            return
        if auth.allowed(role, "editor"):
            video = msg.get("video")
            urls = video_links.from_message(msg.get("text") or "")
            if video or any(video_links.parse(u) for u in urls):
                with SessionLocal() as db:
                    ids = forum_profiles(db, chat["id"], uid, role)
                if ids:
                    if video:
                        on_video(msg, video, lang, ids)
                    else:
                        on_links(msg, urls, lang, ids)
        return

    if chat.get("type") != "private":
        return
    if cmd == "start" or (not role and cmd == ""):
        if role:
            queue = re.fullmatch(r"/start(?:@\w+)?\s+queue_([1-9]\d{0,9})", msg.get("text") or "")
            if queue:
                target = int(queue.group(1))
                with SessionLocal() as db:
                    if channel_access(db, msg, target, uid, role):
                        channel = db.get(Channel, target)
                        label = core.t(lang, "forum_open_queue")
                        tg.send(chat["id"], E(channel.name[:120]),
                                markup=tg.queue_button(label, target, channel.profile_id,
                                                       calendar=core.t(lang, "calendar")))
                        return
                tg.send(chat["id"], core.t(lang, "no_rights"))
                return
            details = re.fullmatch(r"/start(?:@\w+)?\s+post_(\d{1,10})", msg.get("text") or "")
            if details:
                target = int(details.group(1))
                with SessionLocal() as db:
                    post = db.get(Post, target)
                    if post and channel_access(db, msg, post.channel_id, uid, role):
                        label = core.t(lang, "open_post_details")
                        tg.send(chat["id"], label, markup=tg.post_button(target, label))
                        return
                tg.send(chat["id"], core.t(lang, "no_rights"))
                return
            login = re.fullmatch(r"/start(?:@\w+)?\s+login_(\d+)", msg.get("text") or "")
            if login and auth.allowed(role, "admin"):
                with SessionLocal() as db:
                    acc = db.get(Account, int(login.group(1)))
                    ids = profiles.allowed_ids(db, uid, role)
                    if acc and (ids is None or acc.profile_id in ids):
                        text = core.t(lang, "bot_account_login", account=E(pipeline._account_label(acc)))
                        tg.send(chat["id"], text, markup=tg.login_button(
                            acc.id, core.t(lang, "open"), profile_id=acc.profile_id))
                        return
                tg.send(chat["id"], core.t(lang, "no_rights"))
                return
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
        with SessionLocal() as db:
            ids = profiles.allowed_ids(db, uid, role)
        tg.send(chat["id"], status_text(lang, ids),
                markup=tg.queue_button(core.t(lang, "forum_open_queue"), calendar=core.t(lang, "calendar")))
        return
    if cmd in ("pause", "resume") and auth.allowed(role, "editor"):
        with SessionLocal() as db:
            core.put(db, "paused", "1" if cmd == "pause" else "0")
            core.event(db, ("Paused" if cmd == "pause" else "Resumed") + f" from the bot by {uid}", "warn")
        tg.send(chat["id"], core.t(lang, "paused_on" if cmd == "pause" else "paused_off"))
        return
    urls = video_links.from_message(msg.get("text") or "")
    if urls and auth.allowed(role, "editor"):
        on_links(msg, urls, lang)
        return
    tg.send(chat["id"], core.t(lang, "unknown"),
            markup=tg.open_button(core.t(lang, "open")) if env.https else None)


def on_video(msg: dict, video: dict, lang: str, ids: list[int] | None = None) -> None:
    chat_id = msg["chat"]["id"]
    size = int(video.get("file_size") or 0)
    limit = 20 if "api.telegram.org" in env.tg_api_base else 2000
    if size > limit * 1024 * 1024:
        tg.send(chat_id, core.t(lang, "too_big", mb=limit))
        return
    offer_input(msg, lang, ids, {"file_id": video["file_id"], "name": video.get("file_name") or "video.mp4",
                                 "caption": msg.get("caption") or ""}, core.t(lang, "manual_pick"))


def offer_input(msg: dict, lang: str, ids: list[int] | None, payload: dict, prompt: str) -> None:
    chat_id = msg["chat"]["id"]
    uid = int(msg["from"]["id"])
    with SessionLocal() as db:
        if ids is None:
            ids = profiles.allowed_ids(db, uid, auth.role_of(uid))
        channels = input_channels(db, msg, ids)
    if not channels:
        tg.send(chat_id, core.t(lang, "manual_no_channels"), thread=msg.get("message_thread_id", 0))
        return
    token = secrets.token_urlsafe(6)
    with _lock:
        now_ = time.time()
        for k in [k for k, v in _pending_files.items() if now_ - v["at"] > PENDING_TTL]:
            _pending_files.pop(k, None)
        _pending_files[token] = {**payload, "at": now_, "chat": chat_id, "sender": uid,
                                 "targets": {ch.id for ch in channels}}
    tg.send(chat_id, prompt, markup=channel_buttons(channels, token, 0),
            thread=msg.get("message_thread_id", 0), reply_to=msg.get("message_id", 0))


def channel_buttons(channels, token: str, page: int) -> dict:
    start = page * PAGE_SIZE
    names = Counter(c.name[:40] for c in channels)
    rows = []
    for ch in channels[start:start + PAGE_SIZE]:
        label = ch.name[:40]
        if not label or names[label] > 1:
            label = f"{label} #{ch.id}".strip()
        if not ch.targets:
            label += " ⚠"
        rows.append([{"text": label, "callback_data": f"mv:{ch.id}:{token}"}])
    arrows = []
    if page:
        arrows.append({"text": "←", "callback_data": f"mp:{page - 1}:{token}"})
    if start + PAGE_SIZE < len(channels):
        arrows.append({"text": "→", "callback_data": f"mp:{page + 1}:{token}"})
    if arrows:
        rows.append(arrows)
    return {"inline_keyboard": rows}


def input_page(cq: dict, token: str, page: int, lang: str, uid: int, role: str) -> None:
    msg = cq.get("message") or {}
    chat_id = (msg.get("chat") or {}).get("id", 0)
    with _lock:
        pending = _pending_files.get(token)
    if not pending or time.time() - pending["at"] > PENDING_TTL:
        tg.answer(cq["id"], "—")
        return
    if pending["chat"] != chat_id or pending["sender"] != uid:
        tg.answer(cq["id"], core.t(lang, "no_rights"), alert=True)
        return
    with SessionLocal() as db:
        ids = forum_profiles(db, chat_id, uid, role) if chat_id < 0 else profiles.allowed_ids(db, uid, role)
        channels = [c for c in input_channels(db, msg, ids) if c.id in pending["targets"]]
    tg.answer(cq["id"])
    if channels:
        page = min(page, (len(channels) - 1) // PAGE_SIZE)
        tg.edit_markup(chat_id, msg.get("message_id", 0), channel_buttons(channels, token, page))


def status_text(lang: str, ids: list[int] | None = None, channel_id: int | None = None) -> str:
    with SessionLocal() as db:
        scope = []
        if ids is not None:
            scope.append(Channel.profile_id.in_(ids))
        if channel_id:
            scope.append(Channel.id == channel_id)
        counts = dict(db.execute(select(Post.status, func.count(Post.id)).join(Channel)
                                 .where(*scope).group_by(Post.status)).all())
        processing = db.scalar(select(func.count(Item.id)).join(Channel).where(
            *scope, Item.status.in_(("new", "downloading", "processing"))))
        nxt = db.scalar(select(Post).join(Channel).where(Post.status == "scheduled", *scope)
                        .order_by(Post.scheduled_at).limit(1))
        paused = core.get(db, "paused") == "1"
        when = core.fmt_time(nxt.scheduled_at, db) if nxt else "—"
    return core.t(lang, "status", approval=counts.get("approval", 0), scheduled=counts.get("scheduled", 0),
                  processing=processing, publishing=counts.get("publishing", 0), draft=counts.get("draft", 0),
                  published=counts.get("published", 0), failed=counts.get("failed", 0), next=when) + \
        ("\n" + core.t(lang, "paused_on") if paused else "")


def on_links(msg: dict, urls: list[str], lang: str, ids: list[int] | None = None) -> None:
    if len(urls) > video_links.LIMIT:
        tg.send(msg["chat"]["id"], core.t(lang, "links_limit", limit=video_links.LIMIT),
                thread=msg.get("message_thread_id", 0))
        return
    unique = {link.vid for url in urls if (link := video_links.parse(url))}
    if not unique:
        tg.send(msg["chat"]["id"], core.t(lang, "links_invalid"), thread=msg.get("message_thread_id", 0))
        return
    prompt = core.t(lang, "links_pick", n=len(unique), skipped=len(urls) - len(unique))
    offer_input(msg, lang, ids, {"urls": urls}, prompt)


def on_caption_reply(msg: dict, role: str, lang: str) -> None:
    chat_id = msg["chat"]["id"]
    key = (chat_id, msg["reply_to_message"]["message_id"])
    if not auth.allowed(role, "editor"):
        tg.send(chat_id, core.t(lang, "no_rights"), thread=msg.get("message_thread_id", 0))
        return
    text = (msg.get("text") or msg.get("caption") or "").strip()
    if not text:
        return
    clip_id = _edit_prompts.get(key)
    with SessionLocal() as db:
        clip = db.get(Clip, clip_id) if clip_id is not None else None
        item = clip.item if clip else None
        if item is None or not channel_access(db, msg, item.channel_id, msg["from"]["id"], role):
            tg.send(chat_id, core.t(lang, "no_rights"), thread=msg.get("message_thread_id", 0))
            return
        with _lock:
            if _edit_prompts.pop(key, None) is None:
                return
        n = pipeline.set_caption(db, clip_id, text)
        posts = [p for p in db.scalars(select(Post).where(Post.clip_id == clip_id, Post.status == "approval"))
                 if not direct.enabled(p.account)]
        if posts and posts[0].tg_message:
            post = posts[0]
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
    forum_menu(msg, msg["from"]["id"], role, lang, "menu", connected=True)


def bind_group(db, chat_id: int, profile_id: int, title: str = "") -> None:
    """This group serves one profile (profile_id) or everything else (0)."""
    if profile_id:
        prof = db.get(Profile, profile_id)
        if prof is None:
            return
        if prof.group_id != chat_id:
            prof.group_id, prof.errors_topic, prof.logs_topic = chat_id, 0, 0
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
            core.put(db, "logs_topic", "0")
            for ch in channels:
                ch.topic_id = 0
            db.commit()
    if title:
        core.put(db, f"group_title:{chat_id}", title)
    tg.errors_topic(db, profile_id or None)
    for ch in sorted(channels, key=lambda c: c.id):
        tg.ensure_topic(db, ch)
    core.event(db, f"Telegram group connected: {title or chat_id}"
                   + (f" (profile #{profile_id})" if profile_id else ""), "ok")


def on_member(update: dict) -> None:
    chat_id = (update.get("chat") or {}).get("id")
    new = (update.get("new_chat_member") or {}).get("status")
    if not chat_id or new not in ("left", "kicked"):
        return
    with SessionLocal() as db:
        ids = forum_profiles(db, chat_id, 0, "owner")
        if tg.group_id(db) == chat_id:
            core.put(db, "group_id", "0")
            core.put(db, "errors_topic", "0")
            core.put(db, "logs_topic", "0")
        for prof in db.scalars(select(Profile).where(Profile.group_id == chat_id)):
            prof.group_id, prof.errors_topic, prof.logs_topic = 0, 0, 0
        for ch in db.scalars(select(Channel).where(Channel.profile_id.in_(ids))):
            ch.topic_id = 0
        db.commit()
        if ids:
            core.event(db, "The bot was removed from a group — its messages go elsewhere now", "warn")


# ------------------------------------------------------------------ buttons
def on_callback(cq: dict) -> None:
    data = cq.get("data") or ""
    uid = int((cq.get("from") or {}).get("id") or 0)
    role = auth.role_of(uid)
    lang = _lang()
    msg = cq.get("message") or {}
    chat_id = (msg.get("chat") or {}).get("id", 0)
    kind, _, rest = data.partition(":")
    if kind == "fm" and role and rest in ("menu", "queue", "accounts", "topics", "pause", "resume"):
        forum_menu(msg, uid, role, lang, rest, callback=cq["id"])
        return
    if not auth.allowed(role, "editor"):
        tg.answer(cq["id"], core.t(lang, "no_rights"), alert=True)
        return
    if kind == "pg":
        if role != "owner":
            tg.answer(cq["id"], core.t(lang, "setup_denied"), alert=True)
            return
        with SessionLocal() as db:
            bind_group(db, chat_id, int(rest or 0), (msg.get("chat") or {}).get("title", ""))
        forum_menu(msg, uid, role, lang, "menu", callback=cq["id"], connected=True)
        return
    if kind in ("mv", "mp"):
        number, _, token = rest.partition(":")
        if not number.isdecimal() or len(number) > 10:
            tg.answer(cq["id"])
        elif kind == "mp":
            input_page(cq, token, int(number), lang, uid, role)
        else:
            take_manual(cq, int(number), token, lang)
        return
    try:
        target = int(rest)
    except ValueError:
        tg.answer(cq["id"])
        return
    with SessionLocal() as db:
        if kind == "ri":
            item = db.get(Item, target)
            if item is None or not channel_access(db, msg, item.channel_id, uid, role):
                tg.answer(cq["id"], core.t(lang, "no_rights"), alert=True)
                return
            queued = pipeline.retry_item(db, item)
            tg.answer(cq["id"], core.t(lang, "processing_queued") if queued else "")
            tg.edit_markup(chat_id, msg.get("message_id", 0), None)
            return
        if kind in ("ap", "an", "as", "ae", "rt"):
            post = db.get(Post, target) if kind == "rt" else None
            clip = db.get(Clip, target) if kind != "rt" else None
            item = clip.item if clip else None
            channel_id = post.channel_id if post else item.channel_id if item else None
            if not channel_access(db, msg, channel_id, uid, role):
                tg.answer(cq["id"], core.t(lang, "no_rights"), alert=True)
                return
        if kind in ("ap", "an"):
            posts = pipeline.approve_clip(db, target, at_once=(kind == "an"))
            if pipeline.awaiting_approval(db, target):
                tg.answer(cq["id"], core.t(lang, "approval_wait"), alert=True)
            elif posts:
                when = core.fmt_time(min(p.scheduled_at for p in posts), db)
                tg.answer(cq["id"], core.t(lang, "approved", when=when))
                _mark(msg, chat_id, core.t(lang, "approved", when=when))
            else:
                tg.answer(cq["id"])
                tg.edit_markup(chat_id, msg.get("message_id", 0), None)
        elif kind == "as":
            if pipeline.skip_clip(db, target):
                tg.answer(cq["id"], core.t(lang, "skipped"))
                _mark(msg, chat_id, core.t(lang, "skipped"))
            else:
                tg.answer(cq["id"])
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
            if post and post.status == "failed" and pipeline.post_needs_review(post):
                tg.answer(cq["id"], core.t(lang, "review_post"), alert=True)
            elif post and post.status == "failed":
                slot = pipeline.schedule_post(db, post, at=core.now_ts(), restart=True)
                tg.answer(cq["id"], core.t(lang, "approved", when=core.fmt_time(slot, db)) if slot else "")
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
    msg = cq.get("message") or {}
    chat = msg.get("chat") or {}
    chat_id = chat.get("id", 0)
    uid = int(cq["from"]["id"])
    role = auth.role_of(uid)
    with _lock:
        pending = _pending_files.get(token)
    if pending is None or time.time() - pending["at"] > PENDING_TTL:
        tg.answer(cq["id"], "—")
        tg.edit_markup(msg.get("chat", {}).get("id", 0), msg.get("message_id", 0), None)
        return
    with SessionLocal() as db:
        ch = db.get(Channel, channel_id)
        ids = (forum_profiles(db, chat_id, uid, role) if chat.get("type") in ("group", "supergroup")
               else profiles.allowed_ids(db, uid, role))
        if (pending["chat"] != chat_id or channel_id not in pending["targets"] or ch is None
                or not ch.enabled or (ids is not None and ch.profile_id not in ids)):
            tg.answer(cq["id"], core.t(lang, "no_rights"), alert=True)
            return
        with _lock:
            if _pending_files.pop(token, None) is None:
                tg.answer(cq["id"], "—")
                return
        tg.answer(cq["id"])
        if pending.get("urls"):
            try:
                rows = video_links.batch(db, ch.id, pending["urls"], save=True)
            except Exception:
                with _lock:
                    _pending_files[token] = pending
                tg.send(chat_id, core.t(lang, "links_retry"), thread=msg.get("message_thread_id", 0))
                raise
            counts = [r["status"] for r in rows]
            text = core.t(lang, "links_result", channel=E(ch.name), added=counts.count("added"),
                          repeats=counts.count("repeat") + counts.count("exists"), bad=counts.count("invalid"))
            if not ch.targets:
                text += "\n" + core.t(lang, "choose_target")
            result = tg.call("editMessageText", {"chat_id": chat_id, "message_id": msg.get("message_id", 0),
                                                 "text": text, "parse_mode": "HTML"})
            if not result.get("ok"):
                tg.send(chat_id, text, thread=msg.get("message_thread_id", 0))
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
def forum_profiles(db, chat_id: int, uid: int, role: str) -> list[int]:
    allowed = profiles.allowed_ids(db, uid, role)
    common = core.get_int(db, "group_id", 0)
    return [p.id for p in db.scalars(select(Profile))
            if chat_id and (p.group_id or common) == chat_id and (allowed is None or p.id in allowed)]


def channel_access(db, msg: dict, channel_id: int | None, uid: int, role: str) -> bool:
    channel = db.get(Channel, channel_id) if channel_id is not None else None
    if channel is None:
        return False
    chat_id = int((msg.get("chat") or {}).get("id") or 0)
    ids = forum_profiles(db, chat_id, uid, role) if chat_id < 0 else profiles.allowed_ids(db, uid, role)
    return ids is None or channel.profile_id in ids


def input_channels(db, msg: dict, ids: list[int] | None):
    q = select(Channel).where(Channel.enabled.is_(True))
    if ids is not None:
        q = q.where(Channel.profile_id.in_(ids))
    thread = int(msg.get("message_thread_id") or 0)
    if ids is not None and thread > 1:
        channels = db.scalars(q.where(Channel.topic_id == thread)).all()
        return channels
    return db.scalars(q.order_by(Channel.id)).all()


def forum_menu(msg: dict, uid: int, role: str, lang: str, action: str, *,
               callback: str = "", connected: bool = False) -> None:
    chat = msg.get("chat") or {}
    chat_id = int(chat.get("id") or 0)
    thread = int(msg.get("message_thread_id") or 0)
    tr = lambda key, **kw: core.t(lang, key, **kw)
    with SessionLocal() as db:
        ids = forum_profiles(db, chat_id, uid, role) if chat_id < 0 else []
        if not ids:
            if callback:
                tg.answer(callback, tr("no_rights"), alert=True)
            elif chat_id:
                tg.send(chat_id, tr("group_unlinked"), thread=thread)
            return
        channels = db.scalars(select(Channel).where(Channel.profile_id.in_(ids))
                              .order_by(Channel.name, Channel.id)).all()
        channel = next((c for c in channels if thread > 1 and c.topic_id == thread), None)
        editor = auth.allowed(role, "editor")
        if action in ("pause", "resume"):
            if not editor or channel is None:
                message = tr("forum_use_topic" if editor else "no_rights")
                if callback:
                    tg.answer(callback, message, alert=True)
                else:
                    tg.send(chat_id, message, thread=thread)
                return
            channel.enabled = action == "resume"
            db.commit()
            core.event(db, f"{channel.name}: {'resumed' if channel.enabled else 'paused'} from Telegram",
                       "warn", channel.id)
            action = "menu"

        buttons = []
        if action == "queue":
            text = status_text(lang, ids, channel.id if channel else None)
            if channel:
                text = f"<b>{E(channel.name[:120])}</b>\n\n{text}"
                markup = tg.queue_button(tr("forum_open_queue"), channel.id, group=True)
                if markup:
                    buttons.extend(markup["inline_keyboard"])
        elif action == "accounts":
            accounts = db.scalars(select(Account).where(Account.profile_id.in_(ids))
                                  .order_by(Account.id).limit(20)).all()
            lines = []
            for acc in accounts:
                state = ("review_needed" if acc.hold_reason == "review" else "forum_paused" if acc.paused else "forum_account_cooling"
                         if acc.cooldown_until and acc.cooldown_until > core.now_ts()
                         else f"forum_account_{acc.status}")
                lines.append(f"<code>#{acc.id}</code> {E(pipeline._account_label(acc)[:90])} · {tr(state)}")
                if len(buttons) < 4 and acc.status in ("new", "expired", "error") and auth.allowed(role, "admin"):
                    label = f"{tr('sign_in')} · {pipeline._account_label(acc)[:42]}"
                    markup = tg.login_button(acc.id, label, group=True)
                    if markup:
                        buttons.extend(markup["inline_keyboard"])
            text = "<b>" + tr("forum_accounts") + "</b>\n" + ("\n".join(lines) or tr("forum_no_accounts"))
        elif action == "stats":
            cutoff = core.now_ts() - 7 * 86400
            common = (Channel.profile_id.in_(ids),)
            posts, views = db.execute(select(func.count(Post.id), func.coalesce(func.sum(Post.views), 0))
                                      .join(Channel).where(*common, Post.status == "published",
                                                           Post.published_at > cutoff)).one()
            failed = db.scalar(select(func.count(Post.id)).join(Channel).where(
                *common, Post.status == "failed", Post.scheduled_at > cutoff))
            text = tr("forum_days", posts=posts, views=views, failed=failed)
        elif action == "topics":
            added = set()
            for pid in ids:
                errors, logs = tg.group_threads(db, pid)
                for topic, tid in (("topic_errors", errors), ("topic_logs", logs)):
                    url = tg.topic_link(chat_id, tid)
                    if url and url not in added:
                        buttons.append([{"text": tr(topic), "url": url}])
                        added.add(url)
            for c in channels:
                url = tg.topic_link(chat_id, c.topic_id)
                if url and url not in added:
                    buttons.append([{"text": tg.topic_name(db, c)[:60], "url": url}])
                    added.add(url)
            text = tr("forum_topics") if buttons else tr("forum_no_topics")
            buttons = buttons[:20]
        else:
            if channel:
                text = tr("forum_topic_menu", channel=E(channel.name[:120]),
                          state=tr("forum_active" if channel.enabled else "forum_paused"))
                if editor:
                    buttons.append([{"text": tr("forum_pause" if channel.enabled else "forum_resume"),
                                     "callback_data": "fm:pause" if channel.enabled else "fm:resume"}])
            else:
                text = tr("forum_menu")
            if connected:
                text = tr("setup_done") + "\n\n" + text
            buttons.append([{"text": tr(f"forum_{section}"), "callback_data": f"fm:{section}"}
                            for section in ("queue", "accounts", "topics")])
        if action != "menu":
            buttons.append([{"text": tr("forum_back"), "callback_data": "fm:menu"}])
    markup = {"inline_keyboard": buttons}
    if callback:
        tg.answer(callback)
        tg.call("editMessageText", {"chat_id": chat_id, "message_id": msg["message_id"],
                                    "text": text, "parse_mode": "HTML", "reply_markup": markup})
    else:
        tg.send(chat_id, text, thread=thread, markup=markup)


def on_group_login(msg: dict, chat_id: int, thread: int, lang: str, ids: list[int]) -> None:
    """`/login <id or @handle>` — send a one-tap deeplink to the sign-in page."""
    text = (msg.get("text") or "")
    m = re.search(r"/login(?:@\w+)?\s+(\S+)", text)
    if not m:
        tg.send(chat_id, "Usage: /login <account id or @handle>", thread=thread)
        return
    needle = m.group(1).lstrip("@").lower()
    with SessionLocal() as db:
        q = select(Account).where(Account.profile_id.in_(ids)).order_by(Account.id)
        if needle.isdigit():
            q = q.where(Account.id == int(needle))
        else:
            q = q.where((Account.handle.ilike(f"%{needle}%")) | (Account.name.ilike(f"%{needle}%")))
        a = db.scalars(q).first()
        if a is None:
            tg.send(chat_id, core.t(lang, "forum_no_account"), thread=thread)
            return
        label = (a.handle or a.name or f"#{a.id}")
    markup = tg.login_button(a.id, core.t(lang, "sign_in"), group=True)
    tg.send(chat_id, core.t(lang, "forum_login", account=E(label)), thread=thread, markup=markup)


def on_group_resume_acc(msg: dict, chat_id: int, thread: int, lang: str, ids: list[int]) -> None:
    """`/resumeacc <id>` — lift cool-down / pause / low-reach marks by hand."""
    text = (msg.get("text") or "")
    m = re.search(r"/resumeacc(?:@\w+)?\s+(\d+)", text)
    if not m:
        tg.send(chat_id, "Usage: /resumeacc <account id>", thread=thread)
        return
    aid = int(m.group(1))
    with SessionLocal() as db:
        a = db.get(Account, aid)
        if a is None or a.profile_id not in ids:
            tg.send(chat_id, core.t(lang, "forum_no_account"), thread=thread)
            return
        if not safety.resume(db, a):
            tg.send(chat_id, core.t(lang, "hold_locked", until=core.fmt_time(a.cooldown_until, db)),
                    thread=thread)
            return
    tg.send(chat_id, f"Resumed account #{aid}", thread=thread)
