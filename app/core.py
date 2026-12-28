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
        "start_owner": "<b>ClipFlow</b> работает.\nКаналы, очередь и настройки — в приложении.",
        "start_stranger": "Доступа нет. Твой Telegram ID: <code>{id}</code> — отправь его владельцу.",
        "approve": "Опубликовать", "now": "Сейчас", "edit": "Подпись", "skip": "Пропустить",
        "retry": "Повторить",
        "retry_processing": "Повторить обработку",
        "processing_queued": "Ролик снова в очереди на обработку.",
        "open_post_details": "Открыть карточку ролика",
        "review_post": "Проверить отправку",
        "await_approval": "<b>На одобрение</b> · {account}\n{when}\n\n{caption}",
        "direct_review": "{account} · Открой ролик в Mini App, выбери аудиторию и подтверди прямую публикацию.",
        "draft_caption_note": "Подпись для черновика TikTok вставляется вручную.",
        "approved": "Одобрено · выйдет {when}",
        "skipped": "Пропущено",
        "published": "Вышло · {account}\n{url}",
        "draft_sent": "Черновик отправлен · {account}\nОткрой входящие TikTok, чтобы опубликовать его.",
        "channel_check_video": "<b>Проверка связки · {channel}</b>\n{title}\n\nПосмотри ролик. Отправку черновика в TikTok можно подтвердить в Mini App.",
        "account_review": "<b>{account}</b> на паузе. Проверь уведомления площадки. Возобнови вручную после снятия ограничений, не раньше {until}.\n<code>{error}</code>",
        "failed": "Не вышло · {account}\n{error}",
        "upload_outcome_unknown": "Отправка не подтверждена · {account}\n{error}",
        "edit_prompt": "Ответь на это сообщение новым текстом подписи для поста #{id}.",
        "caption_saved": "Подпись обновлена.",
        "session_expired": "Вход в {account} слетел. Зайди заново: приложение → Аккаунты.",
        "manual_pick": "Куда добавить видео?",
        "approval_wait": "Не все отправки запланированы. Проверь свободное время и очередь канала.",
        "caption_changed": "Подпись уже изменена. Открой карточку заново.",
        "choose_target": "В канале пока нет получателей. Подключи аккаунт, чтобы запланировать отправку.",
        "links_pick": "Видео по ссылкам · {n}\nПропущено при проверке · {skipped}\n\nВыбери канал, чтобы добавить ролики по его расписанию и правилам одобрения.",
        "links_result": "<b>{channel}</b>\nДобавлено · {added}\nПовторов · {repeats}\nНеверных ссылок · {bad}",
        "links_limit": "Отправь до {limit} ссылок за раз. Это сообщение не добавлено.",
        "links_invalid": "Пришли ссылки на отдельные ролики YouTube или TikTok.",
        "links_retry": "Не удалось добавить видео. Нажми на канал ещё раз.",
        "manual_added": "Добавлено в «{channel}». Дальше всё по настройкам канала.",
        "manual_no_channels": "Сначала создай канал в приложении (источник — «Вручную»).",
        "too_big": "Файл больше {mb} МБ — Telegram не отдаёт такие боту. Загрузи его через приложение.",
        "setup_not_forum": "Включи в группе «Темы», потом снова /setup.",
        "setup_no_rights": "Сделай бота администратором с правом «Управление темами», потом снова /setup.",
        "setup_done": "Группа подключена. Под каждый канал создам свою тему.",
        "group_unlinked": "Этот чат не подключён к доступным тебе профилям ClipFlow. Чтобы привязать его, владелец может отправить /setup.",
        "forum_menu": "<b>ClipFlow · Управление</b>\nОчередь, аккаунты и темы подключённых профилей.",
        "forum_topic_menu": "<b>{channel}</b> · {state}\nСюда приходят ролики на одобрение и уведомления этого канала.",
        "forum_queue": "Очередь", "forum_accounts": "Аккаунты", "forum_topics": "Темы",
        "forum_open_queue": "Открыть очередь",
        "calendar": "Календарь публикаций",
        "forum_active": "работает", "forum_paused": "на паузе",
        "forum_pause": "Пауза канала", "forum_resume": "Запустить канал",
        "forum_no_topics": "Тем пока нет. Добавь канал в Mini App или повтори /setup.",
        "forum_no_accounts": "В подключённых профилях пока нет аккаунтов.",
        "forum_use_topic": "Чтобы поставить один канал на паузу, открой его тему и напиши /menu.",
        "forum_no_account": "Аккаунт не найден в профилях этого чата.",
        "forum_login": "Открой личный чат с ботом, чтобы войти в <b>{account}</b>.",
        "bot_account_login": "Открой Mini App, чтобы подключить <b>{account}</b>.",
        "forum_back": "К управлению",
        "forum_account_new": "нужен вход", "forum_account_ok": "подключён",
        "forum_account_cooling": "временная пауза", "forum_account_expired": "вход истёк",
        "forum_account_error": "нужно проверить", "forum_account_checking": "проверяем вход",
        "forum_days": "<b>За 7 дней</b>\nВышло: {posts} · просмотров: {views} · ошибок: {failed}",
        "setup_denied": "Подключать группу может только владелец.",
        "topic_errors": "Ошибки",
        "topic_logs": "Логи",
        "update_ready": "Вышла версия {version}. Обновить можно в приложении: Ещё → Обновления.",
        "no_rights": "Нет прав на это действие.",
        "item_failed": "Не удалось обработать видео {title}",
        "setup_pick_profile": "Для какого профиля эта группа?",
        "cooldown": "<b>{account}</b> на паузе до {until}: несколько ошибок подряд или площадка просит подождать.\n<code>{error}</code>",
        "low_reach": "<b>{account}</b> · У каждого из последних {n} роликов меньше {threshold} просмотров спустя сутки. Проверь аналитику и уведомления площадки. Это не подтверждает блокировку.",
        "reach_drop": "<b>{account}</b> · Изменение медианы просмотров через 24–36 ч по последним {n} роликам составило {change}%. Проверь аналитику площадки.",
        "hold_locked": "Защитная пауза до {until}. Проверь уведомления на площадке.",
        "review_needed": "требуется проверка на площадке",
        "status": "<b>ClipFlow</b>\nЖдут одобрения: {approval}\nВ плане: {scheduled} · следующая {next}\nОбработка: {processing} · отправка: {publishing}\nЧерновики: {draft} · вышло: {published} · ошибок: {failed}",
        "paused_on": "Всё на паузе.", "paused_off": "Работа продолжается.",
        "sign_in": "Войти",
        "group_common": "Общая — для всех остальных",
        "report": "<b>Итоги дня</b>{profile}\nВышло: {published} · ошибок: {failed}\nПросмотров за сутки: {views}\nВ плане: {scheduled} · ждут одобрения: {approval}",
        "unknown": "Не понял. Всё управление — в приложении.",
    },
    "en": {
        "open": "Open",
        "start_owner": "<b>ClipFlow</b> is running.\nChannels, queue and settings are in the app.",
        "start_stranger": "No access. Your Telegram ID: <code>{id}</code> — send it to the owner.",
        "approve": "Publish", "now": "Now", "edit": "Caption", "skip": "Skip",
        "retry": "Retry",
        "retry_processing": "Retry processing",
        "processing_queued": "The video is back in the processing queue.",
        "open_post_details": "Open video details",
        "review_post": "Review upload",
        "await_approval": "<b>Needs approval</b> · {account}\n{when}\n\n{caption}",
        "direct_review": "{account} · Open the video in the Mini App, choose the audience and confirm Direct Post.",
        "draft_caption_note": "Paste the caption manually when editing the TikTok draft.",
        "approved": "Approved · goes out {when}",
        "skipped": "Skipped",
        "published": "Published · {account}\n{url}",
        "draft_sent": "Draft sent · {account}\nOpen your TikTok inbox to finish publishing.",
        "channel_check_video": "<b>Channel check · {channel}</b>\n{title}\n\nReview the video here. You can approve sending a TikTok draft in the Mini App.",
        "account_review": "<b>{account}</b> is paused. Review platform notices. Resume manually once cleared, no earlier than {until}.\n<code>{error}</code>",
        "failed": "Failed · {account}\n{error}",
        "upload_outcome_unknown": "Upload unconfirmed · {account}\n{error}",
        "edit_prompt": "Reply to this message with the new caption for post #{id}.",
        "caption_saved": "Caption updated.",
        "session_expired": "Sign-in to {account} expired. Sign in again: app → Accounts.",
        "manual_pick": "Which channel gets this video?",
        "approval_wait": "Some posts could not be scheduled. Check available slots and the channel queue.",
        "caption_changed": "The caption changed. Reopen the post.",
        "choose_target": "No destination yet. Connect an account to schedule uploads.",
        "links_pick": "Video links · {n}\nSkipped during checks · {skipped}\n\nChoose a channel to use its schedule and approval settings.",
        "links_result": "<b>{channel}</b>\nAdded · {added}\nDuplicates · {repeats}\nInvalid links · {bad}",
        "links_limit": "Send up to {limit} links at once. Nothing was added.",
        "links_invalid": "Send links to individual YouTube or TikTok videos.",
        "links_retry": "Could not add videos. Tap the channel again.",
        "manual_added": "Added to “{channel}”. The channel's settings take it from here.",
        "manual_no_channels": "Create a channel in the app first (source “Manual”).",
        "too_big": "The file is over {mb} MB — Telegram does not hand such files to bots. Upload it in the app.",
        "setup_not_forum": "Turn on Topics in the group, then /setup again.",
        "setup_no_rights": "Make the bot an admin allowed to manage topics, then /setup again.",
        "setup_done": "Group connected. Every channel gets a topic of its own.",
        "group_unlinked": "This chat has no ClipFlow profiles you can access. The owner can run /setup to connect it.",
        "forum_menu": "<b>ClipFlow · Controls</b>\nQueue, accounts and topics for the connected profiles.",
        "forum_topic_menu": "<b>{channel}</b> · {state}\nThis topic receives videos for approval and notifications for this channel.",
        "forum_queue": "Queue", "forum_accounts": "Accounts", "forum_topics": "Topics",
        "forum_open_queue": "Open queue",
        "calendar": "Publishing calendar",
        "forum_active": "active", "forum_paused": "paused",
        "forum_pause": "Pause channel", "forum_resume": "Resume channel",
        "forum_no_topics": "No topics yet. Add a channel in the Mini App or run /setup again.",
        "forum_no_accounts": "The connected profiles have no accounts yet.",
        "forum_use_topic": "To pause one channel, open its topic and run /menu.",
        "forum_no_account": "No matching account in this chat's profiles.",
        "forum_login": "Open the bot's private chat to sign in to <b>{account}</b>.",
        "bot_account_login": "Open the Mini App to connect <b>{account}</b>.",
        "forum_back": "Back to controls",
        "forum_account_new": "sign-in needed", "forum_account_ok": "connected",
        "forum_account_cooling": "temporarily paused", "forum_account_expired": "sign-in expired",
        "forum_account_error": "needs attention", "forum_account_checking": "checking sign-in",
        "forum_days": "<b>Last 7 days</b>\nPublished: {posts} · views: {views} · failed: {failed}",
        "setup_denied": "Only the owner can connect a group.",
        "topic_errors": "Errors",
        "topic_logs": "Logs",
        "update_ready": "Version {version} is out. Update in the app: More → Updates.",
        "no_rights": "You are not allowed to do this.",
        "item_failed": "Could not process the video {title}",
        "setup_pick_profile": "Which profile is this group for?",
        "cooldown": "<b>{account}</b> is paused until {until}: several failures in a row or the site asks to wait.\n<code>{error}</code>",
        "low_reach": "<b>{account}</b> · The last {n} posts each have fewer than {threshold} views after a day. Check analytics and platform notices. Low views alone do not confirm a restriction.",
        "reach_drop": "<b>{account}</b> · Median views at 24–36 h changed by {change}% for the last {n} videos. Check platform analytics.",
        "hold_locked": "Posting is on hold until {until}. Check platform notices.",
        "review_needed": "check platform notices",
        "status": "<b>ClipFlow</b>\nWaiting approval: {approval}\nScheduled: {scheduled} · next {next}\nProcessing: {processing} · uploading: {publishing}\nDrafts: {draft} · published: {published} · failed: {failed}",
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
