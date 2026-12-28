"""
Background jobs: one small loop per job, the work in a worker thread so the
web server stays responsive while ffmpeg or a browser is busy. Heavy jobs
(montage, publishing) run one at a time.
"""

from __future__ import annotations

import asyncio
import threading
import time

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import channel_checks, core, edits, pipeline, safety, tg
from .db import SessionLocal
from .models import Account, now

STATE: dict[str, dict] = {}
_locks = {"work": threading.Lock(), "publish": threading.Lock(), "accounts": threading.Lock()}
CURRENT: dict[str, str] = {"work": "", "publish": ""}


def _run(fn) -> None:
    name = fn.__name__
    db = SessionLocal()
    started = time.time()
    try:
        fn(db)
        STATE[name] = {"at": int(started), "ms": int((time.time() - started) * 1000), "error": ""}
    except Exception as e:  # noqa: BLE001 — a job must never die
        core.log.exception("job %s failed", name)
        STATE[name] = {"at": int(started), "ms": int((time.time() - started) * 1000),
                       "error": (str(e) or e.__class__.__name__)[:200]}
    finally:
        db.close()


async def _every(seconds: int, fn, delay: int = 5) -> None:
    await asyncio.sleep(delay)
    while True:
        await asyncio.to_thread(_run, fn)
        await asyncio.sleep(seconds)


def start() -> list[asyncio.Task]:
    from .config import settings as env
    jobs = [
        (30, job_poll, 10),
        (8, job_work, 15),
        (3, job_edits, 2),
        (15, job_publish, 20),
        (6 * 3600, job_accounts, 120),
        (6 * 3600, job_cleanup, 600),
        (3600, job_updates, 60),
        (7 * 86400, job_ytdlp, 1800),
        (900, job_stats, 300),
        (300, job_report, 90),
    ]
    if env.tunnel_metrics_url:
        jobs.append((30, job_tunnel, 3))
    return [asyncio.create_task(_every(sec, fn, d)) for sec, fn, d in jobs]


def job_poll(db: Session) -> None:
    pipeline.poll_due(db)


def job_work(db: Session) -> None:
    if not _locks["work"].acquire(blocking=False):
        return
    try:
        item = pipeline.next_item(db) if core.get(db, "paused") != "1" else None
        if item is not None:
            CURRENT["work"] = f"{item.id}"
            pipeline.process_item(db, item)
        channel_checks.prepare_next(db)
    finally:
        CURRENT["work"] = ""
        _locks["work"].release()


def job_edits(db: Session) -> None:
    # Share the montage worker to avoid starting a second FFmpeg render on a small VPS.
    if not _locks["work"].acquire(blocking=False):
        return
    try:
        edits.run_one(db)
    finally:
        _locks["work"].release()


def job_publish(db: Session) -> None:
    if not _locks["publish"].acquire(blocking=False):
        return
    failures = []
    try:
        _step(db, failures, "TikTok status", pipeline.reconcile_tiktok)
        _step(db, failures, "Draft check", channel_checks.send_next)
        if core.get(db, "paused") != "1":
            due = [(p.id, p) for p in pipeline.due_posts(db)]
            for pid, post in due:
                CURRENT["publish"] = str(pid)
                _step(db, failures, f"Post #{pid}", pipeline.publish_post, post)
                if core.get(db, "paused") == "1":
                    break
        if failures:
            raise RuntimeError(", ".join(failures))
    finally:
        CURRENT["publish"] = ""
        _locks["publish"].release()


def _step(db: Session, failures: list[str], label: str, fn, *args) -> None:
    """An isolated failure stays visible to the job monitor without starving the queue."""
    try:
        fn(db, *args)
    except Exception as exc:
        db.rollback()
        core.log.exception("Worker step %s failed", label)
        failures.append(f"{label} ({type(exc).__name__})")


def check_post_status(db: Session, post) -> str:
    if not _locks["publish"].acquire(blocking=False):
        return "busy"
    try:
        return pipeline.check_tiktok_status(db, post, manual=True)
    finally:
        _locks["publish"].release()


def check_account(db: Session, acc: Account) -> tuple[bool, str]:
    from . import browser, uploaders
    with _locks["accounts"]:
        db.refresh(acc)
        if safety.locked(acc):
            return False, core.t(core.lang(db), "hold_locked", until=core.fmt_time(acc.cooldown_until, db))
        try:
            ok, note = uploaders.check(acc)
        except browser.BrowserError as e:
            ok, note = False, str(e)
    if not ok and safety.hold_kind(note):
        acc.checked_at = now()
        db.commit()
        safety.on_failure(db, acc, note)
        return False, note
    acc.checked_at = now()
    if ok:
        acc.status, acc.status_note = "ok", ""
        if note:
            acc.handle = note
    else:
        was = acc.status
        acc.status, acc.status_note = ("expired" if "expired" in note or "not signed" in note
                                       or "connect" in note else "error"), note[:300]
        if was == "ok" and acc.status == "expired":
            tg.to_errors(db, core.t(core.lang(db), "session_expired",
                                    account=pipeline._account_label(acc)), profile_id=acc.profile_id,
                         markup=tg.login_button(acc.id, core.t(core.lang(db), "sign_in"),
                                                group=bool(tg.group_id(db, acc.profile_id)),
                                                profile_id=acc.profile_id))
    db.commit()
    return ok, note


def job_accounts(db: Session) -> None:
    failures = []
    due = [(a.id, a) for a in db.scalars(select(Account).where(
        Account.paused.is_(False), Account.status.in_(("ok", "error")),
        Account.cooldown_until <= now(), Account.checked_at < now() - 12 * 3600))]
    for aid, acc in due:
        _step(db, failures, f"Account #{aid}", check_account, acc)
    if failures:
        raise RuntimeError(", ".join(failures))


def job_cleanup(db: Session) -> None:
    edits.cleanup(db)
    pipeline.cleanup(db)
    channel_checks.cleanup(db)


def job_updates(db: Session) -> None:
    from . import updates
    updates.tick(db)


def job_ytdlp(db: Session) -> None:
    from . import sources
    try:
        version = sources.update_ytdlp()
        core.event(db, f"yt-dlp updated: {version}")
    except Exception as e:  # noqa: BLE001
        core.event(db, f"yt-dlp update failed: {str(e)[:200]}", "warn")


def job_stats(db: Session) -> None:
    from . import stats
    stats.refresh(db)


def job_report(db: Session) -> None:
    from . import stats
    stats.daily_report(db)


def job_tunnel(db: Session) -> None:
    tg.follow_tunnel(db)
