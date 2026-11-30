"""
Automatic montage with ffmpeg.

One source video becomes one or more finished clips:

  1. normalize   trim the start/end, make it vertical 1080x1920 (blurred
                 background for horizontal videos), 30 fps, even loudness
  2. subtitles   burn speech-to-text captions (optional, needs faster-whisper)
  3. parts       cut a long video into equal parts ("Part 1/5")
  then for every part:
  4. banner      the picture freezes at a chosen moment, a banner appears over
                 it (fade / slide / pop), stays a few seconds, the video goes on
  5. overlay     a logo in a corner for the whole clip and the part label
  6. intro       a title card in front (coloured background, optional voice)
  7. end         the last frame freezes with a closing banner

Every step is a separate ffmpeg run with a high-quality intermediate file:
slower than one giant filter graph, but each step is simple, testable, and an
error points at the step that failed.
"""

from __future__ import annotations

import copy
import json
import math
import random
import shutil
import subprocess
import textwrap
from dataclasses import dataclass
from pathlib import Path

FFMPEG = shutil.which("ffmpeg") or "ffmpeg"
FFPROBE = shutil.which("ffprobe") or "ffprobe"
FPS = 30
VW, VH = 1080, 1920
MID = ["-c:v", "libx264", "-preset", "ultrafast", "-crf", "16", "-pix_fmt", "yuv420p",
       "-c:a", "aac", "-b:a", "192k", "-ar", "44100", "-ac", "2"]
FINAL = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
         "-c:a", "aac", "-b:a", "160k", "-ar", "44100", "-ac", "2", "-movflags", "+faststart"]

FONT_CANDIDATES = [
    "/usr/share/fonts/opentype/inter/Inter-Bold.otf",
    "/usr/share/fonts/truetype/inter/Inter-Bold.ttf",
    "/usr/share/fonts/opentype/inter/Inter-SemiBold.otf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf",
]

DEFAULTS: dict = {
    "trim_start": 0.0,
    "trim_end": 0.0,
    "format": "vertical",            # vertical | vertical_fill | keep
    "blur_background": True,
    "loudnorm": True,
    "intro": {"enabled": False, "text": "{title}", "bg": "#0B0B0F", "color": "#FFFFFF",
              "duration": 2.5, "voice": False, "voice_name": "ru-RU-DmitryNeural",
              "every_part": True},
    "banner": {"enabled": False, "asset_id": None, "variants": [], "at": "middle", "second": 5.0,
               "from": 3.0, "to": 12.0, "duration": 3.0, "anim": "fade", "dim": 0.35,
               "scale": 0.8, "position": "center", "audio": "silence", "sound_asset_id": None},
    "logo": {"enabled": False, "asset_id": None, "corner": "tr", "scale": 0.18,
             "opacity": 0.9, "margin": 48},
    "end": {"enabled": False, "asset_id": None, "duration": 2.5, "dim": 0.5,
            "anim": "fade", "scale": 0.8, "every_part": True},
    "subtitles": {"enabled": False, "lang": "auto", "model": "small", "size": 72,
                  "position": "lower", "color": "#FFFFFF", "outline": "#000000",
                  "uppercase": False, "words": 3},
    "parts": {"enabled": False, "length": 60, "min_last": 15, "label": "Часть {n}/{total}",
              "label_seconds": 3.0, "label_position": "top"},
    # Per-clip uniquification pass (see unique.py). Defaults inlined here so
    # presets without the section fall through to "off".
    "unique": {"enabled": False, "strength": 0.6, "flip": False, "grain": True,
               "pitch": True, "tempo": True, "color": True, "rotate": True,
               "crop": True, "trim_edges": True, "metadata": True},
}

ANIMS = ("fade", "slide", "pop", "shake", "none")


class MontageError(Exception):
    pass


@dataclass
class Media:
    width: int
    height: int
    duration: float
    has_audio: bool
    audio_streams: int = 0


# ------------------------------------------------------------------ helpers
def merged(settings: dict | None) -> dict:
    """The preset over the defaults, section by section; unknown keys dropped."""
    out = copy.deepcopy(DEFAULTS)
    for key, value in (settings or {}).items():
        if key not in out:
            continue
        if isinstance(out[key], dict) and isinstance(value, dict):
            out[key].update({k: v for k, v in value.items() if k in out[key]})
        else:
            out[key] = value
    return out


