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

import os
import re
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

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


# ------------------------------------------------------------------ YouTube
YT_ID = re.compile(r"(?:v=|/shorts/|youtu\.be/|/live/)([\w-]{11})")


def youtube_url(ref: str) -> str:
    ref = ref.strip()
    if ref.startswith("@"):
        return f"https://www.youtube.com/{ref}"
    if re.fullmatch(r"UC[\w-]{22}", ref):
        return f"https://www.youtube.com/channel/{ref}"
    if not ref.startswith("http"):
        return f"https://www.youtube.com/@{ref.lstrip('@')}"
    return ref.split("?")[0].rstrip("/")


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
    cid = info.get("channel_id") or info.get("uploader_id") or ""
    if not re.fullmatch(r"UC[\w-]{22}", cid or ""):
        raise SourceError("could not find the channel id")
    return cid, info.get("channel") or info.get("uploader") or info.get("title") or ""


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
    out = {"title": (root.findtext("a:title", "", ns) or "").strip(), "entries": []}
    for e in root.findall("a:entry", ns):
        vid = e.findtext("yt:videoId", "", ns)
        link = e.find("a:link", ns)
        href = link.get("href") if link is not None else f"https://www.youtube.com/watch?v={vid}"
        published = e.findtext("a:published", "", ns)
        try:
            ts = int(datetime.fromisoformat(published.replace("Z", "+00:00")).timestamp())
        except ValueError:
            ts = 0
        group = e.find("media:group", ns)
        desc = group.findtext("media:description", "", ns) if group is not None else ""
        out["entries"].append({"vid": vid, "url": href, "title": e.findtext("a:title", "", ns),
                               "description": desc or "", "published": ts,
                               "is_short": "/shorts/" in (href or "")})
    return out


def _youtube_short_ids(channel_id: str, limit: int = 40) -> set[str]:
    try:
        with _ydl({"extract_flat": True, "playlistend": limit, "skip_download": True}) as ydl:
            info = ydl.extract_info(f"https://www.youtube.com/channel/{channel_id}/shorts",
                                    download=False)
    except Exception as e:  # noqa: BLE001
        raise SourceError(_clean_error(e)) from e
    return {x.get("id") for x in (info.get("entries") or []) if x and x.get("id")}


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
    fresh = [e for e in feed["entries"] if e["vid"] and e["published"] >= since]
    if not fresh:
        return []
    if only_shorts:
        shorts = {e["vid"] for e in fresh if e["is_short"]}
        unknown = [e["vid"] for e in fresh if e["vid"] not in shorts]
        if unknown:
            try:
                shorts |= _youtube_short_ids(channel_id) & set(unknown)
            except SourceError:
                pass
            for vid in unknown:
                if vid not in shorts and is_short(vid):
                    shorts.add(vid)
        fresh = [e for e in fresh if e["vid"] in shorts]
    return [Found(vid=e["vid"], url=f"https://www.youtube.com/shorts/{e['vid']}" if only_shorts
                  else f"https://www.youtube.com/watch?v={e['vid']}",
                  title=e["title"], description=e["description"], published_at=e["published"])
            for e in sorted(fresh, key=lambda x: x["published"])]


# ------------------------------------------------------------------ TikTok
def tiktok_url(ref: str) -> str:
    ref = ref.strip()
    if ref.startswith("http"):
        return ref.split("?")[0].rstrip("/")
    return f"https://www.tiktok.com/@{ref.lstrip('@')}"


def poll_tiktok(ref: str, since: int, limit: int = 12) -> list[Found]:
    url = tiktok_url(ref)
    try:
        with _ydl({"extract_flat": True, "playlistend": limit, "skip_download": True}) as ydl:
            info = ydl.extract_info(url, download=False)
    except Exception as e:  # noqa: BLE001
        raise SourceError(_clean_error(e)) from e
    found = []
    for x in info.get("entries") or []:
        if not x or not x.get("id"):
            continue
        ts = int(x.get("timestamp") or 0)
        if ts and ts < since:
            continue
        found.append(Found(vid=str(x["id"]), url=x.get("url") or x.get("webpage_url")
                           or f"{url}/video/{x['id']}", title=x.get("title") or "",
                           description=x.get("description") or "", published_at=ts,
                           duration=float(x.get("duration") or 0)))
    if any(not f.published_at for f in found):
        # flat lists of some profiles come without dates: ask each new video
        for f in found:
            if f.published_at:
                continue
            try:
                meta = video_info(f.url)
                f.published_at = int(meta.get("timestamp") or 0)
                f.title = f.title or meta.get("title") or ""
                f.description = f.description or meta.get("description") or ""
                f.duration = float(meta.get("duration") or 0)
            except SourceError:
                f.published_at = int(time.time())
        found = [f for f in found if f.published_at >= since]
    return sorted(found, key=lambda f: f.published_at)


# ------------------------------------------------------------------ any URL
def video_info(url: str) -> dict:
    try:
        with _ydl({"skip_download": True}) as ydl:
            return ydl.extract_info(url, download=False) or {}
    except Exception as e:  # noqa: BLE001
        raise SourceError(_clean_error(e)) from e


def download(url: str, out_dir: Path, name: str) -> tuple[Path, dict]:
    """Download the best vertical-friendly MP4. Returns (file, info)."""
    out_dir.mkdir(parents=True, exist_ok=True)
    opts = {
        "outtmpl": str(out_dir / f"{name}.%(ext)s"),
        "format": ("bv*[height<=1920][ext=mp4]+ba[ext=m4a]/bv*[height<=1920]+ba/"
                   "b[ext=mp4]/bv*+ba/b"),
        "merge_output_format": "mp4",
        "noplaylist": True,
        "concurrent_fragment_downloads": 4,
        # TikTok: never the copy with the watermark when another exists
        "format_sort": ["res:1920", "ext:mp4:m4a", "+hasaud"],
    }
    try:
        with _ydl(opts) as ydl:
            info = ydl.extract_info(url, download=True) or {}
    except Exception as e:  # noqa: BLE001
        raise SourceError(_clean_error(e)) from e
    files = sorted(out_dir.glob(f"{name}.*"), key=lambda p: p.stat().st_size, reverse=True)
    files = [f for f in files if f.suffix.lower() in (".mp4", ".mkv", ".webm", ".mov")]
    if not files:
        raise SourceError("downloaded nothing")
    return files[0], info
