"""Manual checks of a channel without adding anything to its publishing queue."""

from __future__ import annotations

import html
import re
import shutil
import time
from pathlib import Path
from urllib.parse import urlsplit

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from . import core, montage, pipeline, safety, sources, tg
from .config import settings as env
from .models import Account, Channel, ChannelCheck, Preset, now
from .uploaders import Job, SessionExpired, UploadError, tiktok_api

PREPARING = ("queued", "download", "montage", "telegram")
ACTIVE = (*PREPARING, "ready", "approved", "tiktok")
MAX_AGE = 86400


def expiry_cutoff() -> int:
    return time.time_ns() // 1_000_000 - MAX_AGE * 1000


def shorts_url(value: str) -> str:
    link = urlsplit(value.strip())
    vid = re.fullmatch(r"/shorts/([A-Za-z0-9_-]{11})/?", link.path)
    if not vid or link.scheme != "https" or link.netloc.lower() not in (
            "youtube.com", "www.youtube.com", "m.youtube.com"):
        raise ValueError("Use a YouTube Shorts link, for example https://www.youtube.com/shorts/…")
    return f"https://www.youtube.com/shorts/{vid.group(1)}"


def workdir(check: ChannelCheck) -> Path:
    return env.data_dir / "media" / "channel_checks" / check.id


def claim(db: Session, check: ChannelCheck, before: str, after: str, **values) -> bool:
    changed = db.execute(update(ChannelCheck).where(
        ChannelCheck.id == check.id, ChannelCheck.stage == before
    ).values(stage=after, **values)).rowcount
    db.commit()
    return changed == 1


def next_check(db: Session, stage: str) -> ChannelCheck | None:
    return db.scalar(select(ChannelCheck).where(ChannelCheck.stage == stage)
                     .order_by(ChannelCheck.created_ms, ChannelCheck.id).limit(1))


def fail(db: Session, check: ChannelCheck, message: str, *, step: str | None = None) -> None:
    check.failed_at, check.stage, check.error = step or check.stage, "failed", message[:400]
    db.commit()


def prepare_next(db: Session) -> None:
    check = next_check(db, "queued")
    if check is None or not claim(db, check, "queued", "download"):
        return
    folder = workdir(check)
    scratch = folder / "work"
    ident = check.id
    keep_clip = False
    try:
        channel = db.get(Channel, check.channel_id)
        if channel is None:
            return
        source, info = sources.download(check.url, scratch, "source")
        duration = float(info.get("duration") or montage.probe(source).duration or 0)
        if duration > min(180, channel.max_duration or 180):
            raise sources.SourceError("The sample is longer than the channel or Shorts limit")
        if not claim(db, check, "download", "montage"):
            return
        preset = db.get(Preset, channel.preset_id) if channel.preset_id else None
        config = montage.merged(preset.settings if preset else {})
        title = str(info.get("title") or "Shorts")[:180]
        transcriber, tts = pipeline._transcriber(config), pipeline._tts(config)
        if config["subtitles"].get("enabled") and transcriber is None:
            raise montage.MontageError("The preset needs faster-whisper for subtitles")
        if config["intro"].get("enabled") and config["intro"].get("voice") and tts is None:
            raise montage.MontageError("The preset needs edge-tts for the intro voice")
        outputs = montage.render(source, scratch, config, title=title, assets=pipeline.assets_map(db),
                                 seed=int(check.id[:8], 16), transcriber=transcriber, tts=tts, first_part_only=True)
        if not outputs:
            raise montage.MontageError("The preset did not produce a video")
        clip = folder / "draft.mp4"
        shutil.move(outputs[0].path, clip)
        if not claim(db, check, "montage", "telegram"):
            return
        db.refresh(channel)
        gid = tg.group_id(db, channel.profile_id)
        topic = tg.ensure_topic(db, channel) if gid else 0
        if not topic:
            fail(db, check, "Connect a Telegram group with topics and run /setup there")
            return
        size_limit = 50 if "api.telegram.org" in env.tg_api_base else 2000
        if not 0 < clip.stat().st_size <= size_limit * 1024 * 1024:
            fail(db, check, f"The test video exceeds the Telegram upload limit ({size_limit} MB)")
            return
        caption = core.t(core.lang(db), "channel_check_video", channel=html.escape(channel.name),
                         title=html.escape(title))
        result = tg.send_video(gid, clip, caption, thread=topic)
        if not result.get("ok") and tg._thread_gone(result):
            channel.topic_id = 0
            db.commit()
            topic = tg.ensure_topic(db, channel)
            if topic:
                result = tg.send_video(gid, clip, caption, thread=topic)
        if not result.get("ok"):
            fail(db, check, str(result.get("description") or "Telegram did not accept the video"))
            return
        message_id = int((result.get("result") or {}).get("message_id") or 0)
        url = tg.topic_link(gid, topic)
        if url and message_id:
            url += f"/{message_id}"
        keep_clip = claim(db, check, "telegram", "ready", telegram_url=url)
    except (sources.SourceError, montage.MontageError) as e:
        fail(db, check, str(e))
    except Exception as e:
        db.rollback()
        core.log.warning("channel check failed during preparation: %s", type(e).__name__)
        if db.get(ChannelCheck, ident):
            fail(db, check, "The check could not finish this step")
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
        if not keep_clip:
            shutil.rmtree(folder, ignore_errors=True)


