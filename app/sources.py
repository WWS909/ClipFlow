"""
Where videos come from and how they are downloaded.

  YouTube  the channel's RSS feed gives the newest videos with dates (no key,
           no quota); with "Shorts only" the /shorts tab says which are Shorts.
  TikTok   the profile through yt-dlp.
  Manual   files sent to the bot or uploaded in the app.

Downloading is yt-dlp. YouTube changes often, so yt-dlp is kept up to date in
data/.ytdlp (a weekly job and a button in the app) without rebuilding.
"""

from __future__ import annotations

import math
import os
import re
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from itertools import islice
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx

from .config import settings as env

YTDLP_DIR = env.data_dir / ".ytdlp"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/130.0 Safari/537.36")


def use_fresh_ytdlp() -> None:
    """Prefer the yt-dlp kept in data/ over the one in the image."""
    if YTDLP_DIR.exists() and str(YTDLP_DIR) not in sys.path:
        sys.path.insert(0, str(YTDLP_DIR))


use_fresh_ytdlp()


class SourceError(Exception):
    pass


@dataclass
class Found:
    vid: str
    url: str
    title: str = ""
    description: str = ""
    published_at: int = 0
    duration: float = 0
    extra: dict = field(default_factory=dict)


# ------------------------------------------------------------------ yt-dlp
def _ydl_opts(extra: dict | None = None) -> dict:
    opts = {"quiet": True, "no_warnings": True, "noprogress": True, "socket_timeout": 30,
            "retries": 3, "extractor_retries": 2, "http_headers": {"User-Agent": UA}}
    if env.download_proxy:
        opts["proxy"] = env.download_proxy
    cookies = env.data_dir / "download_cookies.txt"
    if cookies.exists():
        opts["cookiefile"] = str(cookies)
    opts.update(extra or {})
    return opts


def _ydl(extra: dict | None = None):
    try:
        import yt_dlp
    except ImportError as e:
        raise SourceError("yt-dlp is not installed") from e
    return yt_dlp.YoutubeDL(_ydl_opts(extra))


def ytdlp_version() -> str:
    try:
        import yt_dlp
        return yt_dlp.version.__version__
    except Exception:  # noqa: BLE001
        return ""


def update_ytdlp() -> str:
    """pip install the newest yt-dlp into data/.ytdlp. Returns the version."""
    YTDLP_DIR.mkdir(parents=True, exist_ok=True)
    res = subprocess.run([sys.executable, "-m", "pip", "install", "--quiet", "--upgrade",
                          "--no-cache-dir", "--target", str(YTDLP_DIR), "yt-dlp[default]"],
                         capture_output=True, text=True, timeout=600)
    if res.returncode != 0:
        raise SourceError("pip: " + (res.stderr or res.stdout)[-400:])
    out = subprocess.run([sys.executable, "-c", "import yt_dlp;print(yt_dlp.version.__version__)"],
                         capture_output=True, text=True, timeout=60,
                         env={**os.environ, "PYTHONPATH": str(YTDLP_DIR)})
    return out.stdout.strip()


def _clean_error(e: Exception) -> str:
    text = re.sub(r"\x1b\[[0-9;]*m", "", str(e)).replace("ERROR: ", "")
    if "Sign in to confirm" in text or "not a bot" in text:
        return ("YouTube asks to sign in (server IP). Add download cookies or a proxy: "
                "app → More → Settings → Downloads")
    return text.strip()[:400]


def _source_ref(ref: str, domain: str) -> str:
    ref = re.split(r"[?#]", ref.strip(), maxsplit=1)[0].rstrip("/")
    if re.match(rf"^(?:www\.|m\.)?{re.escape(domain)}/", ref, re.I):
        ref = "https://" + ref
    if not ref.lstrip("@"):
        raise SourceError("Give the channel link or @name")
    return ref


def _flat_entries(url: str, limit: int) -> list[dict]:
    """Consume lazy playlists inside the extractor context, including any errors."""
    try:
        with _ydl({"extract_flat": True, "playlistend": limit, "skip_download": True}) as ydl:
            info = ydl.extract_info(url, download=False)
            if not isinstance(info, dict) or info.get("entries") is None:
                raise SourceError("Could not read the video list. Check the channel link.")
            return [x for x in islice(info["entries"], limit) if isinstance(x, dict) and x.get("id")]
    except SourceError:
        raise
    except Exception as e:  # noqa: BLE001
        raise SourceError(_clean_error(e)) from e


# ------------------------------------------------------------------ YouTube
YT_ID = re.compile(r"(?:v=|/shorts/|youtu\.be/|/live/)([\w-]{11})")


def youtube_url(ref: str) -> str:
    ref = _source_ref(ref, "youtube.com")
    if re.fullmatch(r"UC[\w-]{22}", ref):
        return f"https://www.youtube.com/channel/{ref}"
    if not re.match(r"^https?://", ref, re.I):
        return f"https://www.youtube.com/@{ref.lstrip('@')}"
    return ref


