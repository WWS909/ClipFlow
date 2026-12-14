"""
The conveyor.

  poll      every channel looks at its source and records new videos (Items);
            the unique (channel, video id) pair means nothing is taken twice
  process   download -> montage -> clips -> one Post per clip and account;
            with approval on the clip goes to the channel's topic with
            buttons, otherwise it gets the next free slot of the schedule
  publish   posts whose time has come go out one by one; failures are retried
            later, a lost sign-in pauses that account and says so
"""

from __future__ import annotations

import hashlib
import re
import shutil
import time
from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.orm import Session, aliased

from . import core, direct, montage, scheduler, sources, tg
from .config import settings as env
from .models import Account, Asset, Channel, ChannelCheck, Clip, Item, Post, Preset, now

PLATFORM_LIMITS = {"tiktok": 2200, "youtube": 5000}
TIKTOK_RECHECK_INTERVAL = 5 * 60
TIKTOK_RECHECK_WINDOW = 24 * 3600
TIKTOK_DRAFT_INTERVAL = 30 * 60
TIKTOK_DRAFT_WINDOW = 7 * 86400
TIKTOK_MANUAL_CHECK_DELAY = 60
SENT_STATUSES = ("published", "draft")
UNAVAILABLE_ACCOUNTS = ("expired", "checking", "error")
_busy = {"process": False, "publish": False}


# ------------------------------------------------------------------ captions
def clean_title(text: str, strip_tags: str) -> str:
    out = text or ""
    for tag in (strip_tags or "").split():
        tag = tag.strip()
        if tag:
            out = re.sub(rf"(?i)(?<!\w){re.escape(tag)}(?!\w)", "", out)
    return re.sub(r"[ \t]{2,}", " ", out).strip()


def hashtags_line(tags: str) -> str:
    words = [w.strip() for w in re.split(r"[\s,]+", tags or "") if w.strip()]
    return " ".join(w if w.startswith("#") else f"#{w}" for w in words)


def build_caption(template: str, *, title: str, description: str = "", hashtags: str = "",
                  part: int = 1, parts: int = 1, channel: str = "", strip_tags: str = "",
                  platform: str = "tiktok") -> str:
    title = clean_title(title, strip_tags)
    description = clean_title(description, strip_tags)
    values = {"title": title, "description": description, "hashtags": hashtags_line(hashtags),
              "channel": channel, "part": str(part), "parts": str(parts),
              "part_label": f"{part}/{parts}" if parts > 1 else ""}
    text = template or "{title}\n\n{hashtags}"
    for key, value in values.items():
        text = text.replace("{" + key + "}", value)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    limit = PLATFORM_LIMITS.get(platform, 2200)
    if len(text) > limit:
        text = text[:limit - 1].rstrip() + "…"
    return text


def youtube_title(caption: str) -> tuple[str, str]:
    """A YouTube title (first line, 100 chars) and the description (all of it)."""
    first = caption.strip().splitlines()[0] if caption.strip() else "Video"
    return first[:100], caption


# ------------------------------------------------------------------ poll
def poll_channel(db: Session, ch: Channel) -> int:
    if ch.source_kind == "manual":
        return 0
    ch.polled_at = now()
    try:
        if ch.source_kind == "youtube":
            if not ch.source_id:
                ch.source_id, title = sources.resolve_youtube(ch.source_ref)
                ch.source_title = ch.source_title or title
            found = sources.poll_youtube(ch.source_id, ch.since, ch.only_shorts)
        elif ch.source_kind == "tiktok":
            found = sources.poll_tiktok(ch.source_ref, ch.since)
        else:
            found = []
        ch.poll_error = ""
    except sources.SourceError as e:
        msg = str(e)[:300]
        if ch.poll_error != msg:
            core.event(db, f"«{ch.name}»: source error — {msg}", "warn", ch.id)
        ch.poll_error = msg
        db.commit()
        return 0
    added = 0
    for f in found:
        exists = db.scalar(select(Item.id).where(Item.channel_id == ch.id, Item.source_vid == f.vid))
        if exists:
            continue
        if ch.max_duration and f.duration and f.duration > ch.max_duration:
            continue
        db.add(Item(channel_id=ch.id, source_vid=f.vid, url=f.url, title=f.title,
                    description=f.description, published_at=f.published_at, duration=f.duration))
        added += 1
    db.commit()
    if added:
        core.event(db, f"«{ch.name}»: new videos — {added}", "info", ch.id)
    return added


def poll_due(db: Session) -> int:
    if core.get(db, "paused") == "1":
        return 0
    total = 0
    t = now()
    for ch in db.scalars(select(Channel).where(Channel.enabled.is_(True))).all():
        if ch.source_kind == "manual":
            continue
        if t - ch.polled_at >= max(2, ch.poll_minutes or 10) * 60:
            total += poll_channel(db, ch)
    return total


def add_manual(db: Session, ch: Channel, file: Path, title: str = "", description: str = "") -> Item:
    vid = f"m{int(time.time() * 1000)}"
    dest = core.media_dir("raw", str(ch.id)) / f"{vid}{file.suffix or '.mp4'}"
    shutil.move(str(file), dest)
    item = Item(channel_id=ch.id, source_vid=vid, title=title or file.stem, description=description,
                published_at=now(), raw_path=str(dest), url="")
    db.add(item)
    db.commit()
    core.event(db, f"«{ch.name}»: video added by hand — {item.title[:80]}", "info", ch.id)
    return item


