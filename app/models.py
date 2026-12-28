"""
Tables.

  Account   a TikTok or YouTube account videos are published to
  Channel   a route: one source (YouTube channel, TikTok profile, manual)
            -> one or more accounts, with its own schedule, captions,
            approval mode and montage preset. Gets its own forum topic.
  Item      one video found at the source (unique per channel: no repeats)
  Clip      a finished file made from an item (an item cut into parts
            gives several clips)
  Post      one clip on one account: waiting approval, scheduled,
            published, failed
  Preset    montage settings (banner, logo, subtitles, parts, ...)
  Asset     an uploaded picture, video or sound used by presets
  Member    a team member and their role
  Event     the history shown in the app and sent to the errors topic
  Setting   key-value settings edited in the app
  Profile   a separate set of accounts/channels/presets (a brand, a project)
"""

from __future__ import annotations

import time

from sqlalchemy import (JSON, BigInteger, Boolean, Float, ForeignKey, Integer, String, Text,
                        UniqueConstraint)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .db import Base


def now() -> int:
    return int(time.time())


class Profile(Base):
    """A separate set of accounts, channels, presets and files — one per
    brand or project — with its own Telegram group if wanted."""
    __tablename__ = "profiles"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(80), default="")
    color: Mapped[str] = mapped_column(String(9), default="#d4ff3a")
    group_id: Mapped[int] = mapped_column(BigInteger, default=0)       # own forum group, 0 = the common one
    errors_topic: Mapped[int] = mapped_column(Integer, default=0)
    logs_topic: Mapped[int] = mapped_column(Integer, default=0)       # "Logs" topic for info/ok events
    hashtags: Mapped[str] = mapped_column(String(500), default="")  # default for new channels
    sort: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[int] = mapped_column(Integer, default=now)


class Setting(Base):
    __tablename__ = "settings"
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text, default="")


class Account(Base):
    __tablename__ = "accounts"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    profile_id: Mapped[int | None] = mapped_column(ForeignKey("profiles.id", ondelete="SET NULL"),
                                                  nullable=True, index=True)
    platform: Mapped[str] = mapped_column(String(16))             # tiktok | youtube
    method: Mapped[str] = mapped_column(String(16), default="web")  # web | api
    name: Mapped[str] = mapped_column(String(120), default="")
    handle: Mapped[str] = mapped_column(String(120), default="")   # @name seen after login
    proxy: Mapped[str] = mapped_column(String(300), default="")    # http://user:pass@host:port
    status: Mapped[str] = mapped_column(String(16), default="new")  # new | ok | expired | error
    status_note: Mapped[str] = mapped_column(String(300), default="")
    checked_at: Mapped[int] = mapped_column(Integer, default=0)
    # TikTok API tokens and options (method=api)
    api: Mapped[dict] = mapped_column(JSON, default=dict)
    # Per-account options: own_brand (mark promotion of own business), daily cap
    options: Mapped[dict] = mapped_column(JSON, default=dict)
    paused: Mapped[bool] = mapped_column(Boolean, default=False)
    cooldown_until: Mapped[int] = mapped_column(Integer, default=0)   # paused for a while after failures
    hold_reason: Mapped[str] = mapped_column(String(24), default="")
    hold_since: Mapped[int] = mapped_column(Integer, default=0)
    fails: Mapped[int] = mapped_column(Integer, default=0)            # failed posts in a row
    created_at: Mapped[int] = mapped_column(Integer, default=now)


class Preset(Base):
    __tablename__ = "presets"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    profile_id: Mapped[int | None] = mapped_column(ForeignKey("profiles.id", ondelete="SET NULL"),
                                                  nullable=True, index=True)
    name: Mapped[str] = mapped_column(String(120), default="")
    settings: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[int] = mapped_column(Integer, default=now)


class Asset(Base):
    __tablename__ = "assets"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    profile_id: Mapped[int | None] = mapped_column(ForeignKey("profiles.id", ondelete="SET NULL"),
                                                  nullable=True, index=True)
    name: Mapped[str] = mapped_column(String(200), default="")
    kind: Mapped[str] = mapped_column(String(16))                 # image | video | audio | font
    path: Mapped[str] = mapped_column(String(500))
    width: Mapped[int] = mapped_column(Integer, default=0)
    height: Mapped[int] = mapped_column(Integer, default=0)
    duration: Mapped[float] = mapped_column(Float, default=0)
    size: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[int] = mapped_column(Integer, default=now)


class ChannelTarget(Base):
    __tablename__ = "channel_targets"
    channel_id: Mapped[int] = mapped_column(ForeignKey("channels.id", ondelete="CASCADE"),
                                            primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id", ondelete="CASCADE"),
                                            primary_key=True)


