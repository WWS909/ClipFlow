"""Export part of a finished ClipFlow video without touching the publishing queue."""
from __future__ import annotations

import math
from pathlib import Path

from . import montage

MIN_MS = 1_000
MAX_MS = 180_000
END_TOLERANCE_MS = 50
_FORMATS = {"keep": "keep", "fill": "vertical_fill", "blur": "vertical"}
LAYOUTS = tuple(_FORMATS)


class CutError(montage.MontageError):
    """A short localizable error. Never send FFmpeg logs or server paths to the phone."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _frames(duration: float, start_ms: int, end_ms: int, cover_ms: int) -> tuple[int, int, int]:
    """Snap two *absolute* boundaries to the CFR grid shared by finished clips."""
    total = round(duration * 1000)
    if type(start_ms) is not int or type(end_ms) is not int or not (
            0 <= start_ms < end_ms <= total + END_TOLERANCE_MS):
        raise CutError("range")
    if not min(total, MIN_MS) <= min(end_ms, total) - start_ms <= MAX_MS:
        raise CutError("range")
    if type(cover_ms) is not int or not start_ms <= cover_ms <= end_ms:
        raise CutError("cover")
    # Metadata can extend an AAC packet or a frame past the last picture.
    fps = montage.FPS
    first = (start_ms * fps + 500) // 1000
    stop = min((end_ms * fps + 500) // 1000, max(1, round(duration * fps)))
    # A player shows the previous frame up to the next frame boundary.
    # Allow half a millisecond for rounding currentTime to an integer.
    selected = (cover_ms * fps + fps // 2) // 1000
    return first, stop, max(0, min(selected, stop - 1) - first)


def _seek(frame: int) -> float:
    # Never seek a fraction *past* a frame at 1/30 s, or FFmpeg drops it.
    return (frame * 1_000_000 // montage.FPS) / 1_000_000


def render(src: Path, work: Path, *, start_ms: int, end_ms: int, layout: str,
           focus: int, mute: bool, cover_ms: int) -> dict:
    """One MP4 and a full-resolution JPEG in a fresh job directory.

    All positions are relative to the input clip. End is exclusive for the
    cut. Setting the cover to that endpoint selects the last exported frame.
    """
    if layout not in LAYOUTS:
        raise CutError("layout")
    if type(focus) is not int or not 0 <= focus <= 100:
        raise CutError("focus")
    if not isinstance(mute, bool):
        raise CutError("mute")
    if not src.is_file():
        raise CutError("source")
    try:
        media = montage.probe(src)
    except montage.MontageError as exc:
        raise CutError("source") from exc
    if not media.width or not media.height or not math.isfinite(media.duration) or media.duration <= 0:
        raise CutError("source")
    first, stop, selected = _frames(media.duration, start_ms, end_ms, cover_ms)
    work.mkdir(parents=True, exist_ok=True)
    video, cover = work / "video.mp4", work / "cover.jpg"
    if any(p.exists() or p.is_symlink() for p in (video, cover)):
        raise CutError("render")
    cfg = {"format": _FORMATS[layout], "blur_background": True, "loudnorm": False}
    complete = False
    try:
        out = montage.normalize_span(src, video, cfg, media, _seek(first),
                                     (stop - first) / montage.FPS, final=True, focus=focus, mute=mute)
        if not out.has_audio or abs(out.duration - (stop - first) / montage.FPS) > 1 / montage.FPS + 1e-5:
            raise CutError("render")
        selected = min(selected, max(0, round(out.duration * montage.FPS) - 1))
        montage.run(["-ss", f"{_seek(selected):.6f}", "-i", str(video), "-map", "0:v:0",
                     "-frames:v", "1", "-q:v", "2", "-update", "1", str(cover)])
        if not cover.is_file() or not cover.stat().st_size:
            raise CutError("render")
        complete = True
        return {"video": video, "cover": cover, "duration": out.duration,
                "width": out.width, "height": out.height}
    except montage.MontageError as exc:
        raise CutError("render") from exc
    finally:
        if not complete:
            video.unlink(missing_ok=True)
            cover.unlink(missing_ok=True)
