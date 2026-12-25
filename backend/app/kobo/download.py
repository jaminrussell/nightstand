"""Byte-exact file downloads, and the proof that a Kobo received a file (section 5.6)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sqlite3
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

import anyio.to_thread
from starlette.requests import Request
from starlette.responses import Response
from starlette.types import Receive, Scope, Send

from app.db import now_ms

log = logging.getLogger(__name__)

CHUNK = 64 * 1024
MEDIA_TYPE = "application/epub+zip"

_running: set[asyncio.Future[None]] = set()


def _keep(work: Awaitable[None]) -> asyncio.Future[None]:
    """Hold a reference, so that the work finishes even when its request is cancelled."""
    task = asyncio.ensure_future(work)
    _running.add(task)
    task.add_done_callback(_running.discard)
    return task


Range = tuple[int, int]  # start, end; the end is not included
# Called once after each GET with the bytes that were handed to the connection.
OnSent = Callable[[Range, bool], Awaitable[None]]


class FileDamaged(Exception):
    """The stored file is missing or has the wrong size. Its bytes must not be sent."""


def parse_range(header: str | None, size: int) -> Range | None:
    """One byte range. None: ignore the header and send the file. ValueError: 416."""
    match = re.fullmatch(r"\s*bytes\s*=\s*(\d*)\s*-\s*(\d*)\s*", header or "", re.IGNORECASE)
    if not match or not (match[1] or match[2]):
        return None
    if not match[1]:  # the last N bytes
        length = int(match[2])
        if length == 0:
            raise ValueError("empty range")
        return max(0, size - length), size
    start = int(match[1])
    if match[2] and int(match[2]) < start:
        return None
    if start >= size:
        raise ValueError("range starts after the end")
    end = int(match[2]) if match[2] else size - 1
    return start, min(end, size - 1) + 1


def merge(ranges: list[Range]) -> list[Range]:
    merged: list[Range] = []
    for start, end in sorted(r for r in ranges if r[0] < r[1]):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


class FileDownload(Response):
    """`GET` and `HEAD` for one stored file, with one byte range.

    The file is opened before the first byte goes out, so a wrong size can still give an error.
    """

    def __init__(
        self,
        path: Path,
        size: int,
        sha256: str,
        filename: str,
        request: Request,
        on_sent: OnSent | None = None,
    ) -> None:
        self.head = request.method == "HEAD"
        self.on_sent = on_sent
        self.background = None
        self.body = b""
        extension = ".kepub.epub" if path.name.endswith(".kepub.epub") else ".epub"
        name = re.sub(r"[\x00-\x1f/\\]+", " ", filename).strip()[:150] or "book"
        etag = f'"{sha256}"'
        headers = {
            "Content-Type": MEDIA_TYPE,
            "Accept-Ranges": "bytes",
            "ETag": etag,
            "Cache-Control": "private, no-transform",
            "Content-Disposition": (
                f'attachment; filename="book{extension}"; '
                f"filename*=UTF-8''{quote(name + extension, safe='')}"
            ),
        }
        self.range: Range = (0, size)
        self.status_code = 200
        wanted = request.headers.get("range")
        condition = request.headers.get("if-range")
        if wanted and not self.head and (condition is None or condition.strip() == etag):
            try:
                part = parse_range(wanted, size)
            except ValueError:
                self.status_code, self.range = 416, (0, 0)
                headers["Content-Range"] = f"bytes */{size}"
            else:
                if part:
                    self.status_code, self.range = 206, part
                    headers["Content-Range"] = f"bytes {part[0]}-{part[1] - 1}/{size}"
        headers["Content-Length"] = str(self.range[1] - self.range[0])
        self.init_headers(headers)

        self.file = None
        try:
            file = path.open("rb")
        except OSError as error:
            raise FileDamaged(str(path)) from error
        if os.fstat(file.fileno()).st_size != size:
            file.close()
            raise FileDamaged(str(path))
        self.file = file

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        assert self.file is not None
        gone = asyncio.Event()

        async def watch() -> None:
            while (await receive())["type"] != "http.disconnect":
                pass
            gone.set()

        start, end = self.range
        position = start
        watcher = asyncio.create_task(watch())
        finished = False
        try:
            await send(
                {
                    "type": "http.response.start",
                    "status": self.status_code,
                    "headers": self.raw_headers,
                }
            )
            if not self.head:
                self.file.seek(start)
                while position < end and not gone.is_set():
                    size = min(CHUNK, end - position)
                    chunk = await anyio.to_thread.run_sync(self.file.read, size)
                    if not chunk:
                        raise FileDamaged("the file became shorter")
                    await send({"type": "http.response.body", "body": chunk, "more_body": True})
                    position += len(chunk)
                await asyncio.sleep(0)  # let the watcher see a connection that just closed
            if not gone.is_set():
                await send({"type": "http.response.body", "body": b"", "more_body": False})
                finished = position == end
        except OSError:
            log.info("a download stopped early")
        finally:
            watcher.cancel()
            self.file.close()
            if self.on_sent and not self.head and position > start:
                # Also record when the server cancels this request.
                await asyncio.shield(_keep(self.on_sent((start, position), finished)))


# -- Proof of delivery -------------------------------------------------------------------------


@dataclass(frozen=True)
class Delivery:
    """What changed when a download completed."""

    item_id: int | None
    job_ids: list[str]


def record_transfer(
    conn: sqlite3.Connection,
    device_id: int,
    kobo_uuid: str,
    sha256: str,
    size: int,
    sent: Range,
    finished: bool,
) -> Delivery | None:
    """Add one transfer. Returns a `Delivery` when the device now has the whole file.

    An aborted transfer is not proof. But when the device later asks for the rest, starting
    inside the part that we did send, it tells us that it has everything before that point.
    """
    conn.execute(
        "INSERT INTO deliveries (device_id, kobo_uuid, sha256) VALUES (?, ?, ?)"
        " ON CONFLICT DO NOTHING",
        (device_id, kobo_uuid, sha256),
    )
    key = (device_id, kobo_uuid, sha256)
    where = " WHERE device_id = ? AND kobo_uuid = ? AND sha256 = ?"
    row = conn.execute(f"SELECT * FROM deliveries{where}", key).fetchone()
    done: list[Range] = [(a, b) for a, b in json.loads(row["ranges"])]
    partial: list[Range] = [(a, b) for a, b in json.loads(row["partial"])]
    if finished:
        done += [(a, sent[0]) for a, b in partial if a < sent[0] <= b]
        done = merge([*done, sent])
    else:
        partial = merge([*partial, sent])
    if not finished or done != [(0, size)]:
        conn.execute(
            f"UPDATE deliveries SET ranges = ?, partial = ?{where}",
            (json.dumps(done), json.dumps(partial), *key),
        )
        return None

    now = now_ms()
    conn.execute(
        "UPDATE deliveries SET ranges = ?, partial = '[]', proven = fingerprint,"
        f" completed_at = COALESCE(completed_at, ?){where}",
        (json.dumps(done), now, *key),
    )
    return mark_synced(conn, kobo_uuid, now)


def mark_synced(conn: sqlite3.Connection, kobo_uuid: str, now: int) -> Delivery:
    """Finish the jobs of this book: the Kobo has the file."""
    item = conn.execute(
        "SELECT id FROM library_items WHERE kobo_uuid = ?", (kobo_uuid,)
    ).fetchone()
    if item is None:
        return Delivery(None, [])
    jobs = conn.execute(
        "UPDATE jobs SET state = 'SYNCED_TO_KOBO', state_changed_at = ?1, updated_at = ?1,"
        " deadline_at = NULL WHERE library_item_id = ?2 AND state = 'READY_TO_SYNC' RETURNING id",
        (now, item["id"]),
    ).fetchall()
    conn.executemany(
        "INSERT INTO job_events (job_id, at, state, message) VALUES (?, ?, 'SYNCED_TO_KOBO', ?)",
        [(job["id"], now, "The Kobo downloaded the book.") for job in jobs],
    )
    return Delivery(item["id"], [job["id"] for job in jobs])
