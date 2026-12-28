"""
Speech to captions and text to speech — both optional.

  transcribe(path)  faster-whisper on the server's CPU -> words with times.
                    Installed with INSTALL_WHISPER=1 (Docker build arg);
                    the model is downloaded on first use (small ≈ 470 MB).
  write_ass(...)    TikTok-style captions: a few words at a time, big bold
                    letters with an outline, burned in by ffmpeg (libass).
  speak(text, out)  the intro voice through edge-tts (no key needed).
"""

from __future__ import annotations

import asyncio
import math
import threading
from bisect import bisect_right
from pathlib import Path

_model = None
_model_lock = threading.Lock()


class Unavailable(Exception):
    pass


def available() -> dict:
    out = {"whisper": False, "tts": False}
    try:
        import faster_whisper  # noqa: F401
        out["whisper"] = True
    except ImportError:
        pass
    try:
        import edge_tts  # noqa: F401
        out["tts"] = True
    except ImportError:
        pass
    return out


def transcriber(cfg: dict):
    """A callable(path) -> [(start, end, word)] for montage.render."""
    def run(path: Path):
        return transcribe(path, cfg.get("model") or "small", cfg.get("lang") or "auto")
    return run


def transcribe(path: Path, model_name: str = "small", language: str = "auto") -> list:
    global _model
    try:
        from faster_whisper import WhisperModel
    except ImportError as e:
        raise Unavailable("faster-whisper is not installed (INSTALL_WHISPER=1)") from e
    with _model_lock:
        if _model is None or getattr(_model, "_relay_name", "") != model_name:
            _model = WhisperModel(model_name, device="cpu", compute_type="int8")
            _model._relay_name = model_name
        segments, _info = _model.transcribe(str(path), word_timestamps=True, vad_filter=True,
                                            language=None if language in ("", "auto") else language)
        words = []
        for seg in segments:
            for w in seg.words or []:
                text = (w.word or "").strip()
                if text:
                    words.append((float(w.start), float(w.end), text))
        return words


def _ass_time(t: float) -> str:
    # Round before splitting into fields so 59.999 becomes 0:01:00.00.
    seconds, fraction = divmod(round(max(0.0, t) * 100), 100)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02d}:{seconds:02d}.{fraction:02d}"


def _ass_color(hex_value: str, default: str = "FFFFFF") -> str:
    value = (hex_value or "").lstrip("#").upper()
    if len(value) != 6 or any(c not in "0123456789ABCDEF" for c in value):
        value = default
    return f"&H00{value[4:6]}{value[2:4]}{value[0:2]}"


def chunks(words: list, per: int = 3, max_gap: float = 0.8, *,
           breaks: tuple[float, ...] = ()) -> list[tuple[float, float, str]]:
    """Group words into short lines, stopping at silence and part boundaries."""
    out = []
    cur: list = []
    part = 0
    for w in words:
        index = bisect_right(breaks, w[0])
        if cur and (len(cur) >= per or w[0] - cur[-1][1] > max_gap or index != part):
            out.append((cur[0][0], cur[-1][1], " ".join(x[2] for x in cur)))
            cur = []
        part = index
        cur.append(w)
    if cur:
        out.append((cur[0][0], cur[-1][1], " ".join(x[2] for x in cur)))
    # no gaps between consecutive lines shorter than the pause
    fixed = []
    for i, (a, b, text) in enumerate(out):
        part = bisect_right(breaks, a)
        next_cut = breaks[part] if part < len(breaks) else math.inf
        if i + 1 < len(out) and out[i + 1][0] < next_cut and out[i + 1][0] - b < 0.3:
            b = out[i + 1][0]
        if b >= next_cut:
            # ASS ends are exclusive and quantized to centiseconds. Rounding
            # up could leave this line on the first frame of the next clip.
            b = math.floor(next_cut * 100) / 100
        fixed.append((a, b, text))
    return fixed


def write_ass(path: Path, words: list, size: tuple[int, int], cfg: dict, *,
              breaks: tuple[float, ...] = ()) -> Path:
    w, h = size
    font_size = max(1, int(cfg.get("size") or 72) * h // 1920)
    side = max(1, w // 18)
    margin = {"middle": h // 2 - font_size, "lower": int(h * 0.26)}.get(cfg.get("position"), int(h * 0.26))
    style = (f"Style: Main,Inter,{font_size},{_ass_color(cfg.get('color'))},&H000000FF,"
             f"{_ass_color(cfg.get('outline'), '000000')},&H64000000,-1,0,0,0,100,100,0,0,1,"
             f"{max(1, font_size // 14)},0,2,{side},{side},{margin},1")
    lines = ["[Script Info]", "ScriptType: v4.00+", f"PlayResX: {w}", f"PlayResY: {h}",
             "WrapStyle: 0", "", "[V4+ Styles]",
             "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, "
             "BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, "
             "BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
             style, "", "[Events]",
             "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text"]
    for a, b, text in chunks(words, int(cfg.get("words") or 3), breaks=breaks):
        text = " ".join(text.replace("{", "(").replace("}", ")").split())
        if not text or b <= a:
            continue
        if cfg.get("uppercase"):
            text = text.upper()
        lines.append(f"Dialogue: 0,{_ass_time(a)},{_ass_time(b)},Main,,0,0,0,,{text}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def speak(text: str, out: Path, voice: str = "ru-RU-DmitryNeural") -> Path | None:
    try:
        import edge_tts
    except ImportError as e:
        raise Unavailable("edge-tts is not installed") from e
    text = (text or "").strip()
    if not text:
        return None

    async def go():
        await edge_tts.Communicate(text[:400], voice).save(str(out))
    asyncio.run(go())
    return out if out.exists() and out.stat().st_size > 0 else None


def tts(voice: str):
    def run(text: str, out: Path):
        return speak(text, out, voice)
    return run
