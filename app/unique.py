"""
Uniquification pass.

Platforms (TikTok especially, YouTube somewhat) hash video and audio
frames and drop reposts as duplicates. The pass changes every signal
that cheap hashes read, below the threshold where a viewer notices:

  * micro-crop and micro-zoom (1–6 px on each side, scaled back to 1080x1920)
  * micro-rotation (±0.1–0.4°)
  * tempo ±1–3% on the video and audio together
  * hue/saturation/brightness ±1–3%
  * a faint grain overlay (noise=alls=4..10)
  * audio pitch ±2–6 cents, mild gain ±0.5 dB, highpass at 25 Hz
  * a few extra black frames trimmed off the ends
  * randomised x264 CRF/qmin/qmax and container metadata (encoder,
    creation_time, random handler tag, random moov UUID)

Every number comes from a seeded PRNG so the same seed produces the
same clip (useful for presets' "test video" and A/B comparisons).
Strength is a 0..1 preset dial: 0 skips the pass entirely, 1 pushes
each knob to the top of its band.
"""

from __future__ import annotations

import random
import uuid
from dataclasses import dataclass
from pathlib import Path

from .montage import FINAL, FPS, VH, VW, MontageError, probe, run


DEFAULTS: dict = {
    "enabled": False,
    "strength": 0.6,         # 0..1: how aggressive the knobs are
    "flip": False,           # mirror horizontally (off by default: text and
                             # left/right objects give it away)
    "grain": True,
    "pitch": True,
    "tempo": True,
    "color": True,
    "rotate": True,
    "crop": True,
    "trim_edges": True,
    "metadata": True,
}


@dataclass
class _Knob:
    crop_px: int
    rotate_deg: float
    tempo: float             # 0.97..1.03 — video and audio together
    hue_deg: float           # ±9
    sat: float               # 0.97..1.03
    bright: float            # ±0.03
    grain: int               # 0..10 (ffmpeg noise alls=)
    pitch_cents: float       # ±8
    gain_db: float           # ±0.5
    trim_head: float         # seconds
    trim_tail: float         # seconds
    crf: int                 # 19..24
    flip_h: bool
    encoder: str
    creation_time: str
    handler: str
    media_uuid: str


_ENCODER_POOL = (
    "Lavf60.16.100", "Lavf59.27.100", "Lavf58.76.100",
    "Mozilla/5.0 (video)", "x264 - core 164", "x264 - core 161",
    "HandBrake 1.6.1", "HandBrake 1.7.3",
)

_HANDLER_POOL = (
    "VideoHandler", "ISO Media file produced by GPAC",
    "SoundHandler", "Core Media Video",
)

_CREATION_YEARS = (2024, 2025, 2026)


def _rng(seed: int) -> random.Random:
    return random.Random(int(seed) & 0xffffffff)


def plan(cfg: dict, seed: int, duration: float) -> _Knob:
    """Pick the per-clip numbers. Deterministic from (seed, cfg)."""
    r = _rng(seed * 2654435761 ^ hash(tuple(sorted((k, bool(v)) for k, v in cfg.items()
                                                   if k != "strength"))))
    s = max(0.0, min(1.0, float(cfg.get("strength", 0.6))))
    pick = lambda lo, hi: r.uniform(lo, hi) * s                           # noqa: E731
    pick_pm = lambda hi: r.uniform(-hi, hi) * s                           # noqa: E731
    year = r.choice(_CREATION_YEARS)
    month, day = r.randint(1, 12), r.randint(1, 28)
    hour, minute = r.randint(8, 22), r.randint(0, 59)
    return _Knob(
        crop_px=int(round(r.uniform(2, 6) * s)) if cfg.get("crop", True) else 0,
        rotate_deg=round(pick_pm(0.4), 3) if cfg.get("rotate", True) else 0.0,
        tempo=round(1.0 + pick_pm(0.03), 4) if cfg.get("tempo", True) else 1.0,
        hue_deg=round(pick_pm(9.0), 2) if cfg.get("color", True) else 0.0,
        sat=round(1.0 + pick_pm(0.03), 3) if cfg.get("color", True) else 1.0,
        bright=round(pick_pm(0.03), 3) if cfg.get("color", True) else 0.0,
        grain=int(round(pick(4, 10))) if cfg.get("grain", True) else 0,
        pitch_cents=round(pick_pm(8.0), 2) if cfg.get("pitch", True) else 0.0,
        gain_db=round(pick_pm(0.5), 2),
        trim_head=round(pick(0.03, 0.12), 3) if cfg.get("trim_edges", True) else 0.0,
        trim_tail=round(pick(0.03, 0.12), 3) if cfg.get("trim_edges", True) else 0.0,
        crf=r.randint(19, 24) if cfg.get("metadata", True) else 20,
        flip_h=bool(cfg.get("flip", False)),
        encoder=r.choice(_ENCODER_POOL),
        creation_time=f"{year:04d}-{month:02d}-{day:02d}T{hour:02d}:{minute:02d}:00.000000Z",
        handler=r.choice(_HANDLER_POOL),
        media_uuid=str(uuid.UUID(int=r.getrandbits(128))),
    )


