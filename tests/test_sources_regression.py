"""Source polling and download tests without live platform requests."""

from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from app import pipeline, sources
from app.models import Channel, Item


def fake_extractor(monkeypatch, extract):
    @contextmanager
    def ydl(opts):
        yield SimpleNamespace(extract_info=lambda url, **kw: extract(opts, url, **kw))
    monkeypatch.setattr(sources, "_ydl", ydl)


def test_channel_links_and_channel_id_fallback(monkeypatch):
    channel_id = "UC" + "x" * 22

    def extract(opts, url, download, process):
        assert url == "https://m.youtube.com/@channel"
        assert not download and not process
        return {"id": channel_id, "uploader_id": "@channel", "title": "Channel"}

    fake_extractor(monkeypatch, extract)
    assert sources.resolve_youtube(" m.youtube.com/@channel/shorts/?share=1 ") == (channel_id, "Channel")
    assert sources.tiktok_url("www.tiktok.com/@name/#top") == "https://www.tiktok.com/@name"
    assert sources.youtube_url("@handle/?si=extra") == "https://www.youtube.com/@handle"
    with pytest.raises(sources.SourceError):
        sources.tiktok_url("  @  ")


def test_feed_distinguishes_empty_channel_from_non_feed_response():
    with pytest.raises(sources.SourceError):
        sources.parse_youtube_feed("<html><body>Unavailable</body></html>")
    assert not sources.parse_youtube_feed('<feed xmlns="http://www.w3.org/2005/Atom"/>')["entries"]


def test_shorts_sources_merge_and_dedupe_before_poll_commit(db, monkeypatch):
    def entry(vid, sec, short=False):
        path = f"shorts/{vid}" if short else f"watch?v={vid}"
        return f"""<entry><yt:videoId> {vid} </yt:videoId>
            <link rel="self" href="feed"/><link rel="alternate" href="https://www.youtube.com/{path}"/>
            <published>2025-01-01T00:00:{sec:02}Z</published></entry>"""

    xml = ('<feed xmlns="http://www.w3.org/2005/Atom" xmlns:yt="http://www.youtube.com/xml/schemas/2015">'
           + entry("A", 5) + entry("A", 5, True) + entry("B", 3) + entry("B", 3)
           + entry("C", 4) + entry("D", 2) + entry("old", 1, True) + "</feed>")
    monkeypatch.setattr(sources.httpx, "get", lambda *a, **kw: httpx.Response(200, text=xml))
    fake_extractor(monkeypatch, lambda *a, **kw: {"entries": [{"id": "B"}, None, {"id": "other"}]})
    checked = []

    def head(url, **kw):
        checked.append(url.rsplit("/", 1)[1])
        return httpx.Response(200 if url.endswith("/C") else 302)

    monkeypatch.setattr(sources.httpx, "head", head)
    channel = Channel(name="YT", source_kind="youtube", source_id="channel",
                      only_shorts=True, since=1735689602)
    db.add(channel)
    db.commit()
    assert pipeline.poll_channel(db, channel) == 3
    assert sorted(checked) == ["C", "D"]
    items = db.query(Item).order_by(Item.id).all()
    assert [i.source_vid for i in items] == ["B", "C", "A"]
    assert all(i.url.endswith(f"/shorts/{i.source_vid}") for i in items)
    assert pipeline.poll_channel(db, channel) == 0


def test_missing_shorts_tab_does_not_discard_feed(monkeypatch):
    entry = dict(vid="abc", published=2, title="Short", description="", is_short=False)
    monkeypatch.setattr(sources, "_youtube_feed", lambda cid: {"entries": [entry]})
    fake_extractor(monkeypatch, lambda *a, **kw: None)
    monkeypatch.setattr(sources, "is_short", lambda vid: True)
    assert [f.vid for f in sources.poll_youtube("channel", 2, True)] == ["abc"]


