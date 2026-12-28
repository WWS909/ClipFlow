"""Check actual frames, cover selection and sound of the mobile clip editor."""
import subprocess
from pathlib import Path

import pytest
from PIL import Image

from app import cut, montage
from tests.test_montage_regression import _streams, ffmpeg


def settings(**changes):
    return dict({"start_ms": 0, "end_ms": 1000, "cover_ms": 0,
                 "layout": "keep", "focus": 50, "mute": False}, **changes)


def sound(path):
    return subprocess.check_output([montage.FFMPEG, "-v", "error", "-i", str(path),
                                    "-map", "0:a:0", "-f", "s16le", "-"])


def frames(path):
    pixels = subprocess.check_output([montage.FFMPEG, "-v", "error", "-i", str(path),
                                      "-vf", "scale=1:1", "-pix_fmt", "gray", "-f", "rawvideo", "-"])
    return [round((px - 28) / 58) for px in pixels]


def source(path, audio=True):
    args = ["-f", "lavfi", "-i",
            "nullsrc=size=96x64:rate=30:d=3.032,geq=lum='40+50*mod(N,4)':cb=128:cr=128"]
    if audio:
        args += ["-f", "lavfi", "-i", "sine=duration=3.1"]
    montage.run([*args, str(path)])
    return path


@ffmpeg
def test_trim_keeps_shared_boundary_and_last_cover(tmp_path):
    src = source(tmp_path / "input.mp4")
    original = src.read_bytes()
    retained = []
    for index, (start, end, count) in enumerate([(0, 1533, 46), (1533, 3050, 45)]):
        work = tmp_path / f"editor {index}"
        result = cut.render(src, work, **settings(start_ms=start, end_ms=end, cover_ms=end))
        assert set(work.iterdir()) == {result["video"], result["cover"]}
        assert result["duration"] == pytest.approx(count / montage.FPS, abs=.001)
        assert result["width"] == 96 and result["height"] == 64
        mp4 = result["video"].read_bytes()
        assert 0 < mp4.index(b"moov") < mp4.index(b"mdat")
        streams = _streams(result["video"])
        assert streams["video"]["codec_name"] == "h264" and streams["audio"]["codec_name"] == "aac"
        assert float(streams["audio"]["duration"]) == pytest.approx(result["duration"], abs=.04)
        assert any(sound(result["video"]))
        f = frames(result["video"])
        assert len(f) == count
        retained.extend(f)
        with Image.open(result["cover"]) as im:
            assert im.format == "JPEG" and im.size == (96, 64)
            assert round((im.convert("L").getpixel((48, 32)) - 28) / 58) == f[-1]
    assert retained == [i % 4 for i in range(91)]
    assert src.read_bytes() == original


@ffmpeg
@pytest.mark.parametrize("mute,audio", [(True, True), (False, False)])
def test_absolute_cover_and_silence(tmp_path, mute, audio):
    src = source(tmp_path / "input.mp4", audio=audio)
    result = cut.render(src, tmp_path / "out",
                        **settings(start_ms=1000, end_ms=2500, cover_ms=1633, mute=mute))
    pcm = sound(result["video"])
    assert len(pcm) >= 44100 * 4 and not any(pcm)
    with Image.open(result["cover"]) as im:
        assert round((im.convert("L").getpixel((45, 20)) - 28) / 58) == 49 % 4


@ffmpeg
@pytest.mark.parametrize("shape,axis", [("320x180", "x"), ("90x320", "y")])
def test_both_crop_axes_and_blurred_background(tmp_path, monkeypatch, shape, axis):
    monkeypatch.setattr(montage, "VW", 90)
    monkeypatch.setattr(montage, "VH", 160)
    src = tmp_path / "source.mp4"
    box = "0:0:160:180" if axis == "x" else "0:0:90:160"
    montage.run(["-f", "lavfi", "-i", f"color=blue:s={shape}:d=1.1:r=30,drawbox={box}:red:t=fill",
                 str(src)])
    for focus in (0, 100):
        r = cut.render(src, tmp_path / str(focus), **settings(layout="fill", focus=focus))
        assert (r["width"], r["height"]) == (90, 160)
        with Image.open(r["cover"]) as im:
            assert im.getpixel((45, 80))[0 if not focus else 2] > 220
    blurred = cut.render(src, tmp_path / "blur", **settings(layout="blur"))
    with Image.open(blurred["cover"]) as im:
        assert im.size == (90, 160)
        assert im.getpixel((28, 65))[0] > 220
        assert im.getpixel((59, 100))[2] > 220
        assert max(im.getpixel((3, 3))) > 40  # filled, not black bars


@ffmpeg
def test_short_existing_clip_and_single_frame_cover(tmp_path):
    src = tmp_path / "one.mp4"
    montage.run(["-f", "lavfi", "-i", "color=red:s=90x160:r=30:d=0.03", str(src)])
    out = cut.render(src, tmp_path / "out", **settings(end_ms=33, cover_ms=33))
    assert out["duration"] == pytest.approx(1/30, abs=.001)
    with Image.open(out["cover"]) as im:
        assert im.getpixel((40, 40))[0] > 225


@pytest.mark.parametrize("start,end,total", [
    (1, 1000, 1.5), (0, 599, .6), (-1, 1100, 2.0), (0, 2051, 2.0),
    (1000, 1000, 2.0), (0, 180001, 500), (True, 1500, 4.0),
])
def test_bad_intervals(start, end, total):
    with pytest.raises(cut.CutError, match="^range$"):
        cut._frames(total, start, end, start)


def test_maximum_and_rounding_tolerance():
    assert cut._frames(181.0, 1000, 181000, 181000) == (30, 5430, 5399)
    assert cut._frames(180.0, 0, 180025, 180025) == (0, 5400, 5399)
    with pytest.raises(cut.CutError, match="^cover$"):
        cut._frames(3.0, 500, 2000, 2100)


@pytest.mark.parametrize("key,value", [("focus", -1), ("focus", 101), ("focus", True),
                                        ("layout", "free"), ("mute", "false")])
def test_bad_options_before_encode(tmp_path, key, value):
    with pytest.raises(cut.CutError) as caught:
        cut.render(tmp_path / "missing", tmp_path / "out", **settings(**{key: value}))
    assert caught.value.code == key and not (tmp_path / "out").exists()


@ffmpeg
def test_failure_cleans_partial_files_and_preserves_original(tmp_path, monkeypatch):
    src = source(tmp_path / "video.mp4")
    with pytest.raises(cut.CutError, match="^render$"):
        cut.render(src, tmp_path, **settings())
    assert src.stat().st_size
    work = tmp_path / "job"

    def fail(args):
        Path(args[-1]).write_bytes(b"unfinished encoding")
        raise montage.MontageError("private filename")

    monkeypatch.setattr(montage, "run", fail)
    with pytest.raises(cut.CutError, match="^render$"):
        cut.render(src, work, **settings())
    assert not list(work.iterdir()) and src.stat().st_size