def run(args: list[str], timeout: int = 1800) -> None:
    cmd = [FFMPEG, "-hide_banner", "-loglevel", "error", "-nostdin", "-y", *args]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as e:
        raise MontageError("ffmpeg timed out") from e
    except FileNotFoundError as e:
        raise MontageError("ffmpeg is not installed") from e
    if res.returncode != 0:
        tail = (res.stderr or "").strip().splitlines()[-6:]
        raise MontageError("ffmpeg: " + " | ".join(tail)[-900:])


def probe(path: str | Path) -> Media:
    cmd = [FFPROBE, "-v", "error", "-show_entries",
           "stream=codec_type,width,height:stream_tags=rotate:stream_side_data=rotation:format=duration",
           "-of", "json", str(path)]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        data = json.loads(res.stdout or "{}")
    except (subprocess.SubprocessError, ValueError, FileNotFoundError) as e:
        raise MontageError(f"cannot read {Path(path).name}") from e
    streams = data.get("streams") or []
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    audios = [s for s in streams if s.get("codec_type") == "audio"]
    try:
        duration = float((data.get("format") or {}).get("duration") or 0)
    except ValueError:
        duration = 0.0
    if not video:
        return Media(0, 0, duration, bool(audios), len(audios))
    w, h = int(video.get("width") or 0), int(video.get("height") or 0)
    # phone videos are often stored sideways with a "rotate 90" mark; ffmpeg
    # turns the frames upright when decoding, so the real shape is swapped
    rotation = (video.get("tags") or {}).get("rotate")
    for side in video.get("side_data_list") or []:
        if "rotation" in side:
            rotation = side["rotation"]
    try:
        if abs(int(float(rotation or 0))) % 180 == 90:
            w, h = h, w
    except ValueError:
        pass
    return Media(w, h, duration, bool(audios), len(audios))


def font_path(custom: str = "") -> str:
    if custom and Path(custom).exists():
        return custom
    for path in FONT_CANDIDATES:
        if Path(path).exists():
            return path
    return ""


def hex_rgb(value: str, default=(255, 255, 255)) -> tuple[int, int, int]:
    value = (value or "").lstrip("#")
    if len(value) == 3:
        value = "".join(ch * 2 for ch in value)
    try:
        return int(value[0:2], 16), int(value[2:4], 16), int(value[4:6], 16)
    except (ValueError, IndexError):
        return default


def esc(path: str | Path) -> str:
    """A path inside a filter graph: \\ : ' and , need escaping."""
    return (str(path).replace("\\", "\\\\").replace(":", "\\:").replace("'", "\\'")
            .replace(",", "\\,").replace("[", "\\[").replace("]", "\\]"))


def even(n: float) -> int:
    n = int(round(n))
    return n - (n % 2)


# ------------------------------------------------------------------ planning
def split_points(duration: float, length: float, min_last: float) -> list[tuple[float, float]]:
    """Equal parts about `length` seconds long; a short tail is spread over
    the others instead of becoming a tiny last part."""
    if duration <= 0:
        return []
    length = max(5.0, float(length or 60))
    n = max(1, math.ceil(duration / length - 1e-9))
    if n > 1 and duration - (n - 1) * length < float(min_last or 0):
        n -= 1
    step = duration / n
    return [(round(i * step, 3), round(duration if i == n - 1 else (i + 1) * step, 3))
            for i in range(n)]


def banner_moment(cfg: dict, duration: float, seed: int = 0) -> float:
    """When the picture freezes for the banner, inside the clip."""
    if duration <= 1.0:
        return max(0.0, duration / 2)
    latest = max(0.3, duration - 0.5)
    mode = cfg.get("at", "middle")
    if mode == "second":
        t = float(cfg.get("second") or 0)
    elif mode == "random":
        lo = max(0.3, float(cfg.get("from") or 0))
        hi = min(latest, float(cfg.get("to") or latest))
        if hi <= lo:
            t = min(lo, latest)
        else:
            t = random.Random(seed).uniform(lo, hi)
    else:
        t = duration / 2
    return round(min(max(0.3, t), latest), 3)


def pick_banner(cfg: dict, seed: int):
    """With several banner variants, videos take turns: an A/B test whose
    results show in the statistics (views by banner)."""
    variants = [v for v in (cfg.get("variants") or []) if v not in (None, "", 0)]
    if variants:
        return variants[seed % len(variants)]
    return cfg.get("asset_id")