def resolve_youtube(ref: str) -> tuple[str, str]:
    """(channel id UC..., title) of a channel URL / @handle."""
    url = youtube_url(ref)
    m = re.search(r"/channel/(UC[\w-]{22})", url)
    if m:
        cid = m.group(1)
        try:
            feed = _youtube_feed(cid)
            return cid, feed.get("title", "")
        except SourceError:
            return cid, ""
    try:
        with _ydl({"extract_flat": True, "playlistend": 1, "skip_download": True}) as ydl:
            info = ydl.extract_info(re.sub(r"/(shorts|videos|streams|featured)$", "", url),
                                    download=False, process=False)
    except Exception as e:  # noqa: BLE001
        raise SourceError(_clean_error(e)) from e
    if isinstance(info, dict):
        for key in ("channel_id", "uploader_id", "id"):
            cid = info.get(key)
            if isinstance(cid, str) and re.fullmatch(r"UC[\w-]{22}", cid):
                return cid, info.get("channel") or info.get("uploader") or info.get("title") or ""
    raise SourceError("could not find the channel id")


def _youtube_feed(channel_id: str) -> dict:
    url = f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}"
    try:
        r = httpx.get(url, timeout=20, headers={"User-Agent": UA},
                      proxy=env.download_proxy or None, follow_redirects=True)
    except httpx.HTTPError as e:
        raise SourceError(f"YouTube feed: {e.__class__.__name__}") from e
    if r.status_code != 200:
        raise SourceError(f"YouTube feed: HTTP {r.status_code}")
    return parse_youtube_feed(r.text)


def parse_youtube_feed(xml_text: str) -> dict:
    ns = {"a": "http://www.w3.org/2005/Atom", "yt": "http://www.youtube.com/xml/schemas/2015",
          "media": "http://search.yahoo.com/mrss/"}
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as e:
        raise SourceError("YouTube feed: bad XML") from e
    if root.tag != f"{{{ns['a']}}}feed":
        raise SourceError("YouTube feed: expected an Atom feed")
    out = {"title": (root.findtext("a:title", "", ns) or "").strip(), "entries": []}
    for e in root.findall("a:entry", ns):
        vid = e.findtext("yt:videoId", "", ns).strip()
        href = next((link.get("href") for link in e.findall("a:link", ns)
                     if link.get("rel", "alternate") == "alternate" and link.get("href")),
                    f"https://www.youtube.com/watch?v={vid}")
        published = e.findtext("a:published", "", ns).strip()
        try:
            date = datetime.fromisoformat(published.replace("Z", "+00:00"))
            if date.tzinfo is None:
                date = date.replace(tzinfo=timezone.utc)
            ts = int(date.timestamp())
        except (ValueError, OverflowError, OSError):
            ts = 0
        group = e.find("media:group", ns)
        desc = group.findtext("media:description", "", ns) if group is not None else ""
        out["entries"].append({"vid": vid, "url": href, "title": e.findtext("a:title", "", ns),
                               "description": desc or "", "published": ts,
                               "is_short": "/shorts/" in (href or "")})
    return out


def _youtube_short_ids(channel_id: str, limit: int = 40) -> set[str]:
    url = f"https://www.youtube.com/channel/{channel_id}/shorts"
    return {str(x["id"]) for x in _flat_entries(url, limit)}


def is_short(vid: str) -> bool:
    """youtube.com/shorts/<id> answers 200 for a Short and redirects to
    /watch for an ordinary video — a cheap check that needs no yt-dlp."""
    try:
        r = httpx.head(f"https://www.youtube.com/shorts/{vid}", timeout=15, follow_redirects=False,
                       headers={"User-Agent": UA}, proxy=env.download_proxy or None)
    except httpx.HTTPError:
        return False
    return r.status_code == 200


def poll_youtube(channel_id: str, since: int, only_shorts: bool) -> list[Found]:
    feed = _youtube_feed(channel_id)
    # A duplicate in one feed would violate the unique (channel, video) key
    # before the first batch of new items has been committed.
    fresh = {}
    for e in feed["entries"]:
        if e["vid"] and e["published"] >= since and (e["vid"] not in fresh or e["is_short"]):
            fresh[e["vid"]] = e
    if not fresh:
        return []
    if only_shorts:
        shorts = {vid for vid, entry in fresh.items() if entry["is_short"]}
        unknown = [vid for vid in fresh if vid not in shorts]
        if unknown:
            try:
                shorts.update(_youtube_short_ids(channel_id))
            except SourceError:
                pass
            pending = [vid for vid in unknown if vid not in shorts]
            # Avoid blocking all other channels on a series of slow HEAD requests.
            if pending:
                with ThreadPoolExecutor(max_workers=3) as pool:
                    shorts.update(vid for vid, ok in zip(pending, pool.map(is_short, pending)) if ok)
        fresh = {vid: entry for vid, entry in fresh.items() if vid in shorts}
    return [Found(vid=e["vid"], url=f"https://www.youtube.com/shorts/{e['vid']}" if only_shorts
                  else f"https://www.youtube.com/watch?v={e['vid']}",
                  title=e["title"], description=e["description"], published_at=e["published"])
            for e in sorted(fresh.values(), key=lambda x: x["published"])]