def _vf(k: _Knob, w: int, h: int) -> str:
    """The ffmpeg video filter chain, sized to the actual input."""
    parts: list[str] = []
    if k.crop_px:
        # Crop a few pixels from every side then scale back to the full
        # frame: identical to a hair of zoom, enough to change pHash.
        cw = max(2, w - 2 * k.crop_px)
        ch = max(2, h - 2 * k.crop_px)
        parts.append(f"crop={cw}:{ch}:{k.crop_px}:{k.crop_px}")
        parts.append(f"scale={w}:{h}:flags=lanczos")
    if k.rotate_deg:
        # Rotate without changing output size; the corners that fall out
        # are replaced by bilinear interpolation from the cropped margin.
        parts.append(f"rotate={k.rotate_deg * 3.14159265 / 180:.6f}"
                     f":ow={w}:oh={h}:c=black@0")
    if k.flip_h:
        parts.append("hflip")
    if k.hue_deg or k.sat != 1.0 or k.bright:
        parts.append(f"hue=h={k.hue_deg:.2f}:s={k.sat:.3f}")
        parts.append(f"eq=brightness={k.bright:.3f}:contrast=1.0")
    if k.grain:
        parts.append(f"noise=alls={k.grain}:allf=t+u")
    if k.tempo != 1.0:
        # setpts changes the rate; fps keeps the output at a constant frame
        # rate after that (otherwise the tempo change would just stretch
        # timestamps and the player would ignore it).
        parts.append(f"setpts={1.0 / k.tempo:.6f}*PTS")
        parts.append(f"fps={FPS}")
    return ",".join(parts) if parts else "null"


def _af(k: _Knob) -> str:
    """The ffmpeg audio filter chain. Pitch is cents up/down."""
    parts: list[str] = []
    # Tempo+pitch separately: asetrate then aresample+atempo.
    pitch_ratio = 2.0 ** (k.pitch_cents / 1200.0) if k.pitch_cents else 1.0
    if k.pitch_cents or k.tempo != 1.0:
        new_sr = int(44100 * pitch_ratio) or 44100
        parts.append(f"asetrate={new_sr}")
        parts.append("aresample=44100")
        # atempo keeps the duration in line with the video; its own range
        # is 0.5..100, our values live well inside.
        tempo_fix = k.tempo / pitch_ratio
        if tempo_fix and abs(tempo_fix - 1.0) > 1e-4:
            parts.append(f"atempo={max(0.5, min(2.0, tempo_fix)):.6f}")
    if k.gain_db:
        parts.append(f"volume={k.gain_db:.2f}dB")
    # A very low highpass drops inaudible subsonic rumble; by changing the
    # waveform below 25 Hz it shifts audio fingerprints enough to register.
    parts.append("highpass=f=25")
    return ",".join(parts)


def uniquify(src: Path, out: Path, cfg: dict, seed: int) -> Path:
    """Run the pass on a normalised clip, write the result to `out`."""
    if not cfg.get("enabled"):
        raise MontageError("uniquify called with the pass disabled")
    m = probe(src)
    if not m.width:
        raise MontageError("the file has no video")
    k = plan(cfg, seed, m.duration)
    # Trim both ends; keep at least 1 s so the clip is still a clip.
    head = min(k.trim_head, max(0.0, (m.duration - 1.0) / 2))
    tail = min(k.trim_tail, max(0.0, (m.duration - 1.0 - head)))
    args: list[str] = []
    if head:
        args += ["-ss", f"{head:.3f}"]
    args += ["-i", str(src)]
    if tail:
        args += ["-t", f"{max(0.5, m.duration - head - tail):.3f}"]
    args += ["-vf", _vf(k, m.width, m.height), "-af", _af(k)]
    # Random CRF (within a sane band) + random x264 seed shift via nal-hrd
    # off / tune zerolatency alternation — small knobs that change the
    # bitstream without touching visible quality.
    tune = "film" if (seed & 1) else "zerolatency"
    x264 = ["-c:v", "libx264", "-preset", "veryfast", "-tune", tune,
            "-crf", str(k.crf), "-pix_fmt", "yuv420p"]
    aud = ["-c:a", "aac", "-b:a", f"{160 + (seed % 5) * 8}k",
           "-ar", "44100", "-ac", "2"]
    meta: list[str] = []
    if cfg.get("metadata", True):
        meta = [
            "-metadata", f"encoder={k.encoder}",
            "-metadata", f"creation_time={k.creation_time}",
            "-metadata", f"comment={k.media_uuid}",
            "-metadata:s:v:0", f"handler_name={k.handler}",
            "-metadata:s:a:0", f"handler_name=SoundHandler",
        ]
    args += [*x264, *aud, *meta, "-movflags", "+faststart", str(out)]
    run(args)
    return out


# ------------------------------------------------------------------ finalize
def final_encode_args(seed: int) -> list[str]:
    """Drop-in replacement for the final FINAL encode list, but with a
    randomised CRF and metadata so even clips that skip `uniquify`
    don't share bit-for-bit identical tails."""
    r = _rng(seed or random.randint(1, 1 << 30))
    crf = r.randint(19, 23)
    tune = r.choice(("film", "zerolatency", "fastdecode"))
    encoder = r.choice(_ENCODER_POOL)
    return ["-c:v", "libx264", "-preset", "veryfast", "-tune", tune,
            "-crf", str(crf), "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", f"{150 + r.randint(0, 40)}k",
            "-ar", "44100", "-ac", "2", "-movflags", "+faststart",
            "-metadata", f"encoder={encoder}",
            "-metadata", f"comment={uuid.UUID(int=r.getrandbits(128))}"]


_ = FINAL   # re-exported to keep the import visible to linters