def add_url(db: Session, ch: Channel, url: str) -> Item:
    m = re.search(r"(?:v=|/shorts/|youtu\.be/|/video/)([\w-]+)", url)
    vid = m.group(1) if m else re.sub(r"\W+", "", url)[-40:]
    existing = db.scalar(select(Item).where(Item.channel_id == ch.id, Item.source_vid == vid))
    if existing:
        return existing
    item = Item(channel_id=ch.id, source_vid=vid, url=url, published_at=now())
    db.add(item)
    db.commit()
    return item


# ------------------------------------------------------------------ process
def assets_map(db: Session, allowed_profiles: list[int] | None = None) -> dict[int, dict]:
    q = select(Asset)
    if allowed_profiles is not None:
        q = q.where(Asset.profile_id.in_(allowed_profiles))
    return {a.id: {"path": a.path, "kind": a.kind} for a in db.scalars(q)}


def _transcriber(cfg: dict):
    if not cfg.get("subtitles", {}).get("enabled"):
        return None
    from . import subtitles
    if not subtitles.available()["whisper"]:
        return None
    return subtitles.transcriber(cfg["subtitles"])


def _tts(cfg: dict):
    intro = cfg.get("intro", {})
    if not (intro.get("enabled") and intro.get("voice")):
        return None
    from . import subtitles
    if not subtitles.available()["tts"]:
        return None
    return subtitles.tts(intro.get("voice_name") or "ru-RU-DmitryNeural")


def process_item(db: Session, item: Item) -> list[Clip]:
    ch = db.get(Channel, item.channel_id)
    if ch is None:
        item.status = "skipped"
        db.commit()
        return []
    item.status = "downloading"
    item.attempts += 1
    db.commit()
    work = core.media_dir("work", str(item.id))
    try:
        if not item.raw_path or not Path(item.raw_path).exists():
            path, info = sources.download(item.url, core.media_dir("raw", str(ch.id)),
                                          core.safe_name(item.source_vid))
            item.raw_path = str(path)
            item.title = item.title or info.get("title") or ""
            item.description = item.description or info.get("description") or ""
            item.duration = float(info.get("duration") or item.duration or 0)
            db.commit()
        if ch.max_duration and item.duration and item.duration > ch.max_duration:
            item.status = "skipped"
            item.error = f"longer than {ch.max_duration}s"
            db.commit()
            return []
        with open(item.raw_path, "rb") as source:
            item.source_sha256 = hashlib.file_digest(source, "sha256").hexdigest()
        item.status = "processing"
        db.commit()
        preset = db.get(Preset, ch.preset_id) if ch.preset_id else None
        cfg = montage.merged(preset.settings if preset else {})
        if cfg["subtitles"].get("enabled") and _transcriber(cfg) is None:
            core.event(db, f"«{ch.name}»: subtitles are on but faster-whisper is not installed",
                       "warn", ch.id)
        outs = montage.render(Path(item.raw_path), work, cfg, title=item.title,
                              assets=assets_map(db), seed=item.id,
                              transcriber=_transcriber(cfg), tts=_tts(cfg))
        clip_dir = core.media_dir("clips", str(item.id))
        clips = []
        for o in outs:
            dest = clip_dir / f"part{o.part}.mp4"
            shutil.move(str(o.path), dest)
            thumb = montage.thumbnail(dest, clip_dir / f"part{o.part}.jpg", 1.0)
            clip = Clip(item_id=item.id, part=o.part, parts=o.parts, path=str(dest),
                        thumb=str(thumb), duration=o.duration, size=dest.stat().st_size,
                        banner_asset=o.banner_asset)
            db.add(clip)
            clips.append(clip)
        item.status = "done"
        item.error = ""
        db.commit()
        shutil.rmtree(work, ignore_errors=True)
    except Exception as e:  # noqa: BLE001 — whatever breaks, the item must not hang
        if not isinstance(e, (sources.SourceError, montage.MontageError, OSError)):
            core.log.exception("processing item %s", item.id)
        shutil.rmtree(work, ignore_errors=True)
        db.rollback()
        item.error = (str(e) or e.__class__.__name__)[:1000]
        if item.attempts >= 3 or isinstance(e, montage.MontageError):
            item.status = "failed"
            db.commit()
            lang = core.lang(db)
            core.event(db, f"«{ch.name}»: video failed — {item.error[:300]}", "error", ch.id)
            tg.to_errors(db, f"<b>{_e(ch.name)}</b>\n" + core.t(lang, "item_failed",
                         title=_e(item.title[:80] or item.source_vid)) + f"\n<code>{_e(item.error[:600])}</code>",
                         profile_id=ch.profile_id, markup={"inline_keyboard": [[
                             {"text": core.t(lang, "retry_processing"), "callback_data": f"ri:{item.id}"}]]})
        else:
            item.status = "new"
            item.retry_at = now() + 600 * item.attempts
        db.commit()
        return []
    make_posts(db, ch, item, clips)
    return clips