class Channel(Base):
    __tablename__ = "channels"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    profile_id: Mapped[int | None] = mapped_column(ForeignKey("profiles.id", ondelete="SET NULL"),
                                                  nullable=True, index=True)
    name: Mapped[str] = mapped_column(String(120), default="")
    source_kind: Mapped[str] = mapped_column(String(16))           # youtube | tiktok | manual
    source_ref: Mapped[str] = mapped_column(String(300), default="")  # URL / @handle
    source_id: Mapped[str] = mapped_column(String(120), default="")   # resolved channel id
    source_title: Mapped[str] = mapped_column(String(200), default="")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    approval: Mapped[bool] = mapped_column(Boolean, default=True)
    # Videos published before this moment are not taken (no archive dump).
    since: Mapped[int] = mapped_column(Integer, default=now)
    only_shorts: Mapped[bool] = mapped_column(Boolean, default=True)
    max_duration: Mapped[int] = mapped_column(Integer, default=0)   # seconds, 0 = any
    poll_minutes: Mapped[int] = mapped_column(Integer, default=10)
    polled_at: Mapped[int] = mapped_column(Integer, default=0)
    poll_error: Mapped[str] = mapped_column(String(300), default="")
    caption_template: Mapped[str] = mapped_column(Text, default="{title}\n\n{hashtags}")
    hashtags: Mapped[str] = mapped_column(String(500), default="")
    strip_tags: Mapped[str] = mapped_column(String(200), default="#shorts #short")
    preset_id: Mapped[int | None] = mapped_column(ForeignKey("presets.id", ondelete="SET NULL"),
                                                  nullable=True)
    # {"windows": ["10:00-13:00", "18:00-22:00"], "per_day": 3, "gap": 90, "jitter": 15}
    schedule: Mapped[dict] = mapped_column(JSON, default=dict)
    # YouTube targets: visibility and "made for kids"
    options: Mapped[dict] = mapped_column(JSON, default=dict)
    topic_id: Mapped[int] = mapped_column(Integer, default=0)       # Telegram forum topic
    created_at: Mapped[int] = mapped_column(Integer, default=now)

    targets = relationship("Account", secondary="channel_targets", lazy="selectin")


