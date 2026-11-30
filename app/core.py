"""Small shared pieces: key-value settings, the event log, file places, texts."""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from .config import settings as env
from .models import Event, Setting, now

log = logging.getLogger("relay")

DEFAULTS = {
    "timezone": "",                 # empty = TZ from .env
    "group_id": "0",                # Telegram forum group
    "errors_topic": "0",
    "keep_days": "7",               # downloaded and finished files are removed after
    "max_attempts": "3",            # publishing tries before a post is marked failed
    "lang": "",                     # empty = DEFAULT_LANG
    "paused": "0",                  # everything stopped
    "notify_published": "1",
    "update_notified": "",
    "report_hour": "21",            # the daily report, local time; -1 = none
}


# ------------------------------------------------------------------ settings
def get(db: Session, key: str, default: str | None = None) -> str:
    row = db.get(Setting, key)
    if row is not None:
        return row.value
    return DEFAULTS.get(key, "") if default is None else default


def get_int(db: Session, key: str, default: int = 0) -> int:
    try:
        return int(get(db, key, str(default)) or default)
    except ValueError:
        return default


def put(db: Session, key: str, value) -> None:
    row = db.get(Setting, key)
    value = value if isinstance(value, str) else json.dumps(value)
    if row is None:
        db.add(Setting(key=key, value=value))
    else:
        row.value = value
    db.commit()


def tz(db: Session | None = None) -> ZoneInfo:
    name = (get(db, "timezone") if db is not None else "") or env.timezone
    try:
        return ZoneInfo(name)
    except Exception:  # noqa: BLE001 — a wrong name in settings must not stop anything
        return ZoneInfo("UTC")


def lang(db: Session | None = None) -> str:
    value = (get(db, "lang") if db is not None else "") or env.default_lang
    return "en" if value.startswith("en") else "ru"


def fmt_time(ts: int, db: Session | None = None) -> str:
    if not ts:
        return "—"
    return datetime.fromtimestamp(ts, tz(db)).strftime("%d.%m %H:%M")


# ------------------------------------------------------------------ events
def event(db: Session, text: str, level: str = "info", channel_id: int = 0,
          post_id: int = 0) -> Event:
    row = Event(text=text[:4000], level=level, channel_id=channel_id, post_id=post_id, at=now())
    db.add(row)
    db.commit()
    (log.warning if level in ("warn", "error") else log.info)("%s", text)
    # Mirror to the Telegram Logs topic for ok/info/warn so a returning
    # person has a scrollable timeline without opening the mini-app. Errors
    # go to the Errors topic through to_errors as before.
    if level in ("ok", "info", "warn"):
        try:
            from . import tg
            profile_id = None
            if channel_id:
                from .models import Channel
                ch = db.get(Channel, channel_id)
                if ch is not None:
                    profile_id = ch.profile_id
            tg.to_logs(db, f"{'⚠️ ' if level == 'warn' else ''}{text}"[:3500],
                       profile_id=profile_id)
        except Exception:  # noqa: BLE001 — the log tail must not break the caller
            pass
    return row


# ------------------------------------------------------------------ files
def media_dir(*parts: str) -> Path:
    path = env.data_dir.joinpath("media", *parts)
    path.mkdir(parents=True, exist_ok=True)
    return path


def sessions_dir() -> Path:
    path = env.data_dir / "sessions"
    path.mkdir(parents=True, exist_ok=True)
    return path


def debug_dir() -> Path:
    path = env.data_dir / "debug"
    path.mkdir(parents=True, exist_ok=True)
    return path


def safe_name(text: str, limit: int = 60) -> str:
    text = re.sub(r"[^\w\-. ]+", "", text, flags=re.UNICODE).strip().replace(" ", "_")
    return (text or "file")[:limit]