def make_posts(db: Session, ch: Channel, item: Item, clips: list[Clip]) -> list[Post]:
    accounts = [a for a in ch.targets]
    if not accounts:
        core.event(db, f"«{ch.name}»: no accounts to publish to — add one in the channel", "warn", ch.id)
        return []
    posts = []
    for clip in clips:
        for acc in accounts:
            if db.scalar(select(Post.id).where(Post.clip_id == clip.id, Post.account_id == acc.id).limit(1)):
                continue                                  # this clip is already on its way there
            if already_on(db, acc.id, item.source_vid, clip.part, item.id, item.source_sha256):
                core.event(db, f"«{ch.name}»: {item.title[:60] or item.source_vid} is already on "
                               f"{_account_label(acc)} — not repeated", "info", ch.id)
                continue
            caption, heading = post_caption(ch, item, clip, acc.platform)
            post = Post(clip_id=clip.id, channel_id=ch.id, account_id=acc.id, caption=caption,
                        youtube_heading=heading,
                        status="approval" if ch.approval or direct.enabled(acc) else "scheduled")
            db.add(post)
            posts.append(post)
        db.commit()
        fresh = [p for p in posts if p.clip_id == clip.id]
        if not fresh:
            continue
        if any(p.status == "approval" for p in fresh):
            ask_approval(db, ch, clip)
        for p in fresh:
            if p.status == "scheduled":
                schedule_post(db, p, ch)
    return posts


def post_caption(ch: Channel, item: Item, clip: Clip, platform: str) -> tuple[str, str]:
    overrides = (ch.options or {}).get("platform_captions") or {}
    values = {"title": item.title, "description": item.description, "hashtags": ch.hashtags,
              "part": clip.part, "parts": clip.parts, "channel": ch.name,
              "strip_tags": ch.strip_tags, "platform": platform}
    if platform == "tiktok":
        return build_caption(overrides.get("tiktok") or ch.caption_template, **values), ""
    description = overrides.get("youtube_description")
    title = overrides.get("youtube_title")
    if not description and not title:
        return build_caption(ch.caption_template, **values), ""
    heading, _ = youtube_title(build_caption(title or ch.caption_template, **values))
    return build_caption(description or ch.caption_template, **values), heading


def backfill_posts(db: Session, ch: Channel, days: int = 3) -> int:
    """Accounts added to a channel later also get its videos of the last days."""
    made = 0
    items = db.scalars(select(Item).where(Item.channel_id == ch.id, Item.status == "done",
                                          Item.created_at >= now() - days * 86400)).all()
    for item in items:
        clips = [c for c in item.clips if Path(c.path).exists()]
        if clips:
            made += len(make_posts(db, ch, item, clips))
    return made


def already_on(db: Session, account_id: int, source_vid: str, part: int, item_id: int,
               digest: str = "", *, sending: bool = False) -> bool:
    """The source or exact file is already booked or delivered to this account."""
    matches = []
    if source_vid and not re.fullmatch(r"m\d{12,}", source_vid):
        matches.append(Item.source_vid == source_vid)
    if digest:
        matches.append(Item.source_sha256 == digest)
    if not matches:
        return False
    states = ("publishing", *SENT_STATUSES) if sending else ("approval", "scheduled", "publishing", *SENT_STATUSES)
    return db.scalar(select(Post.id).join(Clip, Post.clip_id == Clip.id).join(Item, Clip.item_id == Item.id).where(
        Post.account_id == account_id, or_(*matches), Item.id != item_id,
        Clip.part == part, or_(
            Post.status.in_(states),
            and_(Post.status.in_(("failed", "skipped")),
                 or_(Post.needs_review.is_(True), Post.error.ilike("%before retrying.%"))),
        )).limit(1)) is not None


def rolling_cap(acc: Account | None) -> int:
    from . import safety
    caps = (int((acc.options or {}).get("per_day") or 0) if acc else 0, safety.warmup_cap(acc))
    return min((c for c in caps if c > 0), default=0)


def account_schedule(ch: Channel | None, acc: Account | None) -> dict:
    """The channel's schedule tightened by the account's own daily cap and
    its warm-up."""
    sched = dict(ch.schedule or {}) if ch else {}
    cap = rolling_cap(acc)
    if cap:
        cur = int(sched.get("per_day", scheduler.DEFAULT["per_day"]) or 0)
        sched["per_day"] = min(cur, cap) if cur else cap
    return sched


def schedule_post(db: Session, post: Post, ch: Channel | None = None, at: int = 0, *,
                  restart: bool = False, checked: bool = False,
                  choices: dict | None = None, caption: str = "") -> int:
    if post.status not in ("approval", "scheduled", "failed"):
        return 0
    if direct.enabled(post.account) and choices is None and (
            post.status != "scheduled" or not direct.approved(post)):
        return 0
    expected_status, expected_time = post.status, post.scheduled_at
    slot = at or next_post_slot(db, post, ch)
    values = {"scheduled_at": slot, "status": "scheduled"}
    if restart:
        values["attempts"] = 0
    if checked:
        values.update(needs_review=False, error="")
    if choices is not None:
        values.update(direct_options=choices, caption=caption)
    changed = db.execute(update(Post).where(
        Post.id == post.id, Post.status == expected_status, Post.scheduled_at == expected_time,
        Post.caption == post.caption, Post.needs_review == post.needs_review,
    ).values(**values))
    db.commit()
    return slot if changed.rowcount == 1 else 0


