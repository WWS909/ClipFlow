"""Small, offline ffmpeg fixtures for the render pipeline."""

import json
import shutil
import subprocess

import pytest
from PIL import Image, ImageChops

from app import montage, subtitles


ffmpeg = pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")),
                            reason="ffmpeg and ffprobe required")


def _streams(path):
    result = subprocess.check_output([
        montage.FFPROBE, "-v", "error", "-show_entries",
        "stream=codec_type,codec_name,duration,sample_rate,channels", "-of", "json", str(path),
    ])
    return {s["codec_type"]: s for s in json.loads(result)["streams"]}


@ffmpeg
@pytest.mark.parametrize("sound_length", [None, 0.25, 4.0])
def test_simple_render_matches_audio_to_picture(tmp_path, monkeypatch, sound_length):
    src = tmp_path / "source.mp4"
    sound = ["-f", "lavfi", "-i", f"sine=duration={sound_length}"] if sound_length else []
    montage.run(["-f", "lavfi", "-i", "testsrc2=size=160x90:rate=30:duration=2", *sound, str(src)])
    calls = []
    original = montage.run

    def record(args):
        calls.append(args)
        original(args)

    monkeypatch.setattr(montage, "run", record)
    work = tmp_path / "work"
    output, = montage.render(src, work, {"format": "keep", "trim_start": 0.5, "trim_end": 0.25})
    assert len(calls) == 1
    assert list(work.iterdir()) == [output.path]
    assert (output.part, output.parts) == (1, 1)
    assert output.duration == pytest.approx(1.25, abs=0.04)
    streams = _streams(output.path)
    assert streams["video"]["codec_name"] == "h264"
    assert streams["audio"]["codec_name"] == "aac"
    assert streams["audio"]["channels"] == 2 and streams["audio"]["sample_rate"] == "44100"
    assert float(streams["audio"]["duration"]) == pytest.approx(output.duration, abs=0.04)
    data = output.path.read_bytes()
    assert 0 < data.index(b"moov") < data.index(b"mdat")


@ffmpeg
def test_audio_tail_does_not_break_last_frame_banner(tmp_path):
    src, banner = tmp_path / "source.mp4", tmp_path / "tall.png"
    montage.run(["-f", "lavfi", "-i", "color=blue:size=320x180:rate=30:duration=2",
                 "-f", "lavfi", "-i", "sine=duration=4", str(src)])
    Image.new("RGB", (40, 120), "red").save(banner)
    output, = montage.render(src, tmp_path / "work", {
        "format": "keep", "end": {"enabled": True, "asset_id": 1, "duration": 1, "anim": "none"},
    }, assets={1: {"path": banner, "kind": "image"}})
    assert output.duration == pytest.approx(3, abs=0.08)
    with Image.open(montage.thumbnail(output.path, tmp_path / "sample.jpg", 2.5)) as frame:
        assert frame.getpixel((frame.width // 2, frame.height // 2))[0] > 200
        assert frame.getpixel((frame.width // 4, frame.height // 2))[0] < 40


@ffmpeg
@pytest.mark.parametrize("mode,red_top", [("vertical", True), ("vertical_fill", False)])
def test_tall_phone_video_only_crops_in_fill_mode(tmp_path, monkeypatch, mode, red_top):
    monkeypatch.setattr(montage, "VW", 180)
    monkeypatch.setattr(montage, "VH", 320)
    src = tmp_path / "phone.mp4"
    montage.run(["-f", "lavfi", "-i", "color=blue:size=100x260:d=1.2,drawbox=0:0:100:20:red:t=fill",
                 str(src)])
    output, = montage.render(src, tmp_path / "work", {"format": mode})
    with Image.open(montage.thumbnail(output.path, tmp_path / "sample.jpg")) as frame:
        assert (frame.getpixel((frame.width // 2, 12))[0] > 200) == red_top


@ffmpeg
def test_caption_path_and_two_parts_with_bottom_labels(tmp_path):
    src = tmp_path / "source.mp4"
    montage.run(["-f", "lavfi", "-i", "color=black:size=320x180:d=6:r=30", str(src)])
    outputs = montage.render(src, tmp_path / "Joe's: [clips], backup; 1", {
        "format": "keep", "parts": {"enabled": True, "length": 5, "min_last": 0,
                                    "label_position": "bottom"},
        "subtitles": {"enabled": True, "position": "middle", "size": 140},
    }, transcriber=lambda path: [(0.5, 2.5, "Субтитры")])
    assert [(o.part, o.parts) for o in outputs] == [(1, 2), (2, 2)]
    assert all(o.duration == pytest.approx(3, abs=0.08) for o in outputs)
    assert set(outputs[0].path.parent.glob("*.mp4")) == {o.path for o in outputs}
    with Image.open(montage.thumbnail(outputs[0].path, tmp_path / "sample.jpg")) as frame:
        middle = frame.crop((0, frame.height // 3, frame.width, 2 * frame.height // 3))
        assert middle.convert("L").getextrema()[1] > 140


@ffmpeg
def test_preview_only_renders_first_part_with_real_total(tmp_path):
    src = tmp_path / "source.mp4"
    montage.run(["-f", "lavfi", "-i", "color=black:size=160x90:d=12:r=30", str(src)])
    progress = []
    output, = montage.render(src, tmp_path / "work", {
        "format": "keep", "parts": {"enabled": True, "length": 5, "min_last": 0},
        "intro": {"enabled": True, "duration": 1},
    }, title="Начало", progress=progress.append, first_part_only=True)
    assert progress == ["normalize", "part 1/3"]
    assert (output.part, output.parts) == (1, 3)
    assert output.duration == pytest.approx(5, abs=0.08)
    assert src.is_file() and list(output.path.parent.iterdir()) == [output.path]


@ffmpeg
def test_audio_cover_is_not_a_video(tmp_path):
    cover, src = tmp_path / "art.jpg", tmp_path / "audio.mp3"
    Image.new("RGB", (100, 100), "red").save(cover)
    montage.run(["-f", "lavfi", "-i", "sine=duration=1.5", "-i", str(cover),
                 "-map", "0:a", "-map", "1:v", "-c:v", "copy", "-disposition:v", "attached_pic",
                 str(src)])
    assert montage.probe(src).has_audio
    with pytest.raises(montage.MontageError, match="no video"):
        montage.render(src, tmp_path / "work", {})


def test_landscape_title_fits_inside_card(tmp_path):
    path = montage.text_card(tmp_path / "title.png", ["ШИРОКИЙ ЗАГОЛОВОК ДЛЯ ВИДЕО"] * 4,
                             (640, 360), montage.font_path(), 54, bg="#000000")
    with Image.open(path) as card:
        bounds = ImageChops.difference(card.convert("RGB"), Image.new("RGB", card.size)).getbbox()
    left, top, right, bottom = bounds
    assert left >= 30 and top >= 20 and right <= 610 and bottom <= 340


def test_ass_time_rollover_and_small_frame_margins(tmp_path):
    path = subtitles.write_ass(tmp_path / "small.ass", [(59.999, 60.305, "Строка\rдва"),
                               (3599.999, 3601, "Конец")], (180, 320), {"color": "XYZXYZ"})
    text = path.read_text(encoding="utf-8")
    assert "0:01:00.00" in text and "1:00:00.00" in text and "Строка два" in text
    assert "60.00" not in text and ",10,10,83," in text and "&H00FFFFFF" in text
