"""
Make a banner picture from text, without needing a designer.

The caller gives text and a palette — pill or card, background colour,
text colour, optional emoji, drop shadow. A PNG lands in the media
folder and is returned as an Asset row the preset can reference. The
font comes from `montage.font_path` so banners match the rest of the
app's text.
"""

from __future__ import annotations

import time
from pathlib import Path

from . import core
from .montage import FONT_CANDIDATES, font_path, hex_rgb

PRESETS: dict[str, dict] = {
    # Simple, readable sets that look fine on any clip. Users tweak from
    # these in the UI; the keys are what the UI shows.
    "neon-lime":    {"bg": "#D4FF3A", "fg": "#0B0B0F", "shape": "pill"},
    "ink":          {"bg": "#0B0B0F", "fg": "#FFFFFF", "shape": "pill"},
    "candy":        {"bg": "#FF4D8D", "fg": "#FFFFFF", "shape": "pill"},
    "glass":        {"bg": "#FFFFFFCC", "fg": "#0B0B0F", "shape": "card"},
    "red-alert":    {"bg": "#FF2E2E", "fg": "#FFFFFF", "shape": "card"},
    "sky":          {"bg": "#2EA6FF", "fg": "#FFFFFF", "shape": "pill"},
    "earth":        {"bg": "#2D4A3E", "fg": "#F3E6C4", "shape": "card"},
    "gold":         {"bg": "#111111", "fg": "#F8D35A", "shape": "card"},
}
SHAPES = ("pill", "card", "ribbon")


def _parse_rgba(value: str, default_a: int = 255) -> tuple[int, int, int, int]:
    """#RRGGBB or #RRGGBBAA → (r, g, b, a). Invalid → (0,0,0,default_a)."""
    v = (value or "").strip()
    if v.startswith("#") and len(v) == 9:
        try:
            r = int(v[1:3], 16); g = int(v[3:5], 16)
            b = int(v[5:7], 16); a = int(v[7:9], 16)
            return r, g, b, a
        except ValueError:
            pass
    rgb = hex_rgb(v, (0, 0, 0))
    return (*rgb, default_a)


def _best_font(custom: str, bold: bool) -> str:
    """Pick the font; fall back to the first installed one that fits."""
    if custom and Path(custom).exists():
        return custom
    chain = FONT_CANDIDATES if bold else [p for p in FONT_CANDIDATES if "Bold" not in p] \
            + FONT_CANDIDATES
    for p in chain:
        if Path(p).exists():
            return p
    return font_path()  # last resort — montage picks something usable


def _wrap_for(draw, text: str, font, max_w: int, max_lines: int) -> list[str]:
    """Greedy word wrap bounded by a pixel width. Drops trailing words
    and adds an ellipsis when it would overflow max_lines."""
    out: list[str] = []
    for para in (text or "").splitlines() or [""]:
        words = para.split()
        if not words:
            out.append("")
            continue
        line = words[0]
        for w in words[1:]:
            trial = line + " " + w
            x0, _, x1, _ = draw.textbbox((0, 0), trial, font=font)
            if x1 - x0 > max_w and line:
                out.append(line)
                line = w
            else:
                line = trial
        out.append(line)
        if len(out) >= max_lines:
            break
    if len(out) > max_lines:
        out = out[:max_lines]
        out[-1] = out[-1].rstrip(" .,") + "…"
    return out