# ------------------------------------------------------------------ TikTok
def tiktok_url(ref: str) -> str:
    ref = _source_ref(ref, "tiktok.com")
    if re.match(r"^https?://", ref, re.I):
        return ref
    return f"https://www.tiktok.com/@{ref.lstrip('@')}"


def _published(entry: dict) -> int:
    try:
        ts = int(entry.get("timestamp") or 0)
    except (TypeError, ValueError, OverflowError):
        return 0
    return ts if 0 < ts <= time.time() + 300 else 0


def _duration(entry: dict) -> float:
    try:
        seconds = float(entry.get("duration") or 0)
    except (TypeError, ValueError, OverflowError):
        return 0
    return seconds if math.isfinite(seconds) and seconds > 0 else 0


def _tiktok_video_url(profile: str, entry: dict) -> str:
    # Flat entries may carry an expiring media URL. The queue needs a stable
    # video page, including when we re-fetch the metadata hours later.
    vid = str(entry["id"])
    for key in ("webpage_url", "url"):
        page = re.split(r"[?#]", str(entry.get(key) or ""), maxsplit=1)[0].rstrip("/")
        if re.fullmatch(rf"https?://(?:www\.|m\.)?tiktok\.com/@[^/]+/video/{re.escape(vid)}", page, re.I):
            return page
    return f"{profile}/video/{vid}"


def poll_tiktok(ref: str, since: int, limit: int = 12) -> list[Found]:
    url = tiktok_url(ref)
    entries = {}
    for x in _flat_entries(url, limit):
        vid = str(x["id"])
        if vid not in entries or not _published(entries[vid]):
            entries[vid] = x
    found, unknown = [], 0
    for vid, x in entries.items():
        page = _tiktok_video_url(url, x)
        ts = _published(x)
        meta = {}
        if not ts:
            try:
                meta = video_info(page)
                ts = _published(meta)
            except SourceError:
                pass
        # A failed lookup must never turn a pinned archive video into a new
        # upload. No Item is created, so the next poll can try again.
        if not ts and since:
            unknown += 1
            continue
        if ts < since:
            continue
        found.append(Found(vid=vid, url=page, title=(x.get("title") or meta.get("title") or "")[:500],
                           description=x.get("description") or meta.get("description") or "",
                           published_at=ts, duration=_duration(meta) or _duration(x)))
    if unknown and unknown == len(entries):
        raise SourceError("TikTok: publication dates unavailable. Will retry on the next check.")
    return sorted(found, key=lambda f: f.published_at)


# ------------------------------------------------------------------ any URL
def video_info(url: str) -> dict:
    try:
        with _ydl({"skip_download": True, "noplaylist": True, "playlistend": 1}) as ydl:
            info = ydl.extract_info(url, download=False)
            return info if isinstance(info, dict) else {}
    except Exception as e:  # noqa: BLE001
        raise SourceError(_clean_error(e)) from e


def download(url: str, out_dir: Path, name: str) -> tuple[Path, dict]:
    """Download the best vertical-friendly MP4. Returns (file, info)."""
    if not url.strip():
        raise SourceError("The original file is missing and there is no download link")
    out_dir.mkdir(parents=True, exist_ok=True)
    opts = {
        "format": ("bv*[height<=1920][ext=mp4]+ba[ext=m4a]/bv*[height<=1920]+ba/"
                   "b[ext=mp4]/bv*+ba/b"),
        "merge_output_format": "mp4",
        "noplaylist": True,
        "playlistend": 1,
        "skip_unavailable_fragments": False,
        "concurrent_fragment_downloads": 4,
        # TikTok: never the copy with the watermark when another exists
        "format_sort": ["res:1920", "ext:mp4:m4a", "+hasaud"],
    }
    # A retry must not reuse a stale file or publish the larger video-only
    # track (e.g. source.f137.mp4) left over after an interrupted merge.
    with TemporaryDirectory(dir=out_dir, prefix=".download-") as tmp:
        opts["outtmpl"] = str(Path(tmp) / "source.%(ext)s")
        try:
            with _ydl(opts) as ydl:
                info = ydl.extract_info(url, download=True)
        except Exception as e:  # noqa: BLE001
            raise SourceError(_clean_error(e)) from e
        if not isinstance(info, dict) or "entries" in info:
            raise SourceError("Use a link to a single video")
        files = [p for p in Path(tmp).iterdir()
                 if p.stem == "source" and p.suffix.lower() in (".mp4", ".mkv", ".webm", ".mov")
                 and p.is_file() and p.stat().st_size]
        if len(files) != 1:
            raise SourceError("Expected one complete video file")
        path = files[0]
        dest = out_dir / f"{name}{path.suffix}"
        path.replace(dest)
        for details in [info, *(info.get("requested_downloads") or [])]:
            for key in ("filepath", "filename", "_filename"):
                if details.get(key) == str(path):
                    details[key] = str(dest)
        return dest, info