def next_post_slot(db: Session, post: Post, ch: Channel | None = None, not_before: int = 0) -> int:
    from . import safety

    ch = ch or db.get(Channel, post.channel_id)
    ts = now()
    booked_q = select(Post).where(Post.account_id == post.account_id, Post.id != post.id,
                                  Post.status.in_(("scheduled", "publishing", *SENT_STATUSES)))
    cutoff = ts - 2 * 86400
    booked = db.scalars(booked_q.where(or_(Post.scheduled_at > cutoff, Post.published_at > cutoff))).all()
    taken = [p.tiktok_sent_at or p.published_at or p.scheduled_at for p in booked]
    taken.extend(db.scalars(select(ChannelCheck.sent_at).where(
        ChannelCheck.account_id == post.account_id, ChannelCheck.sent_at > cutoff)))
    clip = post.clip
    after = max(ts + 60, not_before, post.account.cooldown_until if post.account else 0)
    if clip:
        others = db.scalars(booked_q.join(Clip).where(Clip.item_id == clip.item_id)).all()
        earlier = [p.published_at or p.scheduled_at for p in others if p.clip.part < clip.part]
        after = max(after, max(earlier, default=0) + 60)
        delay = scheduler.normalized(ch.schedule if ch else {})["delay"]
        if delay and clip.item.published_at:
            after = max(after, clip.item.published_at + delay * 60)
    sched = account_schedule(ch, post.account)
    if not_before:
        sched["jitter"] = 0
    slot = scheduler.next_slot(sched, taken, after, core.tz(db), seed=post.id,
                               others=safety.neighbours(db, post.account) if post.account else [],
                               others_gap=safety.SAME_ADDRESS_GAP, strict=bool(not_before),
                               rolling_cap=rolling_cap(post.account))
    if not_before and clip and any(p.clip.part > clip.part and p.scheduled_at <= slot for p in others):
        return 0
    return slot


# ------------------------------------------------------------------ approval
def _e(text: str) -> str:
    import html
    return html.escape(text or "", quote=False)


def approval_markup(lang: str, clip_id: int) -> dict:
    return {"inline_keyboard": [
        [{"text": core.t(lang, "approve"), "callback_data": f"ap:{clip_id}"},
         {"text": core.t(lang, "now"), "callback_data": f"an:{clip_id}"}],
        [{"text": core.t(lang, "edit"), "callback_data": f"ae:{clip_id}"},
         {"text": core.t(lang, "skip"), "callback_data": f"as:{clip_id}"}]]}