# ------------------------------------------------------------------ pictures
def text_card(path: Path, lines: list[str], size: tuple[int, int], font: str, font_size: int,
              color: str = "#FFFFFF", bg: str | None = None, box: str | None = None,
              box_alpha: int = 150, padding: int = 28, radius: int = 28) -> Path:
    """A PNG with centred text: a full card (bg) or a rounded pill (box)."""
    from PIL import Image, ImageDraw, ImageFont
    w, h = size
    try:
        fnt = ImageFont.truetype(font, font_size) if font else ImageFont.load_default()
    except OSError:
        fnt = ImageFont.load_default()
    probe_img = Image.new("RGBA", (10, 10))
    draw = ImageDraw.Draw(probe_img)
    spacing = int(font_size * 0.28)
    widths, heights = [], []
    for line in lines:
        x0, y0, x1, y1 = draw.textbbox((0, 0), line, font=fnt)
        widths.append(x1 - x0)
        heights.append(max(y1 - y0, int(font_size * 0.9)))
    block_w = max(widths or [0])
    block_h = sum(heights) + spacing * max(0, len(lines) - 1)
    if bg is not None:
        img = Image.new("RGBA", (w, h), (*hex_rgb(bg, (0, 0, 0)), 255))
        top = (h - block_h) // 2
    else:
        w, h = block_w + padding * 2, block_h + padding * 2
        img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        top = padding
    d = ImageDraw.Draw(img)
    if box is not None:
        d.rounded_rectangle((0, 0, w - 1, h - 1), radius=radius,
                            fill=(*hex_rgb(box, (0, 0, 0)), box_alpha))
    y = top
    for line, lw, lh in zip(lines, widths, heights):
        d.text(((w - lw) // 2, y), line, font=fnt, fill=(*hex_rgb(color), 255))
        y += lh + spacing
    img.save(path)
    return path


def wrap(text: str, width: int = 18, max_lines: int = 6) -> list[str]:
    lines: list[str] = []
    for para in (text or "").splitlines() or [""]:
        lines.extend(textwrap.wrap(para, width=width) or [""])
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        lines[-1] = lines[-1].rstrip(" .,") + "…"
    return lines


# ------------------------------------------------------------------ steps
def normalize(src: Path, out: Path, cfg: dict) -> Media:
    m = probe(src)
    if not m.width:
        raise MontageError("the file has no video")
    start = max(0.0, float(cfg.get("trim_start") or 0))
    end = max(0.0, float(cfg.get("trim_end") or 0))
    length = m.duration - start - end
    if m.duration and length < 1.0:
        raise MontageError("nothing left after trimming the start and the end")
    args = []
    if start:
        args += ["-ss", f"{start:.3f}"]
    args += ["-i", str(src)]
    if not m.has_audio:
        args += ["-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100"]
    output_format = cfg.get("format", "vertical")
    if output_format in ("vertical", "vertical_fill"):
        fill_frame = output_format == "vertical_fill" or m.height / max(1, m.width) >= 1.7
        if fill_frame or not cfg.get("blur_background", True):
            vf = (f"[0:v]scale={VW}:{VH}:force_original_aspect_ratio="
                  f"{'increase' if fill_frame else 'decrease'},"
                  + (f"crop={VW}:{VH}" if fill_frame else f"pad={VW}:{VH}:(ow-iw)/2:(oh-ih)/2:black")
                  + f",setsar=1,fps={FPS},format=yuv420p[v]")
        else:
            vf = (f"[0:v]split[a][b];[a]scale={VW}:{VH}:force_original_aspect_ratio=increase,"
                  f"crop={VW}:{VH},gblur=sigma=40,eq=brightness=-0.08[bg];"
                  f"[b]scale={VW}:{VH}:force_original_aspect_ratio=decrease[fg];"
                  f"[bg][fg]overlay=(W-w)/2:(H-h)/2,setsar=1,fps={FPS},format=yuv420p[v]")
    else:
        vf = f"[0:v]scale=trunc(iw/2)*2:trunc(ih/2)*2,setsar=1,fps={FPS},format=yuv420p[v]"
    audio_in = "0:a" if m.has_audio else "1:a"
    af = f"[{audio_in}]aresample=44100"
    if cfg.get("loudnorm", True):
        af += ",loudnorm=I=-14:TP=-1.5:LRA=11"
    af += "[a]"
    args += ["-filter_complex", f"{vf};{af}", "-map", "[v]", "-map", "[a]"]
    args += ["-t", f"{length:.3f}"] if m.duration else ["-shortest"]
    run([*args, *MID, str(out)])
    return probe(out)


def cut(src: Path, out: Path, start: float, end: float) -> None:
    run(["-ss", f"{start:.3f}", "-i", str(src), "-t", f"{end - start:.3f}", *MID, str(out)])


def _anim_overlay(anim: str, duration: float, position: str) -> tuple[str, str, str]:
    """(banner pre-filters, banner fade filters, overlay x:y) for an animation.

    pre-filters go onto the banner's own filter chain before overlay —
    used by `zoom` so the picture grows out of a point. fades are the
    alpha in/out, overlay_xy is the position expression for the overlay
    filter.
    """
    base_y = {"top": "H*0.12", "bottom": "H*0.88-h"}.get(position, "(H-h)/2")
    fade_in, fade_out = 0.3, 0.3
    fades = ""
    pre = ""
    if anim != "none":
        fades = (f",fade=t=in:st=0:d={fade_in}:alpha=1"
                 f",fade=t=out:st={max(0.0, duration - fade_out):.3f}:d={fade_out}:alpha=1")
    x = "(W-w)/2"
    if anim == "slide":
        y = f"if(lt(t\\,0.35)\\,H-(H-({base_y}))*t/0.35\\,{base_y})"
    elif anim == "pop":
        y = f"if(lt(t\\,0.22)\\,({base_y})+90*(1-t/0.22)\\,{base_y})"
    elif anim == "shake":
        # A quick wiggle in the first half-second, then settles — eye catches
        # the motion without the banner feeling broken.
        x = "(W-w)/2+25*sin(25*t)*exp(-3.5*t)"
        y = f"{base_y}+6*sin(30*t)*exp(-3.5*t)"
    else:
        y = base_y
    return pre, fades, f"x='{x}':y='{y}'"


def freeze_banner(src: Path, out: Path, at: float, cfg: dict, banner: Path | None,
                  banner_kind: str = "image", sound: Path | None = None,
                  m: Media | None = None) -> None:
    """Freeze the picture at `at`, show the banner over it for cfg duration,
    then go on. at >= duration freezes the last frame (closing banner)."""
    m = m or probe(src)
    dur = max(0.5, float(cfg.get("duration") or 3))
    at = min(max(0.0, at), m.duration)
    tail = m.duration - at > 0.05
    frame = out.with_suffix(".frame.png")
    if tail and m.duration - at > 0.4:
        run(["-ss", f"{at:.3f}", "-i", str(src), "-frames:v", "1", str(frame)])
    if not frame.exists():
        # the very end: read the last second and keep the last decoded frame
        run(["-sseof", "-1", "-i", str(src), "-update", "1", "-q:v", "2", str(frame)])
    if not frame.exists():
        raise MontageError("could not take a frame for the banner")
    W, H = m.width, m.height
    dim = min(0.9, max(0.0, float(cfg.get("dim") or 0)))
    scale = min(1.0, max(0.1, float(cfg.get("scale") or 0.8)))
    anim = cfg.get("anim") if cfg.get("anim") in ANIMS else "fade"

    args = ["-i", str(src),
            "-loop", "1", "-framerate", str(FPS), "-t", f"{dur:.3f}", "-i", str(frame)]
    idx_banner = idx_sound = None
    if banner is not None:
        idx_banner = 2
        if banner_kind == "video":
            args += ["-stream_loop", "-1", "-t", f"{dur:.3f}", "-i", str(banner)]
        else:
            args += ["-loop", "1", "-framerate", str(FPS), "-t", f"{dur:.3f}", "-i", str(banner)]
    audio_mode = cfg.get("audio", "silence")
    if audio_mode == "asset" and sound is not None:
        idx_sound = 3 if banner is not None else 2
        args += ["-i", str(sound)]

    parts = [f"[0:v]trim=0:{at:.3f},setpts=PTS-STARTPTS[v1]",
             f"[0:a]atrim=0:{at:.3f},asetpts=PTS-STARTPTS[a1]"]
    parts.append(f"[1:v]scale={W}:{H},setsar=1,fps={FPS},format=yuva420p[fz0]")
    if dim > 0:
        parts.append(f"color=c=black:s={W}x{H}:r={FPS}:d={dur:.3f},format=yuva420p,"
                     f"colorchannelmixer=aa={dim:.2f},fade=t=in:st=0:d=0.2:alpha=1[dm]")
        parts.append("[fz0][dm]overlay=0:0:shortest=1[fz1]")
    else:
        parts.append("[fz0]null[fz1]")
    if idx_banner is not None:
        _pre, fades, xy = _anim_overlay(anim, dur, cfg.get("position", "center"))
        bw = even(W * scale)
        parts.append(f"[{idx_banner}:v]scale={bw}:-2,setsar=1,fps={FPS},format=yuva420p{fades}[bn]")
        parts.append(f"[fz1][bn]overlay={xy}:eval=frame:shortest=1,format=yuv420p,"
                     f"trim=0:{dur:.3f},setpts=PTS-STARTPTS[v2]")
    else:
        parts.append(f"[fz1]format=yuv420p,trim=0:{dur:.3f},setpts=PTS-STARTPTS[v2]")
    # the sound under the frozen picture
    if idx_sound is not None:
        parts.append(f"[{idx_sound}:a]aresample=44100,aformat=channel_layouts=stereo,"
                     f"apad,atrim=0:{dur:.3f},asetpts=PTS-STARTPTS[a2]")
    elif audio_mode == "banner" and idx_banner is not None and banner_kind == "video" \
            and banner is not None and probe(banner).has_audio:
        parts.append(f"[{idx_banner}:a]aresample=44100,aformat=channel_layouts=stereo,"
                     f"apad,atrim=0:{dur:.3f},asetpts=PTS-STARTPTS[a2]")
    else:
        parts.append(f"anullsrc=channel_layout=stereo:sample_rate=44100,atrim=0:{dur:.3f}[a2]")
    if tail:
        parts += [f"[0:v]trim=start={at:.3f},setpts=PTS-STARTPTS[v3]",
                  f"[0:a]atrim=start={at:.3f},asetpts=PTS-STARTPTS[a3]",
                  "[v1][a1][v2][a2][v3][a3]concat=n=3:v=1:a=1[v][a]"]
    else:
        parts.append("[v1][a1][v2][a2]concat=n=2:v=1:a=1[v][a]")
    args += ["-filter_complex", ";".join(parts), "-map", "[v]", "-map", "[a]"]
    try:
        run([*args, *MID, str(out)])
    finally:
        frame.unlink(missing_ok=True)


def overlays(src: Path, out: Path, logo: dict | None, label: Path | None,
             label_seconds: float, label_position: str, m: Media | None = None) -> None:
    """A logo in a corner for the whole clip and/or the part label at the start."""
    m = m or probe(src)
    W = m.width
    args = ["-i", str(src)]
    chain = "[0:v]"
    parts = []
    n = 1
    if logo:
        args += ["-loop", "1", "-i", str(logo["path"])]
        lw = even(W * min(0.6, max(0.04, float(logo.get("scale") or 0.18))))
        mg = int(logo.get("margin") or 48)
        op = min(1.0, max(0.05, float(logo.get("opacity") or 0.9)))
        pos = {"tl": f"{mg}:{mg}", "tr": f"W-w-{mg}:{mg}",
               "bl": f"{mg}:H-h-{mg}", "br": f"W-w-{mg}:H-h-{mg}"}.get(logo.get("corner", "tr"),
                                                                     f"W-w-{mg}:{mg}")
        parts.append(f"[{n}:v]scale={lw}:-2,format=rgba,colorchannelmixer=aa={op:.2f}[lg]")
        parts.append(f"{chain}[lg]overlay={pos}:shortest=1[o{n}]")
        chain = f"[o{n}]"
        n += 1
    if label:
        args += ["-loop", "1", "-i", str(label)]
        y = "H*0.1" if label_position != "bottom" else "H*0.82"
        secs = max(0.5, float(label_seconds or 3))
        parts.append(f"[{n}:v]format=rgba,fade=t=out:st={max(0.0, secs - 0.3):.2f}:d=0.3:alpha=1[lb]")
        parts.append(f"{chain}[lb]overlay=(W-w)/2:{y}:shortest=1:enable='lt(t,{secs:.2f})'[o{n}]")
        chain = f"[o{n}]"
        n += 1
    if not parts:
        shutil.copyfile(src, out)
        return
    parts.append(f"{chain}format=yuv420p[v]")
    run([*args, "-filter_complex", ";".join(parts), "-map", "[v]", "-map", "0:a",
         "-t", f"{m.duration:.3f}", *MID, str(out)])


def intro_card(out: Path, title: str, cfg: dict, size: tuple[int, int], voice: Path | None) -> Path:
    W, H = size
    card = out.with_suffix(".card.png")
    font = font_path()
    text = (cfg.get("text") or "{title}").replace("{title}", title or "").strip()
    text_card(card, wrap(text, width=16 if W < H else 30), (W, H), font,
              int(W * 0.085), color=cfg.get("color") or "#FFFFFF", bg=cfg.get("bg") or "#000000")
    dur = max(0.8, float(cfg.get("duration") or 2.5))
    if voice is not None and voice.exists():
        dur = max(dur, probe(voice).duration + 0.4)
    args = ["-loop", "1", "-framerate", str(FPS), "-t", f"{dur:.3f}", "-i", str(card)]
    if voice is not None and voice.exists():
        args += ["-i", str(voice)]
        af = f"[1:a]aresample=44100,aformat=channel_layouts=stereo,apad,atrim=0:{dur:.3f}[a]"
    else:
        af = f"anullsrc=channel_layout=stereo:sample_rate=44100,atrim=0:{dur:.3f}[a]"
    vf = (f"[0:v]scale={W}:{H},setsar=1,fps={FPS},format=yuv420p,"
          f"fade=t=out:st={max(0.0, dur - 0.25):.2f}:d=0.25[v]")
    try:
        run([*args, "-filter_complex", f"{vf};{af}", "-map", "[v]", "-map", "[a]",
             "-t", f"{dur:.3f}", *MID, str(out)])
    finally:
        card.unlink(missing_ok=True)
    return out


def concat(files: list[Path], out: Path) -> None:
    args = []
    for f in files:
        args += ["-i", str(f)]
    streams = "".join(f"[{i}:v][{i}:a]" for i in range(len(files)))
    run([*args, "-filter_complex", f"{streams}concat=n={len(files)}:v=1:a=1[v][a]",
         "-map", "[v]", "-map", "[a]", *MID, str(out)])


def finalize(src: Path, out: Path) -> None:
    run(["-i", str(src), "-map", "0:v", "-map", "0:a", *FINAL, str(out)])


def thumbnail(src: Path, out: Path, at: float = 1.0) -> Path:
    m = probe(src)
    at = min(at, max(0.0, m.duration - 0.1))
    run(["-ss", f"{at:.2f}", "-i", str(src), "-frames:v", "1",
         "-vf", "scale=360:-2", "-q:v", "4", str(out)])
    return out


def test_video(out: Path, seconds: float = 12, horizontal: bool = False) -> Path:
    """A synthetic clip with moving picture and a tone — for previews."""
    size = "1280x720" if horizontal else "720x1280"
    run(["-f", "lavfi", "-i", f"testsrc2=size={size}:rate={FPS}:duration={seconds}",
         "-f", "lavfi", "-i", f"sine=frequency=330:duration={seconds}",
         "-shortest", *MID, str(out)])
    return out


# ------------------------------------------------------------------ the whole thing
@dataclass
class Output:
    path: Path
    part: int
    parts: int
    duration: float
    banner_asset: int = 0


def render(src: Path, work: Path, settings: dict | None, *, title: str = "",
           assets: dict[int, dict] | None = None, seed: int = 0,
           progress=None, transcriber=None, tts=None) -> list[Output]:
    """
    Make the finished clips from one source file.
      assets       {asset_id: {"path", "kind"}} used by the preset
      transcriber  callable(path) -> [(start, end, word), ...] for subtitles
      tts          callable(text, out_path) -> Path | None for the intro voice
      progress     callable(text) for status lines
    """
    cfg = merged(settings)
    assets = assets or {}
    work.mkdir(parents=True, exist_ok=True)
    say = progress or (lambda _t: None)

    def asset(asset_id):
        a = assets.get(int(asset_id)) if asset_id not in (None, "", 0) else None
        if a and Path(a["path"]).exists():
            return Path(a["path"]), a.get("kind", "image")
        return None, ""

    say("normalize")
    norm = work / "norm.mp4"
    m = normalize(src, norm, cfg)

    base = norm
    sub = cfg["subtitles"]
    if sub.get("enabled") and transcriber is not None:
        say("subtitles")
        from . import subtitles as subs
        words = transcriber(norm)
        if words:
            ass = work / "subs.ass"
            subs.write_ass(ass, words, (m.width, m.height), sub)
            subbed = work / "subbed.mp4"
            fonts = Path(font_path()).parent if font_path() else None
            vf = f"subtitles=filename={esc(ass)}" + (f":fontsdir={esc(fonts)}" if fonts else "")
            run(["-i", str(norm), "-vf", vf, "-map", "0:v", "-map", "0:a", *MID, str(subbed)])
            base = subbed

    pcfg = cfg["parts"]
    if pcfg.get("enabled"):
        spans = split_points(m.duration, pcfg.get("length", 60), pcfg.get("min_last", 15))
    else:
        spans = [(0.0, m.duration)]
    total = len(spans)
    outputs: list[Output] = []
    voice = None
    icfg = cfg["intro"]
    if icfg.get("enabled") and icfg.get("voice") and tts is not None:
        say("voice")
        try:
            voice = tts((icfg.get("text") or "{title}").replace("{title}", title), work / "voice.mp3")
        except Exception:  # noqa: BLE001 — no voice is better than no clip
            voice = None

    for i, (a, b) in enumerate(spans, start=1):
        say(f"part {i}/{total}")
        cur = work / f"p{i}.mp4"
        if total > 1:
            cut(base, cur, a, b)
        else:
            shutil.copyfile(base, cur)
        pm = probe(cur)

        bcfg = cfg["banner"]
        banner_id = pick_banner(bcfg, seed)
        bpath, bkind = asset(banner_id)
        if bcfg.get("enabled") and bpath is not None:
            spath, _ = asset(bcfg.get("sound_asset_id"))
            nxt = work / f"p{i}_banner.mp4"
            freeze_banner(cur, nxt, banner_moment(bcfg, pm.duration, seed + i), bcfg,
                          bpath, bkind, spath, pm)
            cur, pm = nxt, probe(nxt)

        lcfg = cfg["logo"]
        lpath, _ = asset(lcfg.get("asset_id"))
        label = None
        if total > 1 and (pcfg.get("label") or "").strip():
            label = work / f"p{i}_label.png"
            text = pcfg["label"].replace("{n}", str(i)).replace("{total}", str(total))
            text_card(label, [text], (pm.width, pm.height), font_path(), int(pm.width * 0.06),
                      box="#000000", box_alpha=160, padding=int(pm.width * 0.03))
        if (lcfg.get("enabled") and lpath is not None) or label is not None:
            nxt = work / f"p{i}_over.mp4"
            logo = dict(lcfg, path=lpath) if (lcfg.get("enabled") and lpath is not None) else None
            overlays(cur, nxt, logo, label, pcfg.get("label_seconds", 3),
                     pcfg.get("label_position", "top"), pm)
            cur, pm = nxt, probe(nxt)

        ecfg = cfg["end"]
        epath, ekind = asset(ecfg.get("asset_id"))
        if ecfg.get("enabled") and epath is not None and (ecfg.get("every_part", True) or i == total):
            nxt = work / f"p{i}_end.mp4"
            freeze_banner(cur, nxt, pm.duration, dict(ecfg, audio="silence"), epath, ekind, None, pm)
            cur, pm = nxt, probe(nxt)

        if icfg.get("enabled") and (icfg.get("every_part", True) or i == 1):
            card = intro_card(work / f"p{i}_intro.mp4", title, icfg, (pm.width, pm.height), voice)
            nxt = work / f"p{i}_with_intro.mp4"
            concat([card, cur], nxt)
            cur, pm = nxt, probe(nxt)

        ucfg = cfg["unique"]
        if ucfg.get("enabled"):
            # Uniquification pass: hair of crop/rotate/tempo/colour/grain
            # plus pitch/gain on the audio and random metadata. Per-part
            # seed so parts of one video do not share the same hash.
            from . import unique
            nxt = work / f"p{i}_uniq.mp4"
            unique.uniquify(cur, nxt, ucfg, seed * 1_000_003 + i)
            cur = nxt

        final = work / f"final_{i}.mp4"
        finalize(cur, final)
        outputs.append(Output(final, i, total, probe(final).duration,
                              int(banner_id or 0) if bcfg.get("enabled") and bpath is not None else 0))
    return outputs
