"""ZIP attachment behavior, independent of the signed download route."""
import asyncio
import zipfile
from io import BytesIO
from pathlib import Path

import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

from app import bundle


def endpoint(entries):
    app = FastAPI()

    @app.api_route("/", methods=["GET", "HEAD"])
    def download(request: Request):
        return bundle.response(request, "ClipFlow-12.zip", entries)

    return TestClient(app)


def test_mixed_archive_and_download_headers(tmp_path):
    video, image, empty = (tmp_path / name for name in ("movie.mp4", "thumb.jpg", "empty.txt"))
    video.write_bytes(bytes(range(256)) * (bundle.CHUNK // 256 * 3 + 1))
    image.write_bytes(b"jpg")
    empty.touch()
    entries = [("part-1/video.mp4", video), ("part-1/cover.jpg", image),
               ("part-1/подпись.txt", "Снято у реки\n🎬".encode()), ("empty", empty),
               ("part-2/video.mp4", video), ("manifest.json", b"{}")]
    with endpoint(entries) as client:
        head = client.head("/")
        result = client.get("/", headers={"Range": "bytes=1-10"})
    assert head.status_code == result.status_code == 200
    assert not head.content and head.headers == result.headers
    assert head.headers["accept-ranges"] == "none"
    assert head.headers["content-disposition"] == 'attachment; filename="ClipFlow-12.zip"'
    assert head.headers["access-control-allow-origin"] == "https://web.telegram.org"
    assert head.headers["cache-control"] == "private, no-store"
    assert head.headers["content-type"] == "application/zip"
    assert int(head.headers["content-length"]) == len(result.content) == bundle.length(entries)
    with zipfile.ZipFile(BytesIO(result.content)) as archive:
        assert archive.namelist() == [name for name, _ in entries]
        assert archive.testzip() is None
        for name, source in entries:
            assert archive.getinfo(name).compress_type == zipfile.ZIP_STORED
            assert archive.read(name) == (source if isinstance(source, bytes) else source.read_bytes())


@pytest.mark.parametrize("entries", [[], [("caption.txt", b"")],
                                     [("a", b"a" * 500), ("b", b"b" * 513), ("c", b"c")],
                                     [(str(i), b"x" * 120) for i in range(7)]])
def test_exact_size_for_empty_and_zip64_archives(monkeypatch, entries):
    # Exercise both the 5% reserve for a local header and large offsets
    # in the central directory without actually transferring gigabytes.
    monkeypatch.setattr(zipfile, "ZIP64_LIMIT", 512)
    with endpoint(entries) as client:
        result = client.get("/")
    assert int(result.headers["content-length"]) == len(result.content) == bundle.length(entries)
    if len(entries) > 1:
        assert b"PK\x06\x06" in result.content
    with zipfile.ZipFile(BytesIO(result.content)) as archive:
        assert [(name, archive.read(name)) for name in archive.namelist()] == entries


def test_head_uses_only_metadata_for_large_files(tmp_path, monkeypatch):
    video = tmp_path / "large.mp4"
    size = 5 << 30
    with video.open("wb") as file:
        file.truncate(size)
    entries = [("large.mp4", video)]
    try:
        with endpoint(entries) as client:
            monkeypatch.setattr(Path, "open", lambda *a, **kw: pytest.fail("HEAD opened a file"))
            result = client.head("/")
            # Local header, data descriptor, central header and ZIP64 end records.
            overhead = 30 + 20 + 24 + 46 + 20 + 2 * len("large.mp4") + 56 + 20 + 22
            assert int(result.headers["content-length"]) == bundle.length(entries) == size + overhead
            assert not result.content
    finally:
        video.unlink()


def test_cleanup_before_request_returns_404(tmp_path):
    path = tmp_path / "old.mp4"
    path.write_bytes(b"original")
    entries = [("description.txt", b"text"), ("old.mp4", path)]
    assert bundle.length(entries) > 0
    path.unlink()
    with endpoint(entries) as client:
        assert client.head("/").status_code == client.get("/").status_code == 404
        path.mkdir()
        assert client.get("/").status_code == 404
    with pytest.raises(HTTPException) as error:
        bundle.length(entries)
    assert error.value.status_code == 404


@pytest.mark.parametrize("name", ["../movie.mp4", "c:/movie.mp4", "a\\b", "a//b", "/movie.mp4",
                                  "movie\0", "duplicate", "folder/./file", "z" * 65536],
                         ids=["relative", "drive", "backslash", "empty", "absolute", "null", "duplicate",
                              "dot", "too-long"])
def test_member_names(name):
    with pytest.raises(ValueError):
        bundle.length([("duplicate", b""), (name, b"")])


@pytest.mark.parametrize("change", ["delete", "replace", "truncate"])
def test_media_change_aborts_without_silent_partial_archive(tmp_path, change):
    first, later = tmp_path / "one", tmp_path / "two"
    first.write_bytes(b"a" * (bundle.CHUNK + 100))
    later.write_bytes(b"original")
    request = Request({"type": "http", "method": "GET"})
    reply = bundle.response(request, "test.zip", [("first", first), ("later", later)])
    received = bytearray()

    async def send(event):
        if not event.get("body"):
            return
        if not received:
            if change == "truncate":
                first.write_bytes(b"")
            elif change == "delete":
                later.unlink()
            else:
                replacement = tmp_path / "replacement"
                replacement.write_bytes(b"modified")
                replacement.replace(later)
        received.extend(event["body"])

    with pytest.raises(RuntimeError, match="Media"):
        asyncio.run(reply.stream_response(send))
    assert 0 < len(received) < int(reply.headers["content-length"])
    assert not zipfile.is_zipfile(BytesIO(received))


def test_interrupted_download_closes_active_file(tmp_path, monkeypatch):
    movie = tmp_path / "clip.mp4"
    movie.write_bytes(b"x" * bundle.CHUNK * 5)
    opened, original = [], Path.open

    def observe(*args, **kwargs):
        opened.append(original(*args, **kwargs))
        return opened[-1]

    monkeypatch.setattr(Path, "open", observe)
    request = Request({"type": "http", "method": "GET"})
    reply = bundle.response(request, "test.zip", [("part1", movie), ("part2", movie)])
    assert not opened

    async def scenario():
        disconnect = asyncio.Event()

        async def receive():
            await disconnect.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            if message.get("body"):
                assert len(opened) == 1 and opened[0].tell() == bundle.CHUNK
                disconnect.set()
                await asyncio.sleep(10)  # cancelled as soon as the disconnect is observed

        await asyncio.wait_for(reply(request.scope, receive, send), timeout=2)
        assert len(opened) == 1 and opened[0].closed

    asyncio.run(scenario())
