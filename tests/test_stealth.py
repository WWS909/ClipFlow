"""Browser-stealth fingerprint and init script."""
from __future__ import annotations

from app import stealth


def test_fingerprint_is_stable_per_account():
    a = stealth.build_fingerprint(1234)
    b = stealth.build_fingerprint(1234)
    assert a == b


def test_fingerprint_differs_per_account():
    a = stealth.build_fingerprint(1)
    b = stealth.build_fingerprint(2)
    # At least the UA or the WebGL renderer should differ between accounts
    # — the whole point is a unique device identity per account.
    assert (a["ua"], a["webgl_renderer"]) != (b["ua"], b["webgl_renderer"])


def test_fingerprint_fields_present_and_typed():
    fp = stealth.build_fingerprint(42)
    for k in ("ua", "platform", "ch_ua_platform", "webgl_vendor",
              "webgl_renderer", "locale", "timezone"):
        assert isinstance(fp[k], str) and fp[k]
    for k in ("screen_w", "screen_h", "hardware_concurrency", "device_memory",
              "canvas_seed", "audio_seed"):
        assert isinstance(fp[k], int) and fp[k] > 0
    assert fp["languages"] and fp["languages"][0] == fp["locale"]


def test_mac_platform_gets_apple_gpu():
    # Draw a few; a Win fingerprint should never report an Apple GPU.
    for i in range(50):
        fp = stealth.build_fingerprint(i)
        if fp["platform"] == "MacIntel":
            assert fp["webgl_vendor"] == "Apple Inc."
        elif fp["platform"] == "Win32":
            assert "D3D11" in fp["webgl_renderer"]


def test_load_or_make_persists_fingerprint(tmp_path):
    first = stealth.load_or_make(tmp_path, 7)
    saved = (tmp_path / "fingerprint.json").read_text()
    assert first["ua"] in saved
    # A second call must read the file, not pick a fresh one.
    second = stealth.load_or_make(tmp_path, 7)
    assert first == second


def test_init_script_contains_patches_for_fingerprint():
    fp = stealth.build_fingerprint(99)
    js = stealth.init_script(fp)
    # The bits that matter most for detection:
    assert "navigator.webdriver" not in js or "undefined" in js
    assert "webdriver" in js
    assert fp["webgl_vendor"] in js
    assert fp["webgl_renderer"] in js
    assert str(fp["hardware_concurrency"]) in js
    assert str(fp["device_memory"]) in js
    assert fp["platform"] in js
    # One of the automation globals we clear.
    assert "cdc_" in js
    # Canvas noise hook present.
    assert "toDataURL" in js and "putImageData" in js
    # Each patch block wrapped — a failure in one must not kill the rest.
    assert "try {" in js


def test_launch_overrides_drops_automation_flag():
    over = stealth.launch_overrides()
    assert "--enable-automation" in over["ignore_default_args"]
    assert any("AutomationControlled" in a for a in over["args_extra"])