# ------------------------------------------------------------------ texts
TEXTS = {
    "ru": {
        "open": "Открыть",
        "start_owner": "<b>ShortsRelay</b> работает.\nКаналы, очередь и настройки — в приложении.",
        "start_stranger": "Доступа нет. Твой Telegram ID: <code>{id}</code> — отправь его владельцу.",
        "approve": "Опубликовать", "now": "Сейчас", "edit": "Подпись", "skip": "Пропустить",
        "retry": "Повторить",
        "await_approval": "<b>На одобрение</b> · {account}\n{when}\n\n{caption}",
        "approved": "Одобрено · выйдет {when}",
        "skipped": "Пропущено",
        "published": "Вышло · {account}\n{url}",
        "draft_sent": "Черновик отправлен · {account}\nОткрой входящие TikTok, чтобы опубликовать его.",
        "account_review": "<b>{account}</b> на паузе. Проверь аккаунт на площадке и возобнови очередь вручную.\n<code>{error}</code>",
        "failed": "Не вышло · {account}\n{error}",
        "edit_prompt": "Ответь на это сообщение новым текстом подписи для поста #{id}.",
        "caption_saved": "Подпись обновлена.",
        "session_expired": "Вход в {account} слетел. Зайди заново: приложение → Аккаунты.",
        "manual_pick": "Куда добавить видео?",
        "manual_added": "Добавлено в «{channel}». Дальше всё по настройкам канала.",
        "manual_no_channels": "Сначала создай канал в приложении (источник — «Вручную»).",
        "too_big": "Файл больше {mb} МБ — Telegram не отдаёт такие боту. Загрузи его через приложение.",
        "setup_not_forum": "Включи в группе «Темы», потом снова /setup.",
        "setup_no_rights": "Сделай бота администратором с правом «Управление темами», потом снова /setup.",
        "setup_done": "Группа подключена. Под каждый канал создам свою тему.",
        "setup_denied": "Подключать группу может только владелец.",
        "topic_errors": "Ошибки",
        "topic_logs": "Логи",
        "group_help": "/status — что сейчас\n/list — аккаунты и их статус\n/stats — итоги за 7 дней\n/pause, /resume — остановить/запустить публикации\n/login <id> — вход в аккаунт (ссылка в приложение)\n/resumeacc <id> — снять паузу/откат с аккаунта",
        "update_ready": "Вышла версия {version}. Обновить можно в приложении: Ещё → Обновления.",
        "no_rights": "Нет прав на это действие.",
        "item_failed": "Не удалось обработать видео {title}",
        "setup_pick_profile": "Для какого профиля эта группа?",
        "cooldown": "<b>{account}</b> на паузе до {until}: несколько ошибок подряд или площадка просит подождать.\n<code>{error}</code>",
        "low_reach": "<b>{account}</b>: последние {n} поста почти никто не видел. Похоже на теневой бан — сделай перерыв и посмотри аккаунт вручную.",
        "status": "<b>ShortsRelay</b>\nЖдут одобрения: {approval}\nВ плане: {scheduled} · следующая {next}\nВышло: {published} · ошибок: {failed}",
        "paused_on": "Всё на паузе.", "paused_off": "Работа продолжается.",
        "sign_in": "Войти",
        "group_common": "Общая — для всех остальных",
        "report": "<b>Итоги дня</b>{profile}\nВышло: {published} · ошибок: {failed}\nПросмотров за сутки: {views}\nВ плане: {scheduled} · ждут одобрения: {approval}",
        "unknown": "Не понял. Всё управление — в приложении.",
    },
    "en": {
        "open": "Open",
        "start_owner": "<b>ShortsRelay</b> is running.\nChannels, queue and settings are in the app.",
        "start_stranger": "No access. Your Telegram ID: <code>{id}</code> — send it to the owner.",
        "approve": "Publish", "now": "Now", "edit": "Caption", "skip": "Skip",
        "retry": "Retry",
        "await_approval": "<b>Needs approval</b> · {account}\n{when}\n\n{caption}",
        "approved": "Approved · goes out {when}",
        "skipped": "Skipped",
        "published": "Published · {account}\n{url}",
        "draft_sent": "Draft sent · {account}\nOpen your TikTok inbox to finish publishing.",
        "account_review": "<b>{account}</b> is paused. Check the account on the platform, then manually resume the queue.\n<code>{error}</code>",
        "failed": "Failed · {account}\n{error}",
        "edit_prompt": "Reply to this message with the new caption for post #{id}.",
        "caption_saved": "Caption updated.",
        "session_expired": "Sign-in to {account} expired. Sign in again: app → Accounts.",
        "manual_pick": "Which channel gets this video?",
        "manual_added": "Added to “{channel}”. The channel's settings take it from here.",
        "manual_no_channels": "Create a channel in the app first (source “Manual”).",
        "too_big": "The file is over {mb} MB — Telegram does not hand such files to bots. Upload it in the app.",
        "setup_not_forum": "Turn on Topics in the group, then /setup again.",
        "setup_no_rights": "Make the bot an admin allowed to manage topics, then /setup again.",
        "setup_done": "Group connected. Every channel gets a topic of its own.",
        "setup_denied": "Only the owner can connect a group.",
        "topic_errors": "Errors",
        "topic_logs": "Logs",
        "group_help": "/status — what's running now\n/list — accounts and health\n/stats — 7-day totals\n/pause, /resume — stop or resume publishing\n/login <id> — sign in to an account (deeplink to the app)\n/resumeacc <id> — lift cool-down/pause on an account",
        "update_ready": "Version {version} is out. Update in the app: More → Updates.",
        "no_rights": "You are not allowed to do this.",
        "item_failed": "Could not process the video {title}",
        "setup_pick_profile": "Which profile is this group for?",
        "cooldown": "<b>{account}</b> is paused until {until}: several failures in a row or the site asks to wait.\n<code>{error}</code>",
        "low_reach": "<b>{account}</b>: almost nobody saw the last {n} posts. Looks like a shadow ban — take a break and check the account by hand.",
        "status": "<b>ShortsRelay</b>\nWaiting approval: {approval}\nScheduled: {scheduled} · next {next}\nPublished: {published} · failed: {failed}",
        "paused_on": "Everything is paused.", "paused_off": "Work goes on.",
        "sign_in": "Sign in",
        "group_common": "Common — for all the others",
        "report": "<b>The day</b>{profile}\nPublished: {published} · failed: {failed}\nViews in a day: {views}\nScheduled: {scheduled} · waiting approval: {approval}",
        "unknown": "Not understood. Everything is managed in the app.",
    },
}


def t(lang_code: str, key: str, **kw) -> str:
    text = TEXTS.get(lang_code, TEXTS["ru"]).get(key) or TEXTS["ru"].get(key, key)
    try:
        return text.format(**kw)
    except (KeyError, IndexError):
        return text


def now_ts() -> int:
    return now()
