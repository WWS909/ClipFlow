"""Offline regression tests for source geometry and precise editing boundaries."""
import subprocess

import pytest
from PIL import Image

from app import montage, subtitles
from tests.test_montage_regression import _streams, ffmpeg


@ffmpeg
def test_matroska_audio_tail_does_not_consume_end_trim(tmp_path):
    src = tmp_path / "audio-tail.mkv"
    montage.run(["-f", "lavfi", "-i", "color=red:s=160x90:r=30:d=1.5",
                 "-f", "lavfi", "-i", "sine=duration=3", "-c:a", "pcm_s16le", str(src)])
    assert montage.probe(src).duration == pytest.approx(1.5, abs=0.01)
    result, = montage.render(src, tmp_path / "work", {"format": "keep", "trim_end": 0.25})
    assert result.duration == pytest.approx(1.25, abs=0.04)
    assert float(_streams(result.path)["audio"]["duration"]) == pytest.approx(1.25, abs=0.04)


@ffmpeg
@pytest.mark.parametrize("mode", ["keep", "vertical", "vertical_fill"])
def test_anamorphic_recording_keeps_display_shape(tmp_path, monkeypatch, mode):
    monkeypatch.setattr(montage, "VW", 180)
    monkeypatch.setattr(montage, "VH", 320)
    src = tmp_path / "anamorphic.mp4"
    # The clip has a 9:16 raster but 2:1 pixels. In display space it is
    # wider than it is tall. A side marker should only be lost in fill mode.
    montage.run(["-f", "lavfi", "-i",
                 "color=red:s=180x320:d=1.2:r=30,drawbox=0:0:30:320:blue:t=fill,setsar=2",
                 str(src)])
    result, = montage.render(src, tmp_path / "work", {"format": mode, "blur_background": False})
    media = montage.probe(result.path)
    assert media.sample_aspect_ratio == 1
    assert (media.width, media.height) == ((360, 320) if mode == "keep" else (180, 320))
    with Image.open(montage.thumbnail(result.path, tmp_path / "frame.jpg")) as im:
        top = im.getpixel((im.width // 2, 6))
        left = im.getpixel((6, im.height // 2))
        assert (top[0] < 30) == (mode == "vertical")
        assert (left[2] > 200) == (mode != "vertical_fill")


def test_caption_chunks_stop_at_cut_even_without_a_pause(tmp_path):
    words = [(2.6, 2.85, "первый"), (2.86, 3.10, "ролик"), (3.12, 3.44, "второй")]
    cut = 92 / 30
    text = subtitles.write_ass(tmp_path / "s.ass", words, (360, 640), {}, breaks=(cut,)).read_text()
    lines = [line for line in text.splitlines() if line.startswith("Dialogue: ")]
    assert len(lines) == 2
    assert lines[0].endswith("первый ролик") and "0:00:03.06" in lines[0]
    assert lines[1].endswith(",,второй") and "0:00:03.12" in lines[1]


@ffmpeg
@pytest.mark.parametrize("count", [181, 304])
def test_split_preserves_every_normalized_frame_and_its_order(tmp_path, count):
    src = tmp_path / "source.mp4"
    # A rotating per-frame luma marker makes lost/duplicated frames visible
    # even if the output duration and total frame count happen to be correct.
    montage.run(["-f", "lavfi", "-i",
                 f"nullsrc=size=96x64:rate=30:d={(count - 0.1)/30},geq=lum='40+50*mod(N,4)':cb=128:cr=128",
                 "-f", "lavfi", "-i", f"sine=duration={count / 30}", str(src)])
    cfg = {"format": "keep", "parts": {"enabled": True, "length": 5, "min_last": 0, "label": ""}}
    results = montage.render(src, tmp_path / "work", cfg)
    assert len(results) == (2 if count == 181 else 3)
    frames = []
    for result in results:
        pixels = subprocess.check_output([montage.FFMPEG, "-v", "error", "-i", str(result.path),
                                        "-vf", "scale=1:1", "-pix_fmt", "gray", "-f", "rawvideo", "-"])
        frames.extend(round((px - 28) / 58) for px in pixels)
        assert result.duration == pytest.approx(len(pixels) / 30, abs=0.001)
    assert frames == [i % 4 for i in range(count)]


@ffmpeg
def test_animated_gif_banner_and_logo_loop_with_original_timing(tmp_path):
    src, gif = tmp_path / "source.mp4", tmp_path / "badge.GIF"
    montage.run(["-f", "lavfi", "-i", "color=black:s=180x320:d=2:r=30", str(src)])
    first = Image.new("RGB", (90, 50), "red")
    first.save(gif, save_all=True, append_images=[Image.new("RGB", first.size, "blue")], duration=300)
    output, = montage.render(src, tmp_path / "work", {
        "format": "keep",
        "banner": {"enabled": True, "asset_id": 1, "duration": 1.2, "anim": "none"},
        "logo": {"enabled": True, "asset_id": 1, "opacity": 1, "scale": 0.4, "corner": "tl", "margin": 4},
    }, assets={1: {"path": gif, "kind": "image"}})
    assert output.duration == pytest.approx(3.2, abs=0.05)
    for offset, component in [(0.12, 0), (0.44, 2), (0.76, 0)]:
        for start, point in [(0, (40, 40)), (1, (180, 320))]:
            with Image.open(montage.thumbnail(output.path, tmp_path / "frame.jpg", start + offset)) as frame:
                assert frame.getpixel(point)[component] > 180


@ffmpeg
def test_rotated_anamorphic_video_preserves_both_axes(tmp_path):
    src, rotated = tmp_path / "input.mp4", tmp_path / "phone.mp4"
    montage.run(["-f", "lavfi", "-i", "color=red:s=180x320:d=1.2,setsar=2", str(src)])
    try:
        montage.run(["-display_rotation:v:0", "90", "-i", str(src), "-c", "copy", str(rotated)])
    except montage.MontageError as exc:
        if "display_rotation" not in str(exc):
            raise
        # FFmpeg 5 on Debian Bookworm uses the rotate metadata tag instead.
        montage.run(["-i", str(src), "-metadata:s:v:0", "rotate=90", "-c", "copy", str(rotated)])
    info = montage.probe(rotated)
    assert (info.width, info.height, info.sample_aspect_ratio) == (320, 180, 0.5)
    media = montage.normalize(rotated, tmp_path / "upright.mp4", {"format": "keep"})
    assert (media.width, media.height, media.sample_aspect_ratio) == (320, 360, 1)