class Item(Base):
    __tablename__ = "items"
    __table_args__ = (UniqueConstraint("channel_id", "source_vid", name="uq_item_source"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    channel_id: Mapped[int] = mapped_column(ForeignKey("channels.id", ondelete="CASCADE"), index=True)
    source_vid: Mapped[str] = mapped_column(String(120))           # video id at the source
    url: Mapped[str] = mapped_column(String(500), default="")
    title: Mapped[str] = mapped_column(String(500), default="")
    description: Mapped[str] = mapped_column(Text, default="")
    published_at: Mapped[int] = mapped_column(Integer, default=0)
    duration: Mapped[float] = mapped_column(Float, default=0)
    # new -> downloading -> processing -> done | failed | skipped
    status: Mapped[str] = mapped_column(String(16), default="new", index=True)
    source_sha256: Mapped[str] = mapped_column(String(64), default="")
    raw_path: Mapped[str] = mapped_column(String(500), default="")
    error: Mapped[str] = mapped_column(Text, default="")
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    retry_at: Mapped[int] = mapped_column(Integer, default=0)
    # Failed preparation or upload extends retention without changing the next retry.
    last_attempt_at: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[int] = mapped_column(Integer, default=now)

    clips = relationship("Clip", back_populates="item", cascade="all, delete-orphan",
                         order_by="Clip.part")


class Clip(Base):
    __tablename__ = "clips"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    item_id: Mapped[int] = mapped_column(ForeignKey("items.id", ondelete="CASCADE"), index=True)
    part: Mapped[int] = mapped_column(Integer, default=1)
    parts: Mapped[int] = mapped_column(Integer, default=1)
    path: Mapped[str] = mapped_column(String(500))
    thumb: Mapped[str] = mapped_column(String(500), default="")
    duration: Mapped[float] = mapped_column(Float, default=0)
    size: Mapped[int] = mapped_column(Integer, default=0)
    banner_asset: Mapped[int] = mapped_column(Integer, default=0)   # which banner variant it got
    created_at: Mapped[int] = mapped_column(Integer, default=now)

    item = relationship("Item", back_populates="clips")


class ChannelCheck(Base):
    """One manual end-to-end check, separate from the publication queue."""
    __tablename__ = "channel_checks"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    channel_id: Mapped[int] = mapped_column(ForeignKey("channels.id", ondelete="CASCADE"), index=True)
    started_by: Mapped[int] = mapped_column(BigInteger)
    account_id: Mapped[int | None] = mapped_column(ForeignKey("accounts.id", ondelete="SET NULL"),
                                                  nullable=True, index=True)
    url: Mapped[str] = mapped_column(String(100))
    stage: Mapped[str] = mapped_column(String(16), default="queued", index=True)
    error: Mapped[str] = mapped_column(String(400), default="")
    failed_at: Mapped[str] = mapped_column(String(16), default="")
    telegram_url: Mapped[str] = mapped_column(String(160), default="")
    created_ms: Mapped[int] = mapped_column(BigInteger, default=lambda: time.time_ns() // 1_000_000)
    sent_at: Mapped[int] = mapped_column(Integer, default=0)


class Post(Base):
    __tablename__ = "posts"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    clip_id: Mapped[int] = mapped_column(ForeignKey("clips.id", ondelete="CASCADE"), index=True)
    channel_id: Mapped[int] = mapped_column(ForeignKey("channels.id", ondelete="CASCADE"), index=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.id", ondelete="CASCADE"), index=True)
    caption: Mapped[str] = mapped_column(Text, default="")
    youtube_heading: Mapped[str] = mapped_column(String(100), default="")
    # approval -> scheduled -> publishing -> published | draft | failed | skipped
    status: Mapped[str] = mapped_column(String(16), default="scheduled", index=True)
    scheduled_at: Mapped[int] = mapped_column(Integer, default=0, index=True)
    # A user explicitly chose "Now". An interrupted job must not reuse that
    # choice hours later, outside the channel's publication windows.
    immediate_until: Mapped[int] = mapped_column(Integer, default=0)
    published_at: Mapped[int] = mapped_column(Integer, default=0)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str] = mapped_column(Text, default="")
    remote_url: Mapped[str] = mapped_column(String(500), default="")
    needs_review: Mapped[bool] = mapped_column(Boolean, default=False)
    direct_options: Mapped[dict] = mapped_column(JSON, default=dict)
    track_reach: Mapped[bool] = mapped_column(Boolean, default=True)
    tiktok_publish_id: Mapped[str] = mapped_column(String(160), default="")
    tiktok_check_at: Mapped[int] = mapped_column(Integer, default=0)
    tiktok_check_until: Mapped[int] = mapped_column(Integer, default=0)
    tiktok_checked_at: Mapped[int] = mapped_column(Integer, default=0)
    tiktok_sent_at: Mapped[int] = mapped_column(Integer, default=0)
    debug_shot: Mapped[str] = mapped_column(String(500), default="")
    views: Mapped[int] = mapped_column(Integer, default=0)
    likes: Mapped[int] = mapped_column(Integer, default=0)
    comments: Mapped[int] = mapped_column(Integer, default=0)
    # Bit 1 = views, 2 = likes, 4 = comments. A measured zero is meaningful.
    metrics_known: Mapped[int] = mapped_column(Integer, default=0)
    # A failed fetch has its own timestamp. A zero view count needs a real observation.
    stats_attempt_at: Mapped[int] = mapped_column(Integer, default=0)
    day_views: Mapped[int] = mapped_column(Integer, default=-1)
    stats_at: Mapped[int] = mapped_column(Integer, default=0)
    tg_chat: Mapped[int] = mapped_column(BigInteger, default=0)      # the approval message
    tg_message: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[int] = mapped_column(Integer, default=now)

    clip = relationship("Clip", lazy="joined")
    account = relationship("Account", lazy="joined")


class Member(Base):
    __tablename__ = "members"
    tg_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    name: Mapped[str] = mapped_column(String(120), default="")
    role: Mapped[str] = mapped_column(String(16), default="editor")  # admin | editor | viewer
    profiles: Mapped[list] = mapped_column(JSON, default=list)       # [] = every profile
    created_at: Mapped[int] = mapped_column(Integer, default=now)


class Event(Base):
    __tablename__ = "events"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    at: Mapped[int] = mapped_column(Integer, default=now, index=True)
    level: Mapped[str] = mapped_column(String(8), default="info")   # info | ok | warn | error
    channel_id: Mapped[int] = mapped_column(Integer, default=0)
    post_id: Mapped[int] = mapped_column(Integer, default=0)
    text: Mapped[str] = mapped_column(Text, default="")


class ClipExport(Base):
    """A private edit of a finished clip. Never a publication or queue destination."""
    __tablename__ = "clip_exports"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    clip_id: Mapped[int] = mapped_column(ForeignKey("clips.id", ondelete="CASCADE"), index=True)
    editor_id: Mapped[int] = mapped_column(BigInteger, index=True)
    settings: Mapped[dict] = mapped_column(JSON)
    source_stamp: Mapped[str] = mapped_column(String(128))
    status: Mapped[str] = mapped_column(String(16), default="queued", index=True)
    error: Mapped[str] = mapped_column(String(24), default="")
    info: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[int] = mapped_column(Integer, default=now)
    expires_at: Mapped[int] = mapped_column(Integer, index=True)
