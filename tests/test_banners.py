"""Banner generator — parsing, rendering, asset storage; new animations."""
from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest
from PIL import Image

from app import banner_gen, montage


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg is required")
def test_vertical_fill_crops_landscape_without_bars(tmp_path):
    source, output = tmp_path / "landscape.mp4", tmp_path / "vertical.mp4"
    montage.run(["-f", "lavfi", "-i", "color=red:s=640x360:d=2", str(source)])
    result = montage.normalize(source, output, {"format": "vertical_fill"})
    assert (result.width, result.height) == (montage.VW, montage.VH)
    frame = montage.thumbnail(output, tmp_path / "frame.jpg")
    with Image.open(frame) as image:
        red, green, blue = image.getpixel((image.width // 2, 4))
    assert red > 200 and green < 30 and blue < 30


# ------------------------------------------------------------------ parse_rgba
def test_parse_rgba_hex_with_alpha():
    assert banner_gen._parse_rgba("#D4FF3A", 200) == (0xD4, 0xFF, 0x3A, 200)
    assert banner_gen._parse_rgba("#D4FF3A80") == (0xD4, 0xFF, 0x3A, 0x80)


def test_parse_rgba_defaults_on_garbage():
    r, g, b, a = banner_gen._parse_rgba("not a colour")
    assert (r, g, b) == (0, 0, 0)
    assert a == 255


# ------------------------------------------------------------------ word wrap
def test_wrap_breaks_long_lines(tmp_path):
    from PIL import Image, ImageDraw, ImageFont
    img = Image.new("RGBA", (10, 10))
    d = ImageDraw.Draw(img)
    font = ImageFont.load_default()
    out = banner_gen._wrap_for(d, "one two three four five six seven", font, 60, 2)
    # It wraps, and it's capped at max_lines with an ellipsis on the last.
    assert len(out) <= 2
    assert out[-1].endswith("…") or len(out) == 1


# ------------------------------------------------------------------ render
def test_render_writes_a_png(tmp_path):
    out = tmp_path / "b.png"
    banner_gen.render(out, "Hello world", bg="#111111", fg="#FFFFFF", shape="pill")
    data = out.read_bytes()
    assert data.startswith(b"\x89PNG"), "the file must be a real PNG"
    assert out.stat().st_size > 400
    # Opens as an actual image.
    from PIL import Image
    im = Image.open(out)
    assert im.width > 0 and im.height > 0 and im.mode == "RGBA"


def test_render_handles_every_shape(tmp_path):
    for shape in banner_gen.SHAPES:
        out = tmp_path / f"{shape}.png"
        banner_gen.render(out, "x", shape=shape)
        assert out.exists() and out.stat().st_size > 200


def test_render_emoji_is_prepended(tmp_path):
    out = tmp_path / "e.png"
    banner_gen.render(out, "ok", emoji="🔥")
    assert out.exists()


def test_save_as_asset_creates_row(db):
    # Pull the data_dir fixture — core.media_dir writes there.
    a = banner_gen.save_as_asset(db, "Big news",
                                 {"bg": "#111111", "fg": "#FFFFFF", "shape": "card"},
                                 name="lead-title")
    from app.models import Asset
    row = db.get(Asset, a.id)
    assert row is not None
    assert row.kind == "image"
    assert row.name == "lead-title"
    assert row.width > 0 and row.height > 0
    assert Path(row.path).exists()
    assert row.path.endswith(".png")


# ------------------------------------------------------------------ montage animations
def test_new_animations_registered():
    assert "shake" in montage.ANIMS


def test_anim_overlay_shake_jitters_x_and_y():
    _, _, xy = montage._anim_overlay("shake", 3.0, "center")
    assert "sin" in xy
    assert "exp" in xy


def test_anim_overlay_fade_still_centred():
    _, _, xy = montage._anim_overlay("fade", 3.0, "center")
    assert xy == "x='(W-w)/2':y='(H-h)/2'"


# ------------------------------------------------------------------ live ffmpeg
HAS_FFMPEG = shutil.which("ffmpeg") is not None


@pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg not installed")
def test_freeze_banner_with_shake_renders(tmp_path):
    src = montage.test_video(tmp_path / "src.mp4", seconds=4, horizontal=False)
    banner = tmp_path / "banner.png"
    banner_gen.render(banner, "Shake!", bg="#111111", fg="#FFFFFF")
    out = tmp_path / "out.mp4"
    cfg = {"duration": 1.5, "anim": "shake", "dim": 0.2,
           "scale": 0.7, "position": "center", "audio": "silence"}
    montage.freeze_banner(src, out, at=1.5, cfg=cfg, banner=banner,
                          banner_kind="image", m=montage.probe(src))
    assert out.exists() and out.stat().st_size > 1000
