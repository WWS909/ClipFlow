"""
Talking to Telegram: Bot API calls, the webhook and menu set up at start,
forum topics, and where messages go.

There is no long-running bot process: Telegram delivers updates to the
webhook (/api/bot/webhook), messages are sent with plain HTTP calls.

Messages about a channel go to that channel's topic in the connected group;
without a group they go to the owners privately. Errors go to the "Errors"
topic.
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from pathlib import Path

import httpx
from sqlalchemy.orm import Session

from . import core
from .config import settings as env

_me: dict = {}
_me_lock = threading.Lock()
TOPIC_COLORS = [0x6FB9F0, 0xFFD67E, 0xCB86DB, 0x8EEE98, 0xFF93B2, 0xFB6F5F]


def call(method: str, payload: dict | None = None, files: dict | None = None,
         timeout: float = 30) -> dict:
    """One Bot API call. Never raises on Telegram errors — returns the answer."""
    if not env.bot_token:
        return {"ok": False, "description": "BOT_TOKEN is not set"}
    url = f"{env.tg_api_base}/bot{env.bot_token}/{method}"
    for attempt in range(3):
        try:
            if files:
                data = {k: (json.dumps(v) if isinstance(v, (dict, list)) else str(v))
                        for k, v in (payload or {}).items() if v is not None}
                r = httpx.post(url, data=data, files=files, timeout=max(timeout, 300))
            else:
                r = httpx.post(url, json={k: v for k, v in (payload or {}).items() if v is not None},
                               timeout=timeout)
        except httpx.HTTPError as e:
            return {"ok": False, "description": f"network: {e.__class__.__name__}"}
        try:
            res = r.json()
        except ValueError:
            return {"ok": False, "description": f"HTTP {r.status_code}"}
        if res.get("error_code") == 429 and attempt < 2:
            time.sleep(min(int((res.get("parameters") or {}).get("retry_after", 2)), 20))
            if files:
                for f in files.values():
                    if hasattr(f[1], "seek"):
                        f[1].seek(0)
            continue
        if not res.get("ok"):
            core.log.warning("telegram %s: %s", method, res.get("description"))
        return res
    return {"ok": False, "description": "rate limited"}


def username() -> str:
    with _me_lock:
        if not _me.get("username") and env.bot_token:
            res = call("getMe", timeout=10)
            if res.get("ok"):
                _me.update(res["result"])
        return _me.get("username", "")


def bot_id() -> int:
    username()
    return int(_me.get("id") or 0)


def webhook_secret() -> str:
    return hashlib.sha256(("tg-webhook:" + env.secret_key).encode()).hexdigest()[:48]


def app_url(query: str = "") -> str:
    return f"{env.public_url}/app" + (f"?{query}" if query else "")


def open_button(text: str, query: str = "") -> dict:
    return {"inline_keyboard": [[{"text": text, "web_app": {"url": app_url(query)}}]]}


def setup(db: Session) -> list[str]:
    done: list[str] = []
    if not (env.bot_token and env.https):
        return done
    res = call("setWebhook", {"url": f"{env.public_url}/api/bot/webhook",
                              "secret_token": webhook_secret(),
                              "allowed_updates": ["message", "callback_query", "my_chat_member"],
                              "drop_pending_updates": False})
    done.append(f"webhook: {'ok' if res.get('ok') else res.get('description')}")
    lang = core.lang(db)
    res = call("setChatMenuButton", {"menu_button": {"type": "web_app", "text": "ClipFlow",
                                                     "web_app": {"url": app_url()}}})
    done.append(f"menu button: {'ok' if res.get('ok') else res.get('description')}")
    commands = {"ru": [("start", "Открыть ClipFlow"), ("status", "Коротко: что в очереди"),
                       ("pause", "Поставить всё на паузу"), ("resume", "Продолжить"),
                       ("setup", "Подключить группу с темами"), ("menu", "Управление в группе")],
                "en": [("start", "Open ClipFlow"), ("status", "In short: the queue"),
                       ("pause", "Pause everything"), ("resume", "Resume"),
                        ("setup", "Connect a group with topics"), ("menu", "Group controls")]}
    for code, cmds in commands.items():
        payload = {"commands": [{"command": c, "description": d} for c, d in cmds]}
        if code != lang:
            payload["language_code"] = code
        call("setMyCommands", payload)
    username()
    return done


def tunnel_address() -> str:
    if not env.tunnel_metrics_url:
        return ""
    try:
        r = httpx.get(f"{env.tunnel_metrics_url}/quicktunnel", timeout=5, trust_env=False)
        host = str(r.json().get("hostname") or "").strip().lower()
    except (httpx.HTTPError, ValueError, AttributeError):
        return ""
    if not host or "/" in host or " " in host:
        return ""
    return f"https://{host}"


def follow_tunnel(db: Session) -> bool:
    """A quick tunnel gets a new address on every restart: switch to it and
    register the webhook and the menu button again."""
    url = tunnel_address()
    if not url or url == env.public_url:
        return False
    old, env.public_url = env.public_url, url
    core.log.info("tunnel address: %s (was %s)", url, old)
    if env.bot_setup and env.bot_token:
        for line in setup(db):
            core.log.info("bot %s", line)
    core.event(db, f"New Cloudflare address: {url}")
    return True


# ------------------------------------------------------------------ sending
def send(chat_id: int, text: str, thread: int = 0, markup: dict | None = None,
         reply_to: int = 0) -> dict:
    payload = {"chat_id": chat_id, "text": text[:4096], "parse_mode": "HTML",
               "disable_web_page_preview": True, "reply_markup": markup}
    if thread:
        payload["message_thread_id"] = thread
    if reply_to:
        payload["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": True}
    res = call("sendMessage", payload)
    if not res.get("ok") and "parse entities" in str(res.get("description", "")):
        payload.pop("parse_mode")
        res = call("sendMessage", payload)
    return res


def send_video(chat_id: int, path: Path, caption: str = "", thread: int = 0,
               markup: dict | None = None, thumb: Path | None = None) -> dict:
    size = path.stat().st_size if path.exists() else 0
    limit = 2000 if "api.telegram.org" not in env.tg_api_base else 50
    if not size or size > limit * 1024 * 1024:
        return send(chat_id, caption + f"\n\n<i>(video {size // 1048576} MB — open it in the app)</i>",
                    thread, markup)
    payload = {"chat_id": chat_id, "caption": caption[:1024], "parse_mode": "HTML",
               "supports_streaming": True, "reply_markup": markup,
               "message_thread_id": thread or None, "width": 1080, "height": 1920}
    with open(path, "rb") as f:
        files = {"video": (path.name, f, "video/mp4")}
        if thumb and thumb.exists():
            files["thumbnail"] = (thumb.name, open(thumb, "rb"), "image/jpeg")
        try:
            res = call("sendVideo", payload, files=files)
        finally:
            if "thumbnail" in files:
                files["thumbnail"][1].close()
    return res


def send_photo(chat_id: int, path: Path, caption: str = "", thread: int = 0,
               markup: dict | None = None) -> dict:
    with open(path, "rb") as f:
        return call("sendPhoto", {"chat_id": chat_id, "caption": caption[:1024], "parse_mode": "HTML",
                                  "message_thread_id": thread or None,
                                  "reply_markup": markup},
                    files={"photo": (path.name, f, "image/png")})


def edit_markup(chat_id: int, message_id: int, markup: dict | None) -> dict:
    return call("editMessageReplyMarkup", {"chat_id": chat_id, "message_id": message_id,
                                           "reply_markup": markup or {"inline_keyboard": []}})


def edit_caption(chat_id: int, message_id: int, caption: str, markup: dict | None = None) -> dict:
    res = call("editMessageCaption", {"chat_id": chat_id, "message_id": message_id,
                                      "caption": caption[:1024], "parse_mode": "HTML",
                                      "reply_markup": markup})
    if not res.get("ok") and "no caption" in str(res.get("description", "")).lower():
        res = call("editMessageText", {"chat_id": chat_id, "message_id": message_id,
                                       "text": caption[:4096], "parse_mode": "HTML",
                                       "reply_markup": markup})
    return res


def answer(callback_id: str, text: str = "", alert: bool = False) -> None:
    call("answerCallbackQuery", {"callback_query_id": callback_id, "text": text[:200],
                                 "show_alert": alert})


def file_bytes(file_id: str, out: Path, max_mb: int = 20) -> Path | None:
    res = call("getFile", {"file_id": file_id})
    if not res.get("ok"):
        return None
    info = res["result"]
    if int(info.get("file_size") or 0) > max_mb * 1024 * 1024:
        return None
    fp = info.get("file_path", "")
    if fp.startswith("/"):                    # a local Bot API server gives a path
        try:
            out.write_bytes(Path(fp).read_bytes())
            return out
        except OSError:
            return None
    url = f"{env.tg_api_base}/file/bot{env.bot_token}/{fp}"
    with httpx.stream("GET", url, timeout=300) as r:
        if r.status_code != 200:
            return None
        with open(out, "wb") as f:
            for chunk in r.iter_bytes():
                f.write(chunk)
    return out


# ------------------------------------------------------------------ group & topics
def group_id(db: Session, profile_id: int | None = None) -> int:
    """The forum group for a profile: its own one, else the common one."""
    if profile_id:
        from .models import Profile
        prof = db.get(Profile, profile_id)
        if prof is not None and prof.group_id:
            return int(prof.group_id)
    return core.get_int(db, "group_id", 0)


def topic_link(chat_id: int, thread: int = 1) -> str:
    chat = str(chat_id)
    if not chat.startswith("-100") or len(chat) <= 4 or thread < 1:
        return ""
    return f"https://t.me/c/{chat[4:]}/{thread}"


def group_threads(db: Session, profile_id: int | None = None) -> tuple[int, int]:
    prof = _own_profile(db, profile_id)
    if prof is not None:
        return prof.errors_topic, prof.logs_topic
    return core.get_int(db, "errors_topic", 0), core.get_int(db, "logs_topic", 0)


def topic_name(db: Session, channel) -> str:
    from . import profiles
    from .models import Profile
    name = channel.name or f"Channel {channel.id}"
    prof = db.get(Profile, channel.profile_id) if channel.profile_id else None
    if prof is not None and not prof.group_id and profiles.count(db) > 1:
        name = f"{prof.name} · {name}"          # a shared group: say whose channel it is
    return name[:120]


def ensure_topic(db: Session, channel) -> int:
    gid = group_id(db, channel.profile_id)
    if not gid:
        return 0
    if channel.topic_id:
        return channel.topic_id
    name = topic_name(db, channel)
    res = call("createForumTopic", {"chat_id": gid, "name": name,
                                    "icon_color": TOPIC_COLORS[channel.id % len(TOPIC_COLORS)]})
    if res.get("ok"):
        channel.topic_id = int(res["result"]["message_thread_id"])
        db.commit()
    return channel.topic_id


def rename_topic(db: Session, channel) -> None:
    gid = group_id(db, channel.profile_id)
    if gid and channel.topic_id:
        call("editForumTopic", {"chat_id": gid, "message_thread_id": channel.topic_id,
                                "name": topic_name(db, channel)})


def _own_profile(db: Session, profile_id: int | None):
    from .models import Profile
    prof = db.get(Profile, profile_id) if profile_id else None
    return prof if prof is not None and prof.group_id else None


def errors_topic(db: Session, profile_id: int | None = None) -> int:
    gid = group_id(db, profile_id)
    if not gid:
        return 0
    prof = _own_profile(db, profile_id)
    tid = prof.errors_topic if prof is not None else core.get_int(db, "errors_topic", 0)
    if tid:
        return tid
    res = call("createForumTopic", {"chat_id": gid, "name": core.t(core.lang(db), "topic_errors"),
                                    "icon_color": 0xFB6F5F})
    if res.get("ok"):
        tid = int(res["result"]["message_thread_id"])
        if prof is not None:
            prof.errors_topic = tid
            db.commit()
        else:
            core.put(db, "errors_topic", str(tid))
    return tid


def _forget_errors_topic(db: Session, profile_id: int | None) -> None:
    prof = _own_profile(db, profile_id)
    if prof is not None:
        prof.errors_topic = 0
        db.commit()
    else:
        core.put(db, "errors_topic", "0")


def logs_topic(db: Session, profile_id: int | None = None) -> int:
    """The topic for info/ok events (a running log, not failures).

    Made the first time something wants to post to it. A separate topic
    from the errors one so that noisy status messages do not bury the
    screenshots of failed pages."""
    gid = group_id(db, profile_id)
    if not gid:
        return 0
    prof = _own_profile(db, profile_id)
    tid = prof.logs_topic if prof is not None else core.get_int(db, "logs_topic", 0)
    if tid:
        return tid
    res = call("createForumTopic", {"chat_id": gid, "name": core.t(core.lang(db), "topic_logs"),
                                    "icon_color": 0x6FB9F0})
    if res.get("ok"):
        tid = int(res["result"]["message_thread_id"])
        if prof is not None:
            prof.logs_topic = tid
            db.commit()
        else:
            core.put(db, "logs_topic", str(tid))
    return tid


def _forget_logs_topic(db: Session, profile_id: int | None) -> None:
    prof = _own_profile(db, profile_id)
    if prof is not None:
        prof.logs_topic = 0
        db.commit()
    else:
        core.put(db, "logs_topic", "0")


def to_logs(db: Session, text: str, profile_id: int | None = None) -> None:
    """Fire-and-forget log line to the Logs topic. No shots, no markup —
    just the one-liner. Dies quietly when the group is not set up yet."""
    gid = group_id(db, profile_id)
    if not gid:
        return
    thread = logs_topic(db, profile_id)
    res = send(gid, text, thread)
    if not res.get("ok") and _thread_gone(res):
        _forget_logs_topic(db, profile_id)
        send(gid, text, logs_topic(db, profile_id))


def _thread_gone(res: dict) -> bool:
    d = str(res.get("description", "")).lower()
    return "thread not found" in d or "topic_deleted" in d or "topic was deleted" in d


def to_channel(db: Session, channel, text: str, markup: dict | None = None,
               video: Path | None = None, thumb: Path | None = None) -> list[tuple[int, int]]:
    """Send to the channel's topic (made if needed) or to the owners.
    Returns [(chat_id, message_id)] of what was sent."""
    out = []
    gid = group_id(db, channel.profile_id)
    targets = [(gid, ensure_topic(db, channel))] if gid else [(o, 0) for o in sorted(env.owner_ids)]
    for chat, thread in targets:
        res = (send_video(chat, video, text, thread, markup, thumb) if video
               else send(chat, text, thread, markup))
        if not res.get("ok") and gid and _thread_gone(res):
            channel.topic_id = 0                       # the topic was deleted: make a new one
            db.commit()
            thread = ensure_topic(db, channel)
            res = (send_video(chat, video, text, thread, markup, thumb) if video
                   else send(chat, text, thread, markup))
        if res.get("ok"):
            out.append((chat, int(res["result"]["message_id"])))
    return out


def to_errors(db: Session, text: str, shot: str | Path | None = None,
              profile_id: int | None = None, markup: dict | None = None) -> None:
    gid = group_id(db, profile_id)
    targets = [(gid, errors_topic(db, profile_id))] if gid else [(o, 0) for o in sorted(env.owner_ids)]
    for chat, thread in targets:
        if shot and Path(shot).exists():
            res = send_photo(chat, Path(shot), text, thread, markup)
            if not res.get("ok") and gid and _thread_gone(res):
                _forget_errors_topic(db, profile_id)
                send_photo(chat, Path(shot), text, errors_topic(db, profile_id), markup)
        else:
            res = send(chat, text, thread, markup)
            if not res.get("ok") and gid and _thread_gone(res):
                _forget_errors_topic(db, profile_id)
                send(chat, text, errors_topic(db, profile_id), markup)


def login_button(account_id: int, text: str = "Войти", *, group: bool = False,
                 profile_id: int | None = None) -> dict | None:
    """In groups open the bot privately before offering the Mini App."""
    if not env.https:
        return None
    if group:
        bot = username()
        return {"inline_keyboard": [[{"text": text, "url": f"https://t.me/{bot}?start=login_{account_id}"}]]} if bot else None
    query = f"login={int(account_id)}"
    if profile_id:
        query += f"&profile={int(profile_id)}"
    return open_button(text, query=query)


def to_owners(text: str, markup: dict | None = None) -> None:
    for o in sorted(env.owner_ids):
        send(o, text, markup=markup)


def queue_button(text: str, channel_id: int = 0, profile_id: int = 0, *, group: bool = False,
                 calendar: str = "") -> dict | None:
    if not env.https:
        return None
    if group:
        bot = username()
        return {"inline_keyboard": [[{"text": text, "url": f"https://t.me/{bot}?start=queue_{channel_id}"}]]} if bot else None
    query = "tab=queue"
    if channel_id and profile_id:
        query += f"&profile={profile_id}&channel={channel_id}"
    markup = open_button(text, query=query)
    if calendar:
        url = app_url(query.replace("tab=queue", "tab=calendar"))
        markup["inline_keyboard"].append([{"text": calendar, "web_app": {"url": url}}])
    return markup


def post_button(post_id: int, text: str, *, group: bool = False) -> dict | None:
    if not env.https:
        return None
    if not group:
        return open_button(text, query=f"tab=queue&post={post_id}")
    bot = username()
    if bot:
        return {"inline_keyboard": [[{"text": text, "url": f"https://t.me/{bot}?start=post_{post_id}"}]]}
    return None