def target_problem(db: Session, channel: Channel, account: Account | None) -> str:
    if (account is None or account.platform != "tiktok" or account.method != "api"
            or not any(target.id == account.id for target in channel.targets)
            or not (account.api or {}).get("access_token")):
        return "Choose a connected TikTok API account linked to this channel"
    if account.paused or safety.cooling(account) or account.status in pipeline.UNAVAILABLE_ACCOUNTS:
        return "Check the TikTok account or wait for its pause to end"
    available = pipeline.posting_limit_until(db, channel, account)
    if available:
        return f"The account can accept another draft after {core.fmt_time(available, db)}"
    return ""


def send_next(db: Session) -> None:
    check = next_check(db, "approved")
    if check is None or not claim(db, check, "approved", "tiktok"):
        return
    folder = workdir(check)
    clip = folder / "draft.mp4"
    ident = check.id
    keep_clip = False
    account = db.get(Account, check.account_id) if check.account_id else None
    try:
        channel = db.get(Channel, check.channel_id)
        if channel is None:
            return
        if not clip.exists() or check.created_ms < expiry_cutoff():
            fail(db, check, "The sample expired. Run the check again.")
            return
        problem = target_problem(db, channel, account)
        if problem:
            keep_clip = claim(db, check, "tiktok", "ready", error=problem, failed_at="tiktok")
            return
        result = tiktok_api.publish(account, Job(path=clip, caption=""), inbox_only=True)
        if not result.draft:
            raise UploadError("TikTok did not confirm an inbox draft. Check TikTok before retrying.")
        claim(db, check, "tiktok", "done", sent_at=now())
    except SessionExpired as e:
        account.status, account.status_note = "expired", str(e)[:300]
        fail(db, check, str(e))
    except UploadError as e:
        fail(db, check, str(e))
        safety.on_failure(db, account, str(e), retry_after=e.retry_after)
    except Exception as e:
        db.rollback()
        core.log.warning("channel check failed at TikTok: %s", type(e).__name__)
        if db.get(ChannelCheck, ident):
            fail(db, check, "The upload result is unknown. Check the TikTok inbox before retrying.")
    finally:
        if not keep_clip:
            shutil.rmtree(folder, ignore_errors=True)


def recover(db: Session) -> None:
    checks = db.scalars(select(ChannelCheck).where(
        ChannelCheck.stage.in_(("download", "montage", "telegram", "tiktok")))).all()
    for check in checks:
        message = ("The server restarted during upload. Check the TikTok inbox before retrying."
                   if check.stage == "tiktok" else "The server restarted during preparation. Run the check again.")
        fail(db, check, message)
        shutil.rmtree(workdir(check), ignore_errors=True)


def cleanup(db: Session) -> None:
    for check in db.scalars(select(ChannelCheck).where(
            ChannelCheck.created_ms < expiry_cutoff(),
            ChannelCheck.stage.in_(("queued", "ready", "approved")))).all():
        if claim(db, check, check.stage, "failed", failed_at="tiktok" if check.telegram_url else "download",
                 error="The sample expired. Run the check again."):
            shutil.rmtree(workdir(check), ignore_errors=True)
    parent = env.data_dir / "media" / "channel_checks"
    for folder in parent.glob("*"):
        if folder.is_dir() and folder.stat().st_mtime < now() - MAX_AGE and db.get(ChannelCheck, folder.name) is None:
            shutil.rmtree(folder, ignore_errors=True)
