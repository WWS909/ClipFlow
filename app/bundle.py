"""Stream an attachment from the existing media and a small set of generated files."""
from __future__ import annotations

import os
import re
import stat
import time
from contextlib import contextmanager
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from zipfile import ZIP_STORED, ZipFile, ZipInfo

from fastapi import HTTPException, Request
from fastapi.responses import Response, StreamingResponse

Entries = list[tuple[str, Path | bytes]]
Snapshots = dict[str, os.stat_result]
CHUNK = 256 * 1024


def _same_file(current: os.stat_result, expected: os.stat_result) -> bool:
    return (os.path.samestat(current, expected) and current.st_size == expected.st_size
            and current.st_mtime_ns == expected.st_mtime_ns)


@dataclass(frozen=True)
class _Member:
    name: str
    source: Path | bytes
    size: int
    snapshot: os.stat_result | None

    def info(self) -> ZipInfo:
        info = ZipInfo(self.name, time.localtime()[:6])
        info.file_size = self.size  # lets zipfile choose ZIP64 before the first write
        info.compress_type = ZIP_STORED
        return info

    @contextmanager
    def reader(self):
        if isinstance(self.source, bytes):
            with BytesIO(self.source) as data:
                yield data
            return
        # Once the headers have gone out we cannot switch to a 404. Abort the
        # stream on a cleanup race instead of returning a valid but partial ZIP.
        def check(f):
            if not _same_file(os.fstat(f.fileno()), self.snapshot):
                raise RuntimeError("Media changed during download")

        try:
            with self.source.open("rb") as data:
                check(data)
                yield data
                check(data)
        except OSError as exc:
            raise RuntimeError("Media unavailable during download") from exc


def _members(entries: Entries, snapshots: Snapshots | None = None) -> list[_Member]:
    names, members = set(), []
    for name, source in entries:
        if (name in names or any(c in name for c in "\\:\0") or len(name.encode()) > 65535
                or any(part in ("", ".", "..") for part in name.split("/"))):
            raise ValueError("Invalid or duplicate archive name")
        names.add(name)
        if isinstance(source, bytes):
            members.append(_Member(name, source, len(source), None))
            continue
        try:
            snapshot = source.stat()
        except OSError as exc:
            if snapshots is not None:
                raise HTTPException(409, "files changed, reopen the source") from exc
            raise HTTPException(404, "file is gone") from exc
        if snapshots is not None and (name not in snapshots or not _same_file(snapshot, snapshots[name])):
            raise HTTPException(409, "files changed, reopen the source")
        if not stat.S_ISREG(snapshot.st_mode):
            raise HTTPException(404, "file is gone")
        members.append(_Member(name, source, snapshot.st_size, snapshot))
    return members


class _Sink:
    """A non-seekable file. ZIP data descriptors follow each file's contents."""

    def __init__(self, *, count_only: bool = False):
        self.position = 0
        self.pending = None if count_only else []

    def tell(self):
        return self.position

    def write(self, block):
        if self.pending is not None:
            self.pending.append(block)
        self.position += len(block)
        return len(block)

    def flush(self):
        pass

    def take(self):
        block = b"".join(self.pending)
        self.pending.clear()
        return block


def _length(members: list[_Member]) -> int:
    # Dry run on the same kind of sink. For ZIP_STORED we can advance past
    # the data without reading it. CRC fields have fixed width. Restore the
    # sizes after the empty write so zipfile sizes the ZIP64 directory too.
    sink = _Sink(count_only=True)
    with ZipFile(sink, "w") as archive:
        for member in members:
            with archive.open(member.info(), "w"):
                sink.position += member.size
            info = archive.getinfo(member.name)
            info.file_size = info.compress_size = member.size
    return sink.position


def length(entries: Entries, *, snapshots: Snapshots | None = None) -> int:
    """Exact byte count for the download prompt, without opening the media."""
    return _length(_members(entries, snapshots))


def _stream(members: list[_Member]):
    sink = _Sink()
    with ZipFile(sink, "w") as archive:
        for member in members:
            with member.reader() as source, archive.open(member.info(), "w") as target:
                left = member.size
                while left:
                    block = source.read(min(CHUNK, left))
                    if not block:
                        raise RuntimeError("Media truncated during download")
                    left -= target.write(block)
                    yield sink.take()
    yield sink.take()  # last descriptor, central directory and ZIP end records


class _Download(StreamingResponse):
    def __init__(self, members, headers):
        self.chunks = _stream(members)
        super().__init__(self.chunks, media_type="application/zip", headers=headers)

    async def stream_response(self, send):
        try:
            await super().stream_response(send)
        finally:
            # Starlette's thread-pool iterator can outlive an aborted send.
            self.chunks.close()


def response(request: Request, filename: str, entries: Entries, *, snapshots: Snapshots | None = None) -> Response:
    """Serve a complete ZIP. The signed URL and access checks belong to the caller."""
    if not re.fullmatch(r"[\w.-]+\.zip", filename, re.ASCII):
        raise ValueError("Invalid ZIP filename")
    members = _members(entries, snapshots)
    headers = {"Content-Disposition": f'attachment; filename="{filename}"',
               "Content-Length": str(_length(members)), "Accept-Ranges": "none",
               "Cache-Control": "private, no-store",
               "Access-Control-Allow-Origin": "https://web.telegram.org"}
    if request.method == "HEAD":
        return Response(media_type="application/zip", headers=headers)
    return _Download(members, headers)
