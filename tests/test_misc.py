"""Subtitles file, update checks and small helpers."""

import pytest

from app import subtitles, updates


def test_subtitle_lines_and_ass(tmp_path):
    words = [(0.0, 0.3, "раз"), (0.3, 0.6, "два"), (0.6, 0.9, "три"), (0.9, 1.2, "четыре"),
             (3.0, 3.4, "после"), (3.4, 3.8, "паузы")]
    lines = subtitles.chunks(words, per=3)
    assert [x[2] for x in lines] == ["раз два три", "четыре", "после паузы"]
    ass = subtitles.write_ass(tmp_path / "s.ass", words, (1080, 1920),
                              {"size": 72, "color": "#FFFF00", "outline": "#000000", "uppercase": True, "words": 3})
    text = ass.read_text(encoding="utf-8")
    assert "PlayResY: 1920" in text and "РАЗ ДВА ТРИ" in text and "&H0000FFFF" in text


def test_versions_and_notes():
    assert updates.newer("0.10.0", "0.9.9") and not updates.newer("0.2.0", "0.2.0")
    assert not updates.newer("junk", "0.1.0")
    log = "# Изменения\n\n## 0.3.0 — x\n- три\n\n## 0.2.1\n- два\n\n## 0.2.0\n- старое\n"
    assert updates.notes(log, "0.2.0", "0.3.0") == ["три", "два"]


def test_update_request_needs_the_server_updater(db):
    with pytest.raises(ValueError):
        updates.request(db, "me")
