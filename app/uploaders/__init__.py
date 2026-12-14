"""
Publishing a finished clip to an account.

  tiktok / web   TikTok Studio in the server's browser (public right away;
                 against TikTok's rules — an account can be limited or banned)
  tiktok / api   the official Content Posting API: direct post (private only
                 until TikTok audits your app) or a draft in the TikTok inbox
  youtube / web  YouTube Studio in the server's browser
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable


class UploadError(Exception):
    def __init__(self, message: str, shot: str = "", retry: bool = True, *, uncertain: bool = False,
                 retry_after: int = 0):
        super().__init__(message)
        self.shot = shot
        self.retry = retry and not uncertain
        self.uncertain = uncertain
        self.retry_after = retry_after


class SessionExpired(UploadError):
    def __init__(self, message: str = "sign-in expired", shot: str = ""):
        super().__init__(message, shot, retry=False)


@dataclass
class Job:
    path: Path
    caption: str
    title: str = ""               # YouTube: the title line
    options: dict = field(default_factory=dict)
    shot: Path | None = None      # where to save a screenshot on failure
    duration: float = 0
    pull_url: str = ""
    on_tiktok_submit: Callable[[str], None] | None = None


@dataclass
class Result:
    url: str = ""
    remote_id: str = ""
    note: str = ""
    draft: bool = False


def publish(account, job: Job) -> Result:
    if account.platform == "tiktok" and account.method == "api":
        from . import tiktok_api
        return tiktok_api.publish(account, job)
    if account.platform == "tiktok":
        from . import tiktok_web
        return tiktok_web.publish(account, job)
    if account.platform == "youtube":
        from . import youtube_web
        return youtube_web.publish(account, job)
    raise UploadError(f"unknown platform {account.platform}", retry=False)


def check(account) -> tuple[bool, str]:
    """(signed in?, handle or the reason) for the account."""
    if account.platform == "tiktok" and account.method == "api":
        from . import tiktok_api
        return tiktok_api.check(account)
    if account.platform == "tiktok":
        from . import tiktok_web
        return tiktok_web.check(account)
    if account.platform == "youtube":
        from . import youtube_web
        return youtube_web.check(account)
    return False, "unknown platform"


def split_hashtags(caption: str) -> tuple[str, list[str]]:
    """The caption text and the hashtags at its end (typed one by one so the
    site turns them into real tags)."""
    import re
    lines = caption.rstrip().splitlines()
    tags: list[str] = []
    while lines:
        words = lines[-1].split()
        if words and all(re.fullmatch(r"#[\wЀ-ӿ]+", w) for w in words):
            tags = [w[1:] for w in words] + tags
            lines.pop()
            continue
        break
    return "\n".join(lines).rstrip(), tags