def render(path: Path, text: str, *, bg: str = "#D4FF3A", fg: str = "#0B0B0F",
           shape: str = "pill", width: int = 900, font_size: int = 72,
           padding: int = 44, radius: int = 48, border: str = "",
           border_width: int = 0, shadow: bool = True, emoji: str = "",
           max_lines: int = 3, bold: bool = True) -> Path:
    """Write a PNG with the text styled according to the dial settings.
    Returns the path."""
    from PIL import Image, ImageDraw, ImageFont
    if shape not in SHAPES:
        shape = "pill"
    bg_rgba = _parse_rgba(bg)
    fg_rgba = _parse_rgba(fg)
    border_rgba = _parse_rgba(border) if border_width > 0 and border else (0, 0, 0, 0)
    font_file = _best_font("", bold)
    try:
        fnt = ImageFont.truetype(font_file, font_size) if font_file else ImageFont.load_default()
    except OSError:
        fnt = ImageFont.load_default()
    tmp = Image.new("RGBA", (10, 10))
    draw = ImageDraw.Draw(tmp)
    # Lay text out inside (width - padding*2) and find the real height.
    display = (emoji + "  " if emoji else "") + (text or "")
    inner_w = max(100, width - padding * 2)
    lines = _wrap_for(draw, display, fnt, inner_w, max_lines) or [""]
    spacing = int(font_size * 0.22)
    bboxes = [draw.textbbox((0, 0), ln, font=fnt) for ln in lines]
    line_h = [(b[3] - b[1]) if ln else int(font_size * 0.8) for b, ln in zip(bboxes, lines)]
    block_w = max((b[2] - b[0]) for b in bboxes) if bboxes else 0
    block_h = sum(line_h) + spacing * max(0, len(lines) - 1)
    w = min(max(block_w + padding * 2, 140), width + padding * 2)
    h = block_h + padding * 2
    # Ribbon is a long, narrow pill; shape just tweaks the geometry.
    if shape == "ribbon":
        h = int(h * 0.85)
    img = Image.new("RGBA", (w + 20, h + 20), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    if shadow:
        # A soft drop shadow behind the shape — drawn as a blurred
        # rectangle offset down and right.
        from PIL import ImageFilter
        shadow_img = Image.new("RGBA", img.size, (0, 0, 0, 0))
        sd = ImageDraw.Draw(shadow_img)
        sd.rounded_rectangle((10, 12, 10 + w - 1, 12 + h - 1),
                             radius=radius if shape != "card" else max(16, radius // 2),
                             fill=(0, 0, 0, 110))
        shadow_img = shadow_img.filter(ImageFilter.GaussianBlur(10))
        img.alpha_composite(shadow_img)
    rect = (6, 6, 6 + w - 1, 6 + h - 1)
    rr = radius if shape != "card" else max(16, radius // 2)
    d.rounded_rectangle(rect, radius=rr, fill=bg_rgba,
                        outline=border_rgba if border_width > 0 else None,
                        width=border_width or 0)
    # Centre the text block in the rectangle; emoji is rendered as part of
    # the line text, so it inherits the font metrics (good enough for
    # Unicode presentation of common emoji; a dedicated emoji font would
    # look nicer, kept out for size).
    cy = rect[1] + padding
    for ln, bbox, lh in zip(lines, bboxes, line_h):
        lw = bbox[2] - bbox[0]
        cx = rect[0] + (w - lw) // 2
        d.text((cx, cy), ln, font=fnt, fill=fg_rgba)
        cy += lh + spacing
    img.save(path, "PNG")
    return path


def save_as_asset(db, text: str, settings: dict, *, name: str = "",
                  profile_id: int | None = None):
    """Render the banner and record it as an Asset row ready to be used
    by a montage preset."""
    from .models import Asset
    media = core.media_dir("banners")
    stem = f"banner-{int(time.time() * 1000)}"
    out = media / f"{stem}.png"
    render(out, text or "",
           bg=settings.get("bg", "#D4FF3A"),
           fg=settings.get("fg", "#0B0B0F"),
           shape=settings.get("shape", "pill"),
           width=int(settings.get("width") or 900),
           font_size=int(settings.get("font_size") or 72),
           padding=int(settings.get("padding") or 44),
           radius=int(settings.get("radius") or 48),
           border=str(settings.get("border") or ""),
           border_width=int(settings.get("border_width") or 0),
           shadow=bool(settings.get("shadow", True)),
           emoji=str(settings.get("emoji") or ""),
           max_lines=int(settings.get("max_lines") or 3),
           bold=bool(settings.get("bold", True)))
    img_w, img_h = 0, 0
    try:
        from PIL import Image
        img_w, img_h = Image.open(out).size
    except Exception:  # noqa: BLE001 — size is nice-to-have
        pass
    a = Asset(profile_id=profile_id, name=(name or (text or "banner"))[:200],
              kind="image", path=str(out), width=img_w, height=img_h,
              size=out.stat().st_size)
    db.add(a)
    db.commit()
    return a