def approval_text(db: Session, clip: Clip, posts: list[Post]) -> str:
    lang = core.lang(db)
    accounts = ", ".join(_account_label(p.account) for p in posts)
    part = f" · {clip.part}/{clip.parts}" if clip.parts > 1 else ""
    variants = list(dict.fromkeys((p.account.platform if p.account else "", p.youtube_heading or "", p.caption)
                                 for p in posts))
    if len(variants) == 1 and not variants[0][1]:
        caption = escaped_preview(variants[0][2], 700)
    else:
        rows = []
        for platform, title, caption in variants[:3]:
            label = "TikTok" if platform == "tiktok" else "YouTube"
            excerpt = escaped_preview("\n".join(filter(None, (title, caption))), 550 // max(1, min(3, len(variants))))
            rows.append(f"<b>{label}</b>\n{excerpt}")
        caption = "\n\n".join(rows)
    if any(p.account and p.account.platform == "tiktok" and p.account.method == "api"
           and (p.account.api or {}).get("mode", "inbox") == "inbox" for p in posts):
        caption += "\n\n" + core.t(lang, "draft_caption_note")
    return core.t(lang, "await_approval", account=escaped_preview(accounts, 150) + part,
                  when=f"{clip.duration:.0f} s", caption=caption)


def escaped_preview(text: str, limit: int) -> str:
    parts = []
    length = 0
    for char in text:
        safe = _e(char)
        if length + len(safe) > limit - 1:
            return "".join(parts) + "…"
        parts.append(safe)
        length += len(safe)
    return "".join(parts)


def _account_label(acc: Account | None) -> str:
    if acc is None:
        return "?"
    name = acc.handle or acc.name or f"#{acc.id}"
    return f"{'TikTok' if acc.platform == 'tiktok' else 'YouTube'} {name}"


def ask_approval(db: Session, ch: Channel, clip: Clip) -> None:
    posts = db.scalars(select(Post).where(Post.clip_id == clip.id, Post.status == "approval")).all()
    for post in posts:
        if direct.enabled(post.account) and not post.tg_message:
            ask_direct(db, ch, post)
    posts = [p for p in posts if not direct.enabled(p.account)]
    if not posts:
        return
    sent = tg.to_channel(db, ch, approval_text(db, clip, posts),
                         approval_markup(core.lang(db), clip.id), video=Path(clip.path),
                         thumb=Path(clip.thumb) if clip.thumb else None)
    if sent:
        chat, msg = sent[0]
        for p in posts:
            p.tg_chat, p.tg_message = chat, msg
        db.commit()


def ask_direct(db: Session, ch: Channel, post: Post) -> None:
    lang = core.lang(db)
    clip = post.clip
    markup = tg.post_button(post.id, core.t(lang, "review_post"),
                            group=bool(tg.group_id(db, ch.profile_id)))
    sent = tg.to_channel(db, ch, core.t(lang, "direct_review", account=_e(_account_label(post.account))),
                         markup, video=Path(clip.path), thumb=Path(clip.thumb) if clip.thumb else None)
    if sent:
        post.tg_chat, post.tg_message = sent[0]
        db.commit()


def approve_clip(db: Session, clip_id: int, at_once: bool = False) -> list[Post]:
    posts = db.scalars(select(Post).where(Post.clip_id == clip_id, Post.status == "approval")).all()
    posts = [p for p in posts if schedule_post(db, p, at=now() if at_once else 0)]
    if posts:
        core.event(db, f"Clip #{clip_id} approved" + (" — now" if at_once else ""), "info",
                   posts[0].channel_id)
    return posts


def skip_clip(db: Session, clip_id: int) -> int:
    ids = [p.id for p in db.scalars(select(Post).where(Post.clip_id == clip_id))
           if not direct.enabled(p.account)]
    changed = db.execute(update(Post).where(
        Post.id.in_(ids), Post.status.in_(("approval", "scheduled"))
    ).values(status="skipped"))
    db.commit()
    return changed.rowcount


def set_caption(db: Session, clip_id: int, caption: str) -> int:
    posts = db.scalars(select(Post).where(Post.clip_id == clip_id,
                                          Post.status.in_(("approval", "scheduled", "failed")))).all()
    posts = [p for p in posts if not direct.enabled(p.account)]
    for p in posts:
        p.caption = caption[:PLATFORM_LIMITS.get(p.account.platform if p.account else "tiktok", 2200)]
    db.commit()
    return len(posts)


# ------------------------------------------------------------------ publish
def waiting_for_part():
    current = aliased(Clip)
    earlier = aliased(Clip)
    previous_post = aliased(Post)
    return (select(previous_post.id).select_from(current)
            .join(earlier, earlier.item_id == current.item_id)
            .join(previous_post, previous_post.clip_id == earlier.id)
            .where(current.id == Post.clip_id, earlier.part < current.part,
                   previous_post.account_id == Post.account_id,
                   previous_post.status.in_(("approval", "scheduled", "publishing", "failed")))
            .correlate(Post).exists())


def publish_post(db: Session, post: Post) -> bool:
    from . import browser, safety, uploaders
    db.refresh(post)
    if post.status != "scheduled" or post.scheduled_at > now():
        return False
    acc = db.get(Account, post.account_id)
    ch = db.get(Channel, post.channel_id, populate_existing=True)
    clip = db.get(Clip, post.clip_id)
    lang = core.lang(db)
    if ch is None or not ch.enabled:
        return False
    if acc is None or clip is None or not Path(clip.path).exists():
        post.status = "failed"
        post.error = "the file or the account is gone"
        db.commit()
        return False
    db.refresh(acc)
    if (acc.paused or acc.status in UNAVAILABLE_ACCOUNTS or safety.cooling(acc)
            or browser.login_in_progress(acc.id)):
        return False
    if direct.enabled(acc) and not direct.approved(post):
        changed = db.execute(update(Post).where(
            Post.id == post.id, Post.status == "scheduled", Post.scheduled_at == post.scheduled_at
        ).values(status="approval", scheduled_at=0, direct_options={}))
        db.commit()
        if changed.rowcount and ch:
            ask_direct(db, ch, post)
        return False
    if post.direct_options and not direct.enabled(acc):
        db.execute(update(Post).where(
            Post.id == post.id, Post.status == "scheduled", Post.scheduled_at == post.scheduled_at
        ).values(status="failed", needs_review=True, direct_options={},
                 error="TikTok delivery method changed. Review the destination."))
        db.commit()
        return False
    item = clip.item
    if already_on(db, acc.id, item.source_vid, clip.part, item.id, item.source_sha256, sending=True):
        changed = db.execute(update(Post).where(
            Post.id == post.id, Post.status == "scheduled", Post.scheduled_at == post.scheduled_at
        ).values(status="skipped", error="Duplicate source or identical file on this account"))
        db.commit()
        if changed.rowcount:
            core.event(db, f"{_account_label(acc)}: duplicate #{post.id} skipped", "warn", ch.id, post.id)
        return False
    if defer_for_posting_limits(db, post, ch, acc):
        return False
    claimed = db.execute(update(Post).where(
        Post.id == post.id, Post.status == "scheduled", Post.scheduled_at <= now(),
        Post.caption == post.caption, ~waiting_for_part(),
    ).values(status="publishing", attempts=Post.attempts + 1, tiktok_publish_id="",
             tiktok_check_at=0, tiktok_check_until=0, tiktok_sent_at=0, tiktok_checked_at=0))
    db.commit()
    if claimed.rowcount != 1:
        return False
    db.refresh(post)
    shot = core.debug_dir() / f"post{post.id}_{post.attempts}.png"
    title, caption = (youtube_title(post.caption) if acc.platform == "youtube" else ("", post.caption))
    if acc.platform == "youtube" and post.youtube_heading:
        title = post.youtube_heading
    options = dict(ch.options if ch else {})
    options.update(acc.options or {})
    if direct.enabled(acc):
        options.update(post.direct_options)

    def remember_tiktok_submission(publish_id: str) -> None:
        post.tiktok_publish_id = publish_id
        post.tiktok_check_at = now()
        post.tiktok_check_until = now() + TIKTOK_RECHECK_WINDOW
        db.commit()

    job = uploaders.Job(path=Path(clip.path), caption=caption, title=title, options=options,
                        shot=shot, duration=clip.duration, on_tiktok_submit=remember_tiktok_submission)
    try:
        try:
            if acc.method == "api" and acc.platform == "tiktok" and core.get(db, "tiktok_pull") == "1":
                from .api import sign
                if not env.https or env.tunnel_metrics_url:
                    raise uploaders.UploadError("Check the verified TikTok URL domain", retry=False)
                job.pull_url = env.public_url.rstrip("/") + sign("clip", str(clip.id), hours=2)
            res = uploaders.publish(acc, job)
        except uploaders.UploadError:
            raise
        except Exception as e:  # noqa: BLE001 — the remote side may already have the file
            core.log.exception("publishing post %s", post.id)
            raise uploaders.UploadError(f"{type(e).__name__}: upload interrupted. Check before retrying.",
                                        uncertain=True) from e
    except uploaders.SessionExpired as e:
        post.status = "scheduled"
        post.scheduled_at = now() + 1800
        post.attempts = max(0, post.attempts - 1)
        post.error = str(e)
        if acc.status != "expired":
            acc.status, acc.status_note = "expired", str(e)[:300]
            core.event(db, f"{_account_label(acc)}: sign-in expired", "error", post.channel_id, post.id)
            tg.to_errors(db, core.t(lang, "session_expired", account=_e(_account_label(acc))), e.shot,
                         profile_id=acc.profile_id,
                         markup=tg.login_button(acc.id, core.t(lang, "sign_in"),
                                                group=bool(tg.group_id(db, acc.profile_id)),
                                                profile_id=acc.profile_id))
        db.commit()
        return False
    except uploaders.UploadError as e:
        post.error = str(e)[:1000]
        if post.error == "TikTok: auth_removed":
            acc.status, acc.status_note = "expired", post.error
            db.commit()
        post.needs_review = e.uncertain
        if not e.uncertain:
            post.tiktok_check_at = 0
        post.debug_shot = e.shot or ""
        max_attempts = core.get_int(db, "max_attempts", 3)
        cooled = safety.on_failure(db, acc, post.error, e.shot, retry_after=e.retry_after)
        if cooled and e.uncertain and post.tiktok_publish_id:
            post.tiktok_check_until = max(post.tiktok_check_until, acc.cooldown_until + TIKTOK_RECHECK_WINDOW)
        if cooled and e.retry and (safety.COOL_WORDS.search(post.error) or acc.paused):
            post.attempts = max(0, post.attempts - 1)
        if (e.retry and acc.hold_reason != "review" and post.attempts < max_attempts
                and not (safety.locked(acc) and (acc.options or {}).get("rests", 0) >= max_attempts)):
            post.status = "scheduled"
            post.scheduled_at = max(now() + 900 * post.attempts,
                                    acc.cooldown_until + 600 if cooled else 0)
            core.event(db, f"{_account_label(acc)}: try {post.attempts} failed — {post.error[:200]}",
                       "warn", post.channel_id, post.id)
        else:
            post.status = "failed"
            db.commit()
            outcome = "upload unconfirmed" if post.needs_review else "not published"
            core.event(db, f"{_account_label(acc)}: {outcome} — {post.error[:300]}", "error",
                       post.channel_id, post.id)
            profile_id = ch.profile_id if ch else acc.profile_id
            tg.to_errors(db, f"<b>{_e(ch.name if ch else '')}</b>\n" + core.t(
                lang, "upload_outcome_unknown" if post.needs_review else "failed",
                account=_e(_account_label(acc)), error=_e(post.error[:600])), e.shot,
                profile_id=profile_id, markup=tg.post_button(
                    post.id, core.t(lang, "review_post" if post.needs_review else "open_post_details"),
                    group=bool(tg.group_id(db, profile_id))))
        db.commit()
        return False
    record_publication(db, post, res)
    if shot.exists():
        shot.unlink(missing_ok=True)
    return True


def record_publication(db: Session, post: Post, res, *, recovered: bool = False) -> None:
    from . import safety
    acc = post.account
    ch = db.get(Channel, post.channel_id)
    lang = core.lang(db)
    post.status = "draft" if res.draft else "published"
    ts = now()
    post.published_at = ts
    post.remote_url = res.url
    if acc.platform == "youtube" and ch:
        post.track_reach = (ch.options or {}).get("visibility", "public") == "public"
    elif acc.platform == "tiktok" and acc.method == "api":
        post.track_reach = bool(res.url)
    post.error = res.note
    post.needs_review = False
    post.tiktok_check_at = post.tiktok_check_until = 0
    if res.draft and post.tiktok_publish_id:
        post.tiktok_sent_at = ts
        post.tiktok_check_at = ts + TIKTOK_DRAFT_INTERVAL
        post.tiktok_check_until = ts + TIKTOK_DRAFT_WINDOW
    if not recovered:
        acc.status = "ok"
        acc.fails = 0
    db.commit()
    # Each clean post shrinks the backoff a step; a flaky day doesn't
    # leave the account on a day-long rest forever.
    if not recovered:
        safety.on_success_reset_rests(db, acc)
    event = "draft sent" if res.draft else f"published {res.url}".strip()
    core.event(db, f"{_account_label(acc)}: {event}", "ok", post.channel_id, post.id)
    if ch is not None and (res.draft or core.get(db, "notify_published") == "1"):
        tg.to_channel(db, ch, core.t(lang, "draft_sent" if res.draft else "published", account=_e(_account_label(acc)),
                                     url=res.url or _e(res.note)))


def checking_tiktok(post: Post) -> bool:
    return bool(post.status == "failed" and post.tiktok_publish_id and post.tiktok_check_at
                and post.tiktok_check_until > now())


def can_check_tiktok(post: Post, ts: int) -> bool:
    acc = post.account
    return bool(post.status in ("failed", "draft") and post.tiktok_publish_id
                and post.tiktok_check_at and post.tiktok_check_until > ts and acc
                and acc.platform == "tiktok" and acc.method == "api")


def reconcile_tiktok(db: Session) -> None:
    ts = now()
    post = db.scalar(select(Post).join(Account, Post.account_id == Account.id).where(
        Post.status.in_(("failed", "draft")), Post.tiktok_publish_id != "",
        Post.tiktok_check_at > 0, Post.tiktok_check_at <= ts, Post.tiktok_check_until > ts,
        Account.platform == "tiktok", Account.method == "api",
        Account.cooldown_until <= ts, Account.paused.is_(False), Account.status.not_in(UNAVAILABLE_ACCOUNTS)
    ).order_by(Post.status.desc(), Post.tiktok_check_at, Post.id).limit(1))
    if post is not None:
        check_tiktok_status(db, post)


def check_tiktok_status(db: Session, post: Post, *, manual: bool = False) -> str:
    from . import safety
    from .uploaders import SessionExpired, UploadError, tiktok_api

    db.refresh(post)
    ts = now()
    if not can_check_tiktok(post, ts):
        return "unavailable"
    acc = db.get(Account, post.account_id, populate_existing=True)
    if acc is None or acc.platform != "tiktok" or acc.method != "api":
        return "unavailable"
    if acc.status == "expired":
        return "sign_in"
    if acc.paused or acc.cooldown_until > ts:
        return "paused"
    if manual and post.tiktok_checked_at and post.tiktok_checked_at + TIKTOK_MANUAL_CHECK_DELAY > ts:
        return "wait"
    if not manual and post.tiktok_check_at > ts:
        return "wait"
    was_draft = post.status == "draft"
    ident = post.tiktok_publish_id
    expected_status = post.status
    check_at = ts + (TIKTOK_DRAFT_INTERVAL if was_draft else TIKTOK_RECHECK_INTERVAL)
    claimed = db.execute(update(Post).where(
        Post.id == post.id, Post.status == expected_status, Post.tiktok_publish_id == ident,
        Post.tiktok_check_at == post.tiktok_check_at,
        Post.tiktok_checked_at == post.tiktok_checked_at,
        Post.tiktok_check_until > ts,
    ).values(tiktok_check_at=check_at, tiktok_checked_at=ts))
    db.commit()
    if claimed.rowcount != 1:
        return "unavailable"
    try:
        status = tiktok_api.publish_status(acc, ident)
    except SessionExpired as e:
        acc.status, acc.status_note = "expired", str(e)[:300]
        db.commit()
        return "sign_in"
    except UploadError as e:
        if safety.hold_kind(str(e)):
            safety.on_failure(db, acc, str(e), retry_after=e.retry_after)
            # Do not let the protective pause consume the original status-check window.
            post.tiktok_check_until = max(post.tiktok_check_until, acc.cooldown_until + TIKTOK_RECHECK_WINDOW)
            db.commit()
            return "paused"
        return "error"
    db.refresh(post)
    if (post.status != expected_status or post.tiktok_publish_id != ident
            or post.tiktok_check_at != check_at or post.tiktok_check_until <= now()):
        return "unavailable"
    if status.get("status") == "FAILED":
        reason = str(status.get("fail_reason") or "upload failed")[:400]
        post.error = "TikTok: " + reason
        post.needs_review = False
        post.tiktok_check_at = post.tiktok_check_until = 0
        if reason == "auth_removed":
            acc.status, acc.status_note = "expired", post.error[:300]
        db.commit()
        if safety.hold_kind(post.error):
            safety.on_failure(db, acc, post.error)
        return "draft_closed" if was_draft else "failed"
    else:
        result = tiktok_api.status_result(status, ident)
        if result and (not was_draft or not result.draft):
            record_publication(db, post, result, recovered=True)
            return "draft" if result.draft else "published"
    return "inbox" if status.get("status") == "SEND_TO_USER_INBOX" else "pending"


def defer_for_posting_limits(db: Session, post: Post, ch: Channel | None, acc: Account) -> bool:
    slot = posting_limit_until(db, ch, acc, seed=post.id)
    if not slot:
        return False
    db.execute(update(Post).where(
        Post.id == post.id, Post.status == "scheduled", Post.scheduled_at == post.scheduled_at,
    ).values(scheduled_at=slot))
    db.commit()
    return True


def sent_times(db: Session, acc: Account, earliest: int) -> list[int]:
    sent_at = func.coalesce(func.nullif(Post.tiktok_sent_at, 0), Post.published_at)
    recent = list(db.scalars(select(sent_at).where(
        Post.account_id == acc.id, Post.status.in_(SENT_STATUSES),
        sent_at >= earliest
    )).all())
    recent.extend(db.scalars(select(ChannelCheck.sent_at).where(
        ChannelCheck.account_id == acc.id, ChannelCheck.sent_at >= earliest)))
    return sorted(recent)


def posting_limit_until(db: Session, ch: Channel | None, acc: Account, seed: int = 0) -> int:
    schedule = account_schedule(ch, acc)
    limits = scheduler.normalized(schedule)
    ts = now()
    tz = core.tz(db)
    local = datetime.fromtimestamp(ts, tz)
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
    gap = limits["gap"] * 60
    earliest = min(int(midnight.timestamp()), ts - gap, ts - 86400)
    recent = sent_times(db, acc, earliest)
    cap = rolling_cap(acc)
    today = sum(stamp >= midnight.timestamp() for stamp in recent)
    after = max(ts, max(recent, default=0) + gap, scheduler.rolling_block(recent, ts, cap))
    if limits["per_day"] and today >= limits["per_day"]:
        after = max(after, int((midnight + timedelta(days=1)).timestamp()))
    return scheduler.next_slot(schedule, recent, after, tz, seed=seed, rolling_cap=cap) if after > ts else 0


def due_posts(db: Session) -> list[Post]:
    """Posts whose time has come, on accounts that can publish (a paused or
    signed-out account does not hold up the others)."""
    return list(db.scalars(select(Post).join(Account, Post.account_id == Account.id).join(Channel).where(
        Post.status == "scheduled", Post.scheduled_at <= now(),
        Channel.enabled.is_(True), ~waiting_for_part(),
        Account.paused.is_(False), Account.status.not_in(UNAVAILABLE_ACCOUNTS), Account.cooldown_until <= now())
        .order_by(Post.scheduled_at, Post.id).limit(20)).all())


def next_item(db: Session) -> Item | None:
    return db.scalar(select(Item).join(Channel).where(
        Item.status == "new", Item.retry_at <= now(), Channel.enabled.is_(True))
        .order_by(Item.published_at, Item.id).limit(1))


def retry_item(db: Session, item: Item, statuses=("failed",)) -> bool:
    result = db.execute(update(Item).where(Item.id == item.id, Item.status.in_(statuses))
                        .values(status="new", attempts=0, retry_at=0, error=""))
    db.commit()
    return result.rowcount == 1


def post_needs_review(post: Post) -> bool:
    return bool(post.needs_review or "before retrying." in (post.error or "").lower())


def recover(db: Session) -> None:
    """Retry interrupted local work. A remote submission may already exist."""
    for item in db.scalars(select(Item).where(Item.status.in_(("downloading", "processing")))).all():
        item.status = "new"
    for post in db.scalars(select(Post).where(Post.status == "publishing")).all():
        post.status = "failed"
        post.needs_review = True
        post.error = "Publishing was interrupted. Check the platform before retrying."
    for post in db.scalars(select(Post).where(Post.status == "published", Post.remote_url == "",
                                             Post.error == "in the TikTok inbox: publish it from the app")).all():
        post.status = "draft"
    ts = now()
    db.execute(update(Post).where(
        Post.status == "draft", Post.tiktok_publish_id != "", Post.tiktok_sent_at == 0,
        Post.published_at > ts - TIKTOK_DRAFT_WINDOW,
    ).values(tiktok_sent_at=Post.published_at, tiktok_check_at=ts,
             tiktok_check_until=Post.published_at + TIKTOK_DRAFT_WINDOW))
    for acc in db.scalars(select(Account).where(Account.status == "checking")).all():
        acc.status, acc.status_note = "error", "Check the account to confirm the saved session"
    db.commit()


def cleanup(db: Session) -> int:
    """Raw downloads and finished clips older than keep_days are deleted
    (the records stay, so the history and the no-repeat check keep working)."""
    days = max(1, core.get_int(db, "keep_days", 7))
    limit = now() - days * 86400
    removed = 0
    for item in db.scalars(select(Item).where(Item.created_at < limit, Item.status.in_(
            ("done", "failed", "skipped")))).all():
        pending = db.scalar(select(Post.id).join(Clip).where(
            Clip.item_id == item.id, Post.status.in_(("approval", "scheduled", "publishing"))).limit(1))
        if pending:
            continue
        if item.raw_path and Path(item.raw_path).exists():
            Path(item.raw_path).unlink(missing_ok=True)
            removed += 1
        for clip in item.clips:
            for p in (clip.path, clip.thumb):
                if p and Path(p).exists():
                    Path(p).unlink(missing_ok=True)
                    removed += 1
    for f in core.debug_dir().glob("*.png"):
        if f.stat().st_mtime < limit:
            f.unlink(missing_ok=True)
    return removed


def free_space_mb() -> int:
    try:
        return int(shutil.disk_usage(env.data_dir).free / 1048576)
    except OSError:
        return 0
