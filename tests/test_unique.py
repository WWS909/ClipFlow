"""Uniquification pass — plan numbers, filter chains, end-to-end render."""
from __future__ import annotations

import hashlib
import shutil
import subprocess
from pathlib import Path

import pytest

from app import montage, unique


CFG_FULL = {**unique.DEFAULTS, "enabled": True, "strength": 1.0}
CFG_OFF = {**unique.DEFAULTS, "enabled": False}


# ------------------------------------------------------------------ plan
def test_plan_is_deterministic():
    a = unique.plan(CFG_FULL, seed=42, duration=15.0)
    b = unique.plan(CFG_FULL, seed=42, duration=15.0)
    assert a == b


def test_plan_differs_per_seed():
    a = unique.plan(CFG_FULL, seed=1, duration=15.0)
    b = unique.plan(CFG_FULL, seed=2, duration=15.0)
    # The whole knob set should not collide; at least one number differs.
    assert a != b


def test_plan_stays_in_bounds_at_full_strength():
    k = unique.plan(CFG_FULL, seed=777, duration=20.0)
    assert 2 <= k.crop_px <= 6
    assert abs(k.rotate_deg) <= 0.4
    assert 0.97 <= k.tempo <= 1.03
    assert abs(k.hue_deg) <= 9.0
    assert 0.97 <= k.sat <= 1.03
    assert abs(k.bright) <= 0.03
    assert 0 <= k.grain <= 10
    assert abs(k.pitch_cents) <= 8.0
    assert abs(k.gain_db) <= 0.5
    assert 0.0 <= k.trim_head <= 0.12
    assert 0.0 <= k.trim_tail <= 0.12
    assert 19 <= k.crf <= 24


def test_plan_zero_strength_disables_motion_knobs():
    k = unique.plan({**CFG_FULL, "strength": 0.0}, seed=1, duration=10.0)
    assert k.crop_px == 0
    assert k.rotate_deg == 0.0
    assert k.tempo == 1.0
    assert k.hue_deg == 0.0
    assert k.bright == 0.0
    assert k.grain == 0
    assert k.pitch_cents == 0.0
    assert k.trim_head == 0.0 and k.trim_tail == 0.0


def test_plan_respects_section_toggles():
    cfg = {**CFG_FULL, "rotate": False, "pitch": False, "grain": False,
           "crop": False, "color": False, "tempo": False, "trim_edges": False}
    k = unique.plan(cfg, seed=1, duration=10.0)
    assert k.rotate_deg == 0.0
    assert k.pitch_cents == 0.0
    assert k.grain == 0
    assert k.crop_px == 0
    assert k.hue_deg == 0.0 and k.sat == 1.0 and k.bright == 0.0
    assert k.tempo == 1.0
    assert k.trim_head == 0.0


def test_flip_only_when_opted_in():
    assert unique.plan(CFG_FULL, seed=1, duration=5.0).flip_h is False
    assert unique.plan({**CFG_FULL, "flip": True}, seed=1, duration=5.0).flip_h is True


# ------------------------------------------------------------------ filter chains
def test_vf_contains_expected_filters():
    k = unique.plan(CFG_FULL, seed=100, duration=10.0)
    vf = unique._vf(k, 1080, 1920)
    assert "crop=" in vf and "scale=1080:1920" in vf
    assert "rotate=" in vf
    assert "hue=" in vf and "eq=" in vf
    assert "noise=alls=" in vf
    assert "setpts=" in vf and "fps=30" in vf


def test_vf_sizes_to_input():
    k = unique.plan(CFG_FULL, seed=100, duration=10.0)
    vf = unique._vf(k, 720, 1280)
    assert "scale=720:1280" in vf


def test_vf_skips_identity_with_strength_zero():
    k = unique.plan({**CFG_FULL, "strength": 0.0}, seed=1, duration=10.0)
    assert unique._vf(k, 1080, 1920) == "null"


def test_af_always_has_highpass():
    k = unique.plan(CFG_FULL, seed=1, duration=10.0)
    assert "highpass=f=25" in unique._af(k)


def test_af_pitch_uses_asetrate_and_atempo():
    k = unique.plan(CFG_FULL, seed=1, duration=10.0)
    af = unique._af(k)
    assert "asetrate=" in af and "aresample=44100" in af
    # atempo is skipped when tempo exactly cancels the pitch shift
    # (tempo_fix ≈ 1), which can happen by coincidence — fine.
    pitch_ratio = 2.0 ** (k.pitch_cents / 1200.0) if k.pitch_cents else 1.0
    tempo_fix = k.tempo / pitch_ratio
    assert "atempo=" in af or abs(tempo_fix - 1.0) < 1e-3


# ------------------------------------------------------------------ final_encode_args
def test_final_encode_args_randomises_crf_and_metadata():
    a = unique.final_encode_args(seed=1)
    b = unique.final_encode_args(seed=2)
    # They should differ in at least the CRF or the encoder tag.
    assert a != b
    assert "libx264" in a
    assert "+faststart" in a
    assert any("encoder=" in x for x in a)


# ------------------------------------------------------------------ live ffmpeg
HAS_FFMPEG = shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None


@pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg not installed")
def test_uniquify_produces_a_different_file(tmp_path):
    # Make a tiny test clip and run two different seeds through the pass.
    src = montage.test_video(tmp_path / "src.mp4", seconds=4, horizontal=False)
    out_a = tmp_path / "a.mp4"
    out_b = tmp_path / "b.mp4"
    unique.uniquify(src, out_a, CFG_FULL, seed=111)
    unique.uniquify(src, out_b, CFG_FULL, seed=222)
    hash_a = hashlib.sha256(out_a.read_bytes()).hexdigest()
    hash_b = hashlib.sha256(out_b.read_bytes()).hexdigest()
    # Different seeds -> different bits. Also both must differ from source.
    hash_src = hashlib.sha256(src.read_bytes()).hexdigest()
    assert hash_a != hash_b
    assert hash_a != hash_src
    # The clip is still a valid, playable video.
    m = montage.probe(out_a)
    assert m.width > 0 and m.duration > 0


@pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg not installed")
def test_uniquify_disabled_raises(tmp_path):
    src = montage.test_video(tmp_path / "src.mp4", seconds=2, horizontal=False)
    with pytest.raises(montage.MontageError):
        unique.uniquify(src, tmp_path / "out.mp4", CFG_OFF, seed=1)


@pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg not installed")
def test_uniquify_metadata_written(tmp_path):
    src = montage.test_video(tmp_path / "src.mp4", seconds=3, horizontal=False)
    out = tmp_path / "out.mp4"
    unique.uniquify(src, out, CFG_FULL, seed=42)
    # ffprobe the container-level tags.
    res = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries",
         "format_tags=encoder,creation_time,comment",
         "-of", "default=noprint_wrappers=1", str(out)],
        capture_output=True, text=True, check=True)
    body = res.stdout
    assert "encoder=" in body
    assert "creation_time=" in body
    assert "comment=" in body


# ------------------------------------------------------------------ montage integration
def test_montage_defaults_carry_unique_section():
    merged = montage.merged({})
    assert "unique" in merged
    assert merged["unique"]["enabled"] is False
    assert 0.0 <= merged["unique"]["strength"] <= 1.0


def test_montage_merged_preserves_unique_override():
    cfg = montage.merged({"unique": {"enabled": True, "strength": 0.3, "flip": True}})
    assert cfg["unique"]["enabled"] is True
    assert cfg["unique"]["strength"] == 0.3
    assert cfg["unique"]["flip"] is True
    # The untouched sub-keys fall back to defaults.
    assert cfg["unique"]["grain"] is True