def test_tiktok_uses_stable_links_dates_and_resolves_each_id_once(monkeypatch):
    entries = [
        {"id": "10", "url": "https://cdn.example/video.mp4?expires=1", "duration": "nan"},
        {"id": "10", "timestamp": "bad", "duration": "18.5"},
        {"id": "11", "timestamp": "100", "duration": "bad", "url": "https://cdn.example/video.mp4",
         "webpage_url": "https://www.tiktok.com/@original/video/11?track=1"},
        {"id": "11"}, {"id": "12", "timestamp": 99}, {"id": "13"}, {"id": "14"},
    ]
    fake_extractor(monkeypatch, lambda *a, **kw: {"entries": iter(entries)})
    calls = []

    def metadata(url):
        calls.append(url)
        if url.endswith("/13"):
            raise sources.SourceError("temporary outage")
        if url.endswith("/14"):
            return {"timestamp": 98}
        return {"timestamp": 120, "description": "caption", "duration": float("nan")}

    monkeypatch.setattr(sources, "video_info", metadata)
    videos = sources.poll_tiktok("@creator", since=100)
    assert [(v.vid, v.published_at, v.duration) for v in videos] == [("11", 100, 0), ("10", 120, 18.5)]
    assert videos[0].url == "https://www.tiktok.com/@original/video/11"
    assert videos[1].description == "caption"
    assert calls == [f"https://www.tiktok.com/@creator/video/{vid}" for vid in ("10", "13", "14")]


def test_tiktok_does_not_import_the_archive_after_metadata_failure(db, monkeypatch):
    fake_extractor(monkeypatch, lambda *a, **kw: {"entries": [{"id": "archive"}, {"id": "recent"}]})
    channel = Channel(name="TT", source_kind="tiktok", source_ref="@creator", since=100)
    db.add(channel)
    db.commit()

    def unavailable(url):
        raise sources.SourceError("unavailable")

    monkeypatch.setattr(sources, "video_info", unavailable)
    assert pipeline.poll_channel(db, channel) == 0
    assert "dates" in channel.poll_error
    assert db.query(Item).count() == 0
    monkeypatch.setattr(sources, "video_info", lambda url: {"timestamp": 101 if url.endswith("recent") else 1})
    assert pipeline.poll_channel(db, channel) == 1
    assert not channel.poll_error
    assert db.query(Item).one().source_vid == "recent"


def test_profile_extractor_errors_in_lazy_pages_become_channel_errors(monkeypatch):
    def entries():
        yield {"id": "1", "timestamp": 1}
        raise RuntimeError("missing page")

    fake_extractor(monkeypatch, lambda *a, **kw: {"entries": entries()})
    with pytest.raises(sources.SourceError, match="missing page"):
        sources.poll_tiktok("@name", 0)
    assert len(sources.poll_tiktok("@name", 0, limit=1)) == 1


def test_download_ignores_previous_attempts_and_video_only_tracks(tmp_path, monkeypatch):
    old = tmp_path / "clip.mp4"
    old.write_bytes(b"stale" * 100)

    def extract(opts, url, download):
        assert download and opts["noplaylist"] and not opts["skip_unavailable_fragments"]
        path = Path(opts["outtmpl"] % {"ext": "mp4"})
        path.with_suffix(".f137.mp4").write_bytes(b"video only" * 100)
        path.write_bytes(b"merged")
        return {"title": "Test", "requested_downloads": [{"filepath": str(path)}]}

    fake_extractor(monkeypatch, extract)
    path, info = sources.download("https://video.test/a", tmp_path, "clip")
    assert path == old and path.read_bytes() == b"merged"
    assert info["requested_downloads"][0]["filepath"] == str(path)
    assert list(tmp_path.iterdir()) == [old]


@pytest.mark.parametrize("failure", ["crash", "playlist", "empty", "track", "partial"])
def test_incomplete_download_leaves_previous_video_intact(tmp_path, monkeypatch, failure):
    old = tmp_path / "clip.mp4"
    old.write_bytes(b"old")

    def extract(opts, url, download):
        path = Path(opts["outtmpl"] % {"ext": "mp4"})
        path.with_suffix(".mp4.part").write_bytes(b"partial")
        if failure == "crash":
            raise RuntimeError("disconnected")
        if failure == "playlist":
            path.write_bytes(b"first video")
            return {"entries": [{"id": "one"}]}
        if failure == "track":
            path.with_suffix(".f137.mp4").write_bytes(b"video only")
        if failure == "empty":
            path.touch()
        return {}

    fake_extractor(monkeypatch, extract)
    with pytest.raises(sources.SourceError):
        sources.download("https://video.test/a", tmp_path, "clip")
    assert list(tmp_path.iterdir()) == [old]
    assert old.read_bytes() == b"old"
