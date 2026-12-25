"""A simulated Kobo against the real app (section 7).

`FakeNickel` keeps what a Kobo keeps: a sync token, books, files, positions, and collections. It
knows the server only through HTTP. `Wire` calls the ASGI app directly, so a test can lose an
answer or cut a transfer after an exact number of bytes.

Set `NIGHTSTAND_SIM_RUNS` to run more random histories.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import os
import random
import shutil
import sqlite3
import zipfile
import zlib
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
from fastapi import FastAPI
from PIL import Image

from app.artifacts.store import ArtifactStore, ImportedBook
from app.config import Settings
from app.db import now_ms
from app.kobo.store_proxy import StoreProxy
from app.routes_core import core_lifespan, install_core

BASE = "http://127.0.0.1:8787"
JSON = "application/json; charset=utf-8"
KEPUBIFY = next(
    (
        path
        for path in (
            os.environ.get("KEPUBIFY_PATH"),
            "/tmp/kobo-precheck/kepubify",
            shutil.which("kepubify"),
        )
        if path and Path(path).is_file()
    ),
    None,
)
SIM_RUNS = int(os.environ.get("NIGHTSTAND_SIM_RUNS", "25"))


def make_epub(title: str = "Test Book", author: str = "Ada Writer", filler: int = 0) -> bytes:
    """A small valid EPUB. `filler` adds bytes that do not compress."""
    cover = io.BytesIO()
    Image.new("RGB", (600, 900), "#335577").save(cover, "JPEG")
    text = "".join(f"<p>{title}. This is sentence {n} of the chapter.</p>" for n in range(500))
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("mimetype", "application/epub+zip", zipfile.ZIP_STORED)
        archive.writestr(
            "META-INF/container.xml",
            '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container" version="1.0">'
            '<rootfiles><rootfile full-path="OEBPS/book.opf"'
            ' media-type="application/oebps-package+xml"/></rootfiles></container>',
        )
        archive.writestr(
            "OEBPS/book.opf",
            '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="id">'
            '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
            f'<dc:identifier id="id">{title}</dc:identifier><dc:title>{title}</dc:title>'
            f"<dc:creator>{author}</dc:creator><dc:language>en</dc:language></metadata>"
            '<manifest><item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>'
            '<item id="cover" href="cover.jpg" media-type="image/jpeg" properties="cover-image"/>'
            '</manifest><spine><itemref idref="c1"/></spine></package>',
        )
        archive.writestr(
            "OEBPS/c1.xhtml",
            '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>One</title></head>'
            f"<body>{text}</body></html>",
        )
        archive.writestr("OEBPS/cover.jpg", cover.getvalue())
        if filler:
            archive.writestr("OEBPS/filler.bin", random.Random(1).randbytes(filler))
    return out.getvalue()


# -- Transport ---------------------------------------------------------------------------------


@dataclass
class Answer:
    status: int
    headers: dict[str, str]
    body: bytes

    def json(self) -> Any:
        return json.loads(self.body)


class Wire:
    def __init__(self, app: FastAPI) -> None:
        self.app = app

    async def __call__(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        data: Any = None,
        cut_after: int | None = None,
    ) -> Answer:
        """`cut_after`: the connection closes after this many body bytes arrived."""
        url = url.removeprefix(BASE)
        path, _, query = url.partition("?")
        all_headers = {"host": "127.0.0.1:8787", "origin": BASE, **(headers or {})}
        payload = data if isinstance(data, bytes) else b"" if data is None else json.dumps(data).encode()
        if data is not None:
            all_headers.setdefault("content-type", "application/json")
        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": method,
            "scheme": "http",
            "path": httpx.URL(BASE + path).path,
            "raw_path": path.encode(),
            "query_string": query.encode(),
            "root_path": "",
            "headers": [(k.lower().encode(), v.encode()) for k, v in all_headers.items()],
            "client": ("127.0.0.1", 50000),
            "server": ("127.0.0.1", 8787),
        }
        closed, asked = asyncio.Event(), False
        status, answer_headers, body = 0, {}, bytearray()

        async def receive() -> dict[str, Any]:
            nonlocal asked
            if not asked:
                asked = True
                return {"type": "http.request", "body": payload, "more_body": False}
            await closed.wait()
            return {"type": "http.disconnect"}

        async def send(message: dict[str, Any]) -> None:
            nonlocal status
            if closed.is_set():
                return  # like uvicorn: bytes after a disconnect go nowhere
            if message["type"] == "http.response.start":
                status = message["status"]
                answer_headers.update((k.decode(), v.decode()) for k, v in message["headers"])
                return
            body.extend(message.get("body", b""))
            if cut_after is not None and len(body) >= cut_after:
                del body[cut_after:]
                closed.set()
            elif not message.get("more_body"):
                closed.set()
            await asyncio.sleep(0)

        await self.app(scope, receive, send)
        return Answer(status, answer_headers, bytes(body))


# -- The device --------------------------------------------------------------------------------


class FakeNickel:
    def __init__(self, wire: Wire, api_endpoint: str, device_id: str = "N428-1234567890") -> None:
        self.wire, self.endpoint = wire, api_endpoint
        self.headers = {
            "x-kobo-deviceid": device_id,
            "x-kobo-devicemodel": "Kobo Libra Colour",
            "x-kobo-appversion": "4.46.23852",
        }
        self.resources: dict[str, str] = {}
        self.factory_reset()
        self.seen: Counter[str] = Counter()  # entitlements received per book
        self.last: list[dict[str, Any]] = []

    def factory_reset(self) -> None:
        self.token: str | None = None
        self.books: dict[str, dict[str, Any]] = {}
        self.files: dict[str, bytes] = {}
        self.positions: dict[str, dict[str, Any]] = {}
        self.tags: dict[str, dict[str, Any]] = {}

    async def call(self, method: str, url: str, **kwargs: Any) -> Answer:
        headers = {**self.headers, **kwargs.pop("headers", {})}
        answer = await self.wire(method, url, headers=headers, **kwargs)
        assert "x-kobo-sync" not in answer.headers, "x-kobo-sync makes the firmware loop"
        return answer

    async def boot(self) -> None:
        answer = await self.call("GET", f"{self.endpoint}/v1/initialization")
        assert answer.status == 200
        assert answer.headers["x-kobo-apitoken"] == "e30="
        self.resources = answer.json()["Resources"]
        answer = await self.call(
            "POST", f"{self.endpoint}/v1/auth/device", data={"UserKey": "abc", "DeviceId": "x"}
        )
        assert answer.status == 200
        assert answer.json()["TokenType"] == "Bearer"

    async def sync(self, *, lose_answer: bool = False, lose_token: bool = False) -> list[Any]:
        """One sync. The device can miss the whole answer, or apply it but not save the token."""
        headers = {"x-kobo-synctoken": self.token} if self.token else {}
        url = self.resources.get("library_sync", f"{self.endpoint}/v1/library/sync")
        answer = await self.call("GET", f"{url}?Filter=ALL", headers=headers)
        assert answer.status == 200, answer.body
        assert answer.headers["content-type"] == JSON
        objects = answer.json()
        assert len(objects) <= 100
        assert len(answer.headers["x-kobo-synctoken"]) < 200
        self.last = objects
        if lose_answer:
            return objects
        for item in objects:
            ((kind, value),) = item.items()
            getattr(self, f"on_{kind}")(value)
        if not lose_token:
            self.token = answer.headers["x-kobo-synctoken"]
        return objects

    async def settle(self, limit: int = 60) -> int:
        """Sync until nothing is left. Returns the number of syncs that had content."""
        for count in range(limit):
            if not await self.sync():
                return count
        raise AssertionError("the sync loops")

    # -- What the firmware does with each object --

    def on_NewEntitlement(self, value: dict[str, Any]) -> None:
        book_id = self._store_book(value)
        self.files.pop(book_id, None)  # the pessimistic reading of a replayed entitlement
        if state := value.get("ReadingState"):
            self.on_ChangedReadingState({"ReadingState": state})

    def on_ChangedEntitlement(self, value: dict[str, Any]) -> None:
        assert "ReadingState" not in value, "Kobo ignores a state in ChangedEntitlement"
        entitlement = value["BookEntitlement"]
        if not entitlement["IsRemoved"]:
            self._store_book(value)
            return
        assert value["BookMetadata"]["Title"]
        for part in (self.books, self.files, self.positions):
            part.pop(entitlement["Id"], None)

    def _store_book(self, value: dict[str, Any]) -> str:
        entitlement, metadata = value["BookEntitlement"], value["BookMetadata"]
        book_id = entitlement["Id"]
        assert not entitlement["IsRemoved"]
        assert metadata["DownloadUrls"]
        assert all(url["Size"] > 0 for url in metadata["DownloadUrls"])
        self.books[book_id] = metadata
        self.seen[book_id] += 1
        return book_id

    def on_ChangedReadingState(self, value: dict[str, Any]) -> None:
        state = value["ReadingState"]
        status, bookmark = state["StatusInfo"]["Status"], state["CurrentBookmark"]
        assert status != "ReadyToRead", "an empty state resets the book to page 1"
        if status == "Finished":
            assert not {"Location", "ProgressPercent", "ContentSourceProgressPercent"} & set(bookmark)
        else:
            assert bookmark["Location"]["Value"]
        old = self.positions.get(state["EntitlementId"], {})
        self.positions[state["EntitlementId"]] = {
            "status": status,
            "progress": bookmark.get("ProgressPercent", old.get("progress")),
            "location": bookmark.get("Location", old.get("location")),
        }

    def on_NewTag(self, value: dict[str, Any]) -> None:
        tag = value["Tag"]
        members = [item["RevisionId"] for item in tag["Items"]]
        assert set(members) <= self.books.keys(), "a collection names an unknown book"
        self.tags[tag["Id"]] = {"name": tag["Name"], "items": sorted(members)}

    on_ChangedTag = on_NewTag

    def on_DeletedTag(self, value: dict[str, Any]) -> None:
        self.tags.pop(value["Tag"]["Id"], None)

    # -- What the reader does --

    def url(self, book_id: str) -> str:
        return self.books[book_id]["DownloadUrls"][0]["Url"]

    async def download(self, book_id: str) -> bytes:
        answer = await self.call("GET", self.url(book_id))
        assert answer.status == 200
        assert len(answer.body) == self.books[book_id]["DownloadUrls"][0]["Size"]
        assert answer.headers["etag"] == f'"{hashlib.sha256(answer.body).hexdigest()}"'
        assert "content-encoding" not in answer.headers
        self.files[book_id] = answer.body
        return answer.body

    async def download_all(self) -> None:
        for book_id in list(self.books):
            if book_id not in self.files:
                await self.download(book_id)

    async def put_state(
        self,
        book_id: str,
        progress: int,
        when: str,
        status: str = "Reading",
        location: str | None = "kobo.12.3",
    ) -> Answer:
        bookmark: dict[str, Any] = {
            "LastModified": when,
            "ProgressPercent": progress,
            "ContentSourceProgressPercent": 12,
        }
        if location:
            bookmark["Location"] = {
                "Value": location,
                "Type": "KoboSpan",
                "Source": "OEBPS/c1.xhtml",
            }
        state = {
            "EntitlementId": book_id,
            "LastModified": when,
            "CurrentBookmark": bookmark,
            "Statistics": {
                "LastModified": when,
                "SpentReadingMinutes": 42,
                "RemainingTimeMinutes": 180,
            },
            "StatusInfo": {"LastModified": when, "Status": status, "TimesStartedReading": 1},
        }
        self.positions[book_id] = {
            "status": status,
            "progress": progress,
            "location": bookmark.get("Location"),
        }
        url = f"{self.endpoint}/v1/library/{book_id}/state"
        answer = await self.call("PUT", url, data={"ReadingStates": [state]})
        if answer.status == 200:
            assert answer.json()["RequestResult"] == "Success"
            assert answer.json()["UpdateResults"][0]["EntitlementId"] == book_id
        return answer


# -- The server --------------------------------------------------------------------------------


@dataclass
class FakeStore:
    """The Kobo Store. `mode` selects a fault."""

    mode: str = "off"
    calls: list[httpx.Request] = field(default_factory=list)
    objects: list[dict[str, Any]] = field(default_factory=list)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        assert request.url.host == "storeapi.kobo.com"
        if self.mode == "timeout":
            raise httpx.ConnectTimeout("no answer", request=request)
        if self.mode == "500":
            return httpx.Response(500, text="oops")
        if self.mode == "expired":
            return httpx.Response(401, json={"ResponseStatus": {"ErrorCode": "ExpiredToken"}})
        match request.url.path:
            case "/v1/initialization":
                live = {
                    "live_only": "https://storeapi.kobo.com/x",
                    "image_host": "https://cdn.kobo.com/book-images/",
                    "reading_services_host": "https://readingservices.kobo.com",
                }
                return httpx.Response(200, json={"Resources": live})
            case "/v1/library/sync":
                headers = {
                    "x-kobo-synctoken": "store.token.2",
                    "x-kobo-sync": "continue",
                    "x-kobo-sync-mode": "delta",
                    "x-kobo-recent-reads": "abc",
                }
                fresh = request.headers.get("x-kobo-synctoken") != "store.token.2"
                return httpx.Response(200, json=self.objects if fresh else [], headers=headers)
            case _:
                return httpx.Response(200, json={"TokenType": "Bearer", "From": "store"})


class Server:
    def __init__(self, app: FastAPI, fake_store: FakeStore) -> None:
        self.app, self.fake_store, self.wire = app, fake_store, Wire(app)
        self.db, self.store = app.state.db, app.state.store
        self.settings: Settings = app.state.settings
        self.samples: list[ImportedBook] = []

    def rows(self, sql: str, *args: Any) -> list[sqlite3.Row]:
        with self.db.read() as conn:
            return conn.execute(sql, args).fetchall()

    def run(self, sql: str, *args: Any) -> None:
        with self.db.write() as conn:
            conn.execute(sql, args)

    def add(self, title: str, sample: int = 0, replaces: int | None = None) -> int:
        with self.db.write() as conn:
            book = self.samples[sample]
            return self.store.commit_import(conn, 1, book, title=title, replaces_item_id=replaces)

    def add_job(self, item_id: int, job_id: str = "job1") -> None:
        now = now_ms()
        self.run(
            "INSERT INTO jobs (id, user_id, origin, state, library_item_id, state_changed_at,"
            " created_at, updated_at) VALUES (?, 1, 'upload', 'READY_TO_SYNC', ?, ?, ?, ?)",
            job_id, item_id, now, now, now,
        )  # fmt: skip

    def job_state(self, job_id: str = "job1") -> str:
        return self.rows("SELECT state FROM jobs WHERE id = ?", job_id)[0]["state"]

    def book_id(self, item_id: int) -> str:
        return self.rows("SELECT kobo_uuid FROM library_items WHERE id = ?", item_id)[0][0]

    async def api(self, method: str, path: str, data: Any = None, expect: int = 200) -> Any:
        answer = await self.wire(method, f"/api{path}", data=data)
        assert answer.status == expect, (answer.status, answer.body)
        return answer.json() if answer.body else None

    def kobo(self, device_id: str = "N428-1234567890") -> FakeNickel:
        token = self.rows("SELECT kobo_token FROM users WHERE id = 1")[0]["kobo_token"]
        return FakeNickel(self.wire, f"{BASE}/kobo/{token}", device_id)


def make_app(tmp_path: Path, fake_store: FakeStore, *, proxy: bool) -> FastAPI:
    settings = Settings(
        _env_file=None,
        public_base_url=BASE,
        auth_mode="none",
        data_dir=tmp_path / "data",
        drop_dir=tmp_path / "drop",
        kobo_store_proxy=proxy,
        kepubify_path=KEPUBIFY or "/nonexistent/kepubify",
    )
    app = FastAPI(lifespan=core_lifespan)
    client = httpx.AsyncClient(transport=httpx.MockTransport(fake_store))
    install_core(app, settings, proxy=StoreProxy(settings, client))
    return app


def import_samples(store: ArtifactStore, folder: Path) -> list[ImportedBook]:
    books = []
    for name in ("One", "Two"):
        path = folder / f"{name}.epub"
        path.write_bytes(make_epub(name))
        books.append(store.import_book(path))
    return books


@pytest.fixture
async def server(tmp_path: Path):
    fake_store = FakeStore()
    app = make_app(tmp_path, fake_store, proxy=False)
    async with core_lifespan(app):
        server = Server(app, fake_store)
        server.samples = import_samples(server.store, tmp_path)
        yield server


@pytest.fixture
async def proxied(server: Server):
    server.settings.kobo_store_proxy = True
    server.fake_store.mode = "ok"
    return server


# -- Scenarios ---------------------------------------------------------------------------------


async def test_01_first_sync(server: Server) -> None:
    item = server.add("Pride and Prejudice")
    server.add_job(item)
    kobo = server.kobo()
    await kobo.boot()
    assert kobo.resources["library_sync"] == f"{kobo.endpoint}/v1/library/sync"
    assert kobo.resources["reading_services_host"] == "https://readingservices.kobo.com"

    objects = await kobo.sync()
    assert [list(o) for o in objects] == [["NewEntitlement"]]
    assert "ReadingState" not in objects[0]["NewEntitlement"]
    ((book_id, metadata),) = kobo.books.items()
    if KEPUBIFY:
        assert metadata["DownloadUrls"][0]["Format"] == "KEPUB"
    assert (await server.api("GET", f"/library/{item}"))["kobo_status"] == "waiting"

    for template, extra in (("image_url_template", {}), ("image_url_quality_template", {})):
        url = kobo.resources[template].format(
            ImageId=metadata["CoverImageId"], Width=300, Height=400, Quality=90, IsGreyscale="true",
            **extra,
        )  # fmt: skip
        cover = await kobo.call("GET", url)
        assert cover.status == 200
        with Image.open(io.BytesIO(cover.body)) as image:
            assert image.format == "JPEG"
            assert image.size[0] <= 300
            assert image.size[1] <= 400
            assert image.mode == ("L" if "quality" in template else "RGB")

    assert server.job_state() == "READY_TO_SYNC"
    await kobo.download(book_id)
    assert server.job_state() == "SYNCED_TO_KOBO"
    assert (await server.api("GET", f"/library/{item}"))["kobo_status"] == "sent"

    await kobo.put_state(book_id, 7, "2026-12-25T18:30:00Z")
    view = await server.api("GET", f"/library/{item}")
    assert view["kobo_status"] == "confirmed"
    assert view["reading"]["progress"] == 7
    token = kobo.token
    assert await kobo.sync() == []
    assert kobo.token == token

    status = await server.api("GET", "/kobo")
    assert status["devices"][0]["model"] == "Kobo Libra Colour"
    assert status["devices"][0]["last_sync_ok"] is True
    assert status["waiting_count"] == 0


async def test_02_lost_answers(server: Server) -> None:
    for n in range(3):
        server.add(f"Book {n}")
    kobo = server.kobo()
    await kobo.sync()
    await kobo.download_all()

    # The answer is lost. The same token gives the same difference.
    late = server.add("Late")
    lost = await kobo.sync(lose_answer=True)
    assert len(lost) == 1
    again = await kobo.sync()
    assert len(again) == 1
    assert server.book_id(late) in kobo.books
    assert all(kobo.seen[book_id] == 1 for book_id in kobo.books)

    # The answer is applied and the file arrives, but the token is lost. No second copy.
    later = server.book_id(server.add("Later"))
    await kobo.sync(lose_token=True)
    await kobo.download(later)
    assert await kobo.sync() == []
    assert kobo.seen[later] == 1
    assert later in kobo.files

    # Applied without a token, then removed on the server: it must leave the device.
    ghost = server.add("Ghost")
    await kobo.sync(lose_token=True)
    assert server.book_id(ghost) in kobo.books
    await server.api("DELETE", f"/library/{ghost}", expect=204)
    await kobo.settle()
    assert server.book_id(ghost) not in kobo.books


async def test_02_unsure_books_survive_a_full_page(server: Server) -> None:
    """More uncertain books than fit on one page: the rest must stay on the list."""
    sync = server.app.state.kobo.sync
    kobo = server.kobo()
    await kobo.sync()
    items = [server.add(f"Ghost {n}") for n in range(4)]
    await kobo.sync(lose_token=True)
    assert len(kobo.books) == 4
    for item in items:
        await server.api("DELETE", f"/library/{item}", expect=204)
    sync.page_size = 2
    assert [len(await kobo.sync()) for _ in range(3)] == [2, 2, 0]
    assert kobo.books == {}


async def test_02_same_request_gives_same_bytes(server: Server) -> None:
    for n in range(4):
        server.add(f"Book {n}")
    kobo = server.kobo()
    url = f"{kobo.endpoint}/v1/library/sync"
    first = await kobo.call("GET", url)
    await asyncio.sleep(1.1)  # a clock value in the payload would show up now
    second = await kobo.call("GET", url)
    assert first.body == second.body


async def test_03_resume_download(server: Server) -> None:
    item = server.add("Long Book")
    server.add_job(item)
    kobo = server.kobo()
    await kobo.sync()
    book_id = server.book_id(item)
    size = kobo.books[book_id]["DownloadUrls"][0]["Size"]
    expected = server.samples[0].kobo.sha256

    head = await kobo.call("HEAD", kobo.url(book_id))
    assert (head.status, head.body) == (200, b"")
    assert head.headers["content-length"] == str(size)
    assert head.headers["accept-ranges"] == "bytes"
    assert server.job_state() == "READY_TO_SYNC"

    part = await kobo.call("GET", kobo.url(book_id), cut_after=size * 4 // 10)
    assert len(part.body) == size * 4 // 10
    assert server.job_state() == "READY_TO_SYNC"

    middle = size * 7 // 10
    headers = {"range": f"bytes={len(part.body)}-{middle - 1}", "if-range": head.headers["etag"]}
    second = await kobo.call("GET", kobo.url(book_id), headers=headers)
    assert second.status == 206
    assert second.headers["content-range"] == f"bytes {len(part.body)}-{middle - 1}/{size}"
    assert server.job_state() == "READY_TO_SYNC"

    third = await kobo.call("GET", kobo.url(book_id), headers={"range": f"bytes={middle}-"})
    assert third.status == 206
    whole = part.body + second.body + third.body
    assert hashlib.sha256(whole).hexdigest() == expected
    assert server.job_state() == "SYNCED_TO_KOBO"

    changed = {"range": "bytes=10-", "if-range": '"other"'}
    assert (await kobo.call("GET", kobo.url(book_id), headers=changed)).status == 200
    beyond = await kobo.call("GET", kobo.url(book_id), headers={"range": f"bytes={size}-"})
    assert beyond.status == 416
    assert beyond.headers["content-range"] == f"bytes */{size}"
    several = await kobo.call("GET", kobo.url(book_id), headers={"range": "bytes=0-1,4-5"})
    assert (several.status, len(several.body)) == (200, size)


async def test_03_end_of_file_alone_is_not_proof(server: Server) -> None:
    item = server.add("Long Book")
    server.add_job(item)
    kobo = server.kobo()
    await kobo.sync()
    url = kobo.url(server.book_id(item))
    assert (await kobo.call("GET", url, headers={"range": "bytes=500-"})).status == 206
    assert (await kobo.call("GET", url, headers={"range": "bytes=-100"})).status == 206
    assert server.job_state() == "READY_TO_SYNC"


async def test_03_real_server_and_socket(server: Server, tmp_path: Path) -> None:
    """The same rules with uvicorn and a real connection that closes early."""
    path = tmp_path / "big.epub"
    path.write_bytes(make_epub("Big Book", filler=40_000_000))
    server.samples.append(await server.store.import_book_async(path))
    item = server.add("Big Book", sample=2)
    server.add_job(item)
    kobo = server.kobo()
    await kobo.sync()

    # Without `log_config=None`, uvicorn changes its global loggers for every later test.
    config = uvicorn.Config(server.app, port=0, lifespan="off", log_config=None)
    real = uvicorn.Server(config)
    task = asyncio.create_task(real.serve())
    try:
        while not real.started:
            await asyncio.sleep(0.01)
        port = real.servers[0].sockets[0].getsockname()[1]
        url = kobo.url(server.book_id(item)).replace(BASE, f"http://127.0.0.1:{port}")
        size = server.samples[2].kobo.size_bytes
        async with httpx.AsyncClient(headers=kobo.headers) as client:
            got = bytearray()
            async with client.stream("GET", url) as answer:
                async for chunk in answer.aiter_raw():
                    got += chunk
                    if len(got) > size * 4 // 10:
                        break
            await asyncio.sleep(0.3)
            assert server.job_state() == "READY_TO_SYNC"
            rest = await client.get(url, headers={"range": f"bytes={len(got)}-"})
            assert rest.status_code == 206
            await asyncio.sleep(0.1)
        assert hashlib.sha256(bytes(got) + rest.content).hexdigest() == server.samples[2].kobo.sha256
        assert server.job_state() == "SYNCED_TO_KOBO"
    finally:
        real.should_exit = True
        await task


async def test_04_no_echo(server: Server) -> None:
    book_id = server.book_id(server.add("Reading Now"))
    kobo = server.kobo()
    await kobo.sync()
    await kobo.download_all()
    await kobo.put_state(book_id, 43, "2026-12-25T18:30:00.123Z")
    for _ in range(5):
        assert await kobo.sync() == []


async def test_05_factory_reset(server: Server) -> None:
    server.app.state.kobo.sync.page_size = 3
    items = [server.add(f"Book {n}") for n in range(8)]
    kobo = server.kobo()
    await kobo.settle()
    await kobo.download_all()
    # Positions on the first and on the last page.
    for item in (items[0], items[7]):
        await kobo.put_state(server.book_id(item), 43, "2026-12-25T18:30:00Z")
    done = server.book_id(items[1])
    await kobo.put_state(done, 100, "2026-12-25T18:31:00Z", "Finished", "kobo.1.1")
    await kobo.settle()

    kobo.factory_reset()
    await kobo.settle()
    assert kobo.books.keys() == {server.book_id(item) for item in items}
    for item in (items[0], items[7]):
        position = kobo.positions[server.book_id(item)]
        assert position["progress"] == 43
        assert position["location"]["Value"] == "kobo.12.3"
    assert kobo.positions[done] == {"status": "Finished", "progress": None, "location": None}
    assert len(kobo.positions) == 3
    await kobo.download_all()


async def test_06_older_state_changes_nothing(server: Server) -> None:
    item = server.add("Reading Now")
    book_id = server.book_id(item)
    kobo = server.kobo()
    await kobo.sync()
    await kobo.put_state(book_id, 43, "2026-12-25T18:30:00.1234567Z")
    await kobo.put_state(book_id, 5, "2026-12-25T18:30:00.100Z")
    await kobo.put_state(book_id, 3, "2026-12-24T10:00:00Z")
    url = f"{kobo.endpoint}/v1/library/{book_id}/state"
    (state,) = (await kobo.call("GET", url)).json()
    assert state["CurrentBookmark"]["ProgressPercent"] == 43
    assert state["LastModified"] == "2026-12-25T18:30:00.1234567Z"
    history = server.rows("SELECT applied FROM reading_history ORDER BY id")
    assert [row["applied"] for row in history] == [1, 0, 0]

    # A bookmark without a location keeps the old location.
    await kobo.put_state(book_id, 44, "2026-12-25T19:00:00Z", location=None)
    (state,) = (await kobo.call("GET", url)).json()
    assert state["CurrentBookmark"]["Location"]["Value"] == "kobo.12.3"
    assert (await kobo.call("PUT", url, data={"Other": 1})).status == 400


async def test_06_reset_can_be_restored(server: Server) -> None:
    item = server.add("Reading Now")
    book_id = server.book_id(item)
    kobo = server.kobo()
    await kobo.sync()
    await kobo.download_all()
    await kobo.put_state(book_id, 43, "2026-12-25T18:30:00Z")
    await kobo.put_state(book_id, 0, "2026-12-25T18:40:00Z", location="kobo.1.1")
    view = await server.api("GET", f"/library/{item}")
    assert view["reading"]["restore_to"] == 43
    assert await kobo.sync() == []  # never without being asked

    view = await server.api("POST", f"/library/{item}/restore-progress")
    assert (view["reading"]["progress"], view["reading"]["restore_to"]) == (43, None)
    await kobo.sync(lose_answer=True)
    objects = await kobo.sync()
    assert [list(o) for o in objects] == [["ChangedReadingState"]]
    assert kobo.positions[book_id]["location"]["Value"] == "kobo.12.3"
    for _ in range(3):
        assert await kobo.sync() == []
    await server.api("POST", f"/library/{item}/restore-progress", expect=409)


async def test_07_remove_add_replace(server: Server) -> None:
    item = server.add("Changing")
    book_id = server.book_id(item)
    kobo = server.kobo()
    await kobo.sync()
    await kobo.download_all()
    await kobo.put_state(book_id, 43, "2026-12-25T18:30:00Z")

    # Off and on again between two syncs: the device must not notice.
    for value in (False, True):
        await server.api("PUT", f"/library/{item}/kobo", {"on_kobo": value})
    assert await kobo.sync() == []

    view = await server.api("PUT", f"/library/{item}/kobo", {"on_kobo": False})
    assert view["kobo_status"] == "removing"
    (removal,) = await kobo.sync()
    assert removal["ChangedEntitlement"]["BookEntitlement"]["IsRemoved"] is True
    assert removal["ChangedEntitlement"]["BookEntitlement"]["IsHiddenFromArchive"] is False
    assert book_id not in kobo.books
    assert (await server.api("GET", f"/library/{item}"))["kobo_status"] == "off"

    view = await server.api("PUT", f"/library/{item}/kobo", {"on_kobo": True})
    assert view["kobo_status"] == "waiting"
    await kobo.sync()
    assert kobo.positions[book_id]["progress"] == 43  # her place in the book comes back
    await kobo.download_all()

    server.add("ignored", sample=1, replaces=item)
    new_id = server.book_id(item)
    assert new_id != book_id
    objects = await kobo.sync()
    assert [next(iter(o)) for o in objects] == ["ChangedEntitlement", "NewEntitlement"]
    old = objects[0]["ChangedEntitlement"]
    assert old["BookEntitlement"]["IsHiddenFromArchive"] is True
    assert old["BookMetadata"]["DownloadUrls"] == []
    assert kobo.books.keys() == {new_id}
    assert await kobo.download(new_id) != b""
    # A late position for the old file must not make the device retry forever.
    kobo.positions.clear()
    assert (await kobo.put_state(book_id, 50, "2026-12-25T20:00:00Z")).status == 200


async def test_07_removed_on_the_device(server: Server) -> None:
    item = server.add("Unwanted")
    book_id = server.book_id(item)
    kobo = server.kobo()
    await kobo.sync()
    await kobo.download_all()
    answer = await kobo.call("DELETE", f"{kobo.endpoint}/v1/library/{book_id}")
    assert answer.status == 204
    for part in (kobo.books, kobo.files):
        part.pop(book_id)
    assert (await server.api("GET", f"/library/{item}"))["on_kobo"] is False
    # Selected again before the next sync: the device must get it, although its token has it.
    await server.api("PUT", f"/library/{item}/kobo", {"on_kobo": True})
    await kobo.settle()
    assert book_id in kobo.books


async def test_08_many_books(server: Server) -> None:
    for n in range(250):
        server.add(f"Book {n}")
    kobo = server.kobo()
    sizes = [len(await kobo.sync()) for _ in range(4)]
    assert sizes == [100, 100, 50, 0]
    assert len(kobo.books) == 250
    assert set(kobo.seen.values()) == {1}


async def test_09_collections(server: Server) -> None:
    first, second = server.add("First"), server.add("Second")
    collection = await server.api("POST", "/collections", {"name": "Romantasy"}, expect=201)
    path = f"/collections/{collection['id']}"
    await server.api("PUT", f"{path}/items/{first}", expect=204)
    kobo = server.kobo()
    await kobo.sync()
    assert kobo.tags == {
        collection["id"]: {"name": "Romantasy", "items": [server.book_id(first)]}
    }
    assert await kobo.sync() == []

    # Rename and change it on the device.
    tag_url = f"{kobo.endpoint}/v1/library/tags/{collection['id']}"
    assert (await kobo.call("PUT", tag_url, data={"Name": "Dragons"})).status == 200
    items = {"Items": [{"RevisionId": server.book_id(second)}, {"RevisionId": "a-store-book"}]}
    assert (await kobo.call("POST", f"{tag_url}/items", data=items)).status == 201
    (view,) = (await server.api("GET", "/collections"))["items"]
    assert view == {"id": collection["id"], "name": "Dragons", "item_ids": [first, second]}
    assert (await kobo.call("POST", f"{tag_url}/items/delete", data=items)).status == 200
    await kobo.settle()
    assert kobo.tags[collection["id"]]["name"] == "Dragons"
    assert kobo.tags[collection["id"]]["items"] == [server.book_id(first)]

    # Delete on the server.
    await server.api("DELETE", path, expect=204)
    assert [list(o) for o in await kobo.sync()] == [["DeletedTag"]]
    assert kobo.tags == {}

    # Create and delete on the device.
    data = {"Name": "Mine", "Items": [{"RevisionId": server.book_id(second)}]}
    made = await kobo.call("POST", f"{kobo.endpoint}/v1/library/tags", data=data)
    assert made.status == 201
    tag_id = made.json()
    await kobo.settle()
    assert kobo.tags == {tag_id: {"name": "Mine", "items": [server.book_id(second)]}}
    assert (await kobo.call("DELETE", f"{kobo.endpoint}/v1/library/tags/{tag_id}")).status == 200
    await kobo.settle()
    assert kobo.tags == {}
    assert (await server.api("GET", "/collections"))["items"] == []
    for method, tail, body in (("PUT", "", {"Name": "x"}), ("DELETE", "", None), ("POST", "/items", {})):
        url = f"{kobo.endpoint}/v1/library/tags/unknown{tail}"
        assert (await kobo.call(method, url, data=body)).status == 200


@pytest.mark.parametrize("fault", ["timeout", "500", "expired"])
async def test_10_store_faults(proxied: Server, fault: str) -> None:
    server = proxied
    kobo = server.kobo()
    await kobo.boot()
    assert kobo.resources["live_only"]
    server.add("Ours")
    server.fake_store.mode = fault

    answer = await kobo.call("GET", f"{kobo.endpoint}/v1/initialization")
    if fault == "expired":
        assert answer.status == 401
        assert answer.json()["ResponseStatus"]["ErrorCode"] == "ExpiredToken"
    else:  # the last good answer
        assert answer.json()["Resources"]["live_only"]

    assert len(await kobo.sync()) == 1
    assert await kobo.sync() == []

    url = f"{kobo.endpoint}/v1/auth/refresh"
    answer = await kobo.call("POST", url, data={"UserKey": "k"})
    if fault == "expired":
        assert answer.status == 401
    else:
        assert answer.json()["UserKey"] == "k"
    answer = await kobo.call("POST", f"{kobo.endpoint}/v1/analytics/event", data={})
    expected = {"timeout": (200, b"{}"), "500": (500, b"oops")}
    if fault in expected:
        assert (answer.status, answer.body) == expected[fault]
    else:
        assert answer.status == 401


async def test_10_store_merge(proxied: Server) -> None:
    server = proxied
    server.add("Ours")
    theirs = {
        "BookEntitlement": {"Id": "store-1", "IsRemoved": False},
        "BookMetadata": {"Title": "Bought", "DownloadUrls": [{"Size": 5, "Url": "x"}]},
    }
    server.fake_store.objects = [{"NewEntitlement": theirs}]
    kobo = server.kobo()
    objects = await kobo.sync()
    assert len(objects) == 2
    assert "store-1" in kobo.books
    call = server.fake_store.calls[-1]
    assert call.url.query == b"Filter=ALL"
    assert "x-kobo-synctoken" not in call.headers
    assert "store" not in base64.b64decode(kobo.token or "").decode()

    assert await kobo.sync() == []
    assert server.fake_store.calls[-1].headers["x-kobo-synctoken"] == "store.token.2"

    # A full page has no room for store results. They wait, and are not lost.
    server.app.state.kobo.sync.page_size = 3
    for n in range(3):
        server.add(f"More {n}")
    count = len(server.fake_store.calls)
    assert len(await kobo.sync()) == 3
    assert len(server.fake_store.calls) == count
    assert await kobo.sync() == []
    assert len(server.fake_store.calls) == count + 1


def nextgen_token(prefix: bool) -> str:
    data = json.dumps({"version": "1", "data": {"raw_kobo_store_token": "abc.def"}}).encode()
    if prefix:
        return "z1:" + base64.urlsafe_b64encode(zlib.compress(data)).decode().rstrip("=")
    return base64.b64encode(data).decode()


@pytest.mark.parametrize(
    ("token", "store_token"),
    [
        ("abc.def", "abc.def"),
        (nextgen_token(prefix=True), "abc.def"),
        (nextgen_token(prefix=False), "abc.def"),
        ("z1:not-a-token", None),
    ],
)
async def test_11_foreign_tokens(proxied: Server, token: str, store_token: str | None) -> None:
    server = proxied
    server.add("Ours")
    kobo = server.kobo()
    kobo.token = token
    assert len(await kobo.sync()) == 1
    assert server.fake_store.calls[-1].headers.get("x-kobo-synctoken") == store_token
    assert await kobo.sync() == []


async def test_11_damaged_token_uses_last_acknowledged(server: Server) -> None:
    server.add("Known")
    kobo = server.kobo()
    await kobo.sync()
    assert await kobo.sync() == []  # acknowledges the first snapshot
    good = kobo.token
    for damaged in ("garbage", base64.b64encode(b'{"v":1,"app":"kobo","s":"gone"}').decode()):
        kobo.token = damaged
        assert await kobo.sync() == []
        assert kobo.token == good


async def test_12_database_error(server: Server, monkeypatch: pytest.MonkeyPatch) -> None:
    server.add("Safe")
    kobo = server.kobo()
    await kobo.sync()
    await kobo.download_all()

    def broken(*_: Any) -> None:
        raise sqlite3.OperationalError("disk I/O error")

    with monkeypatch.context() as patch:
        patch.setattr("app.kobo.sync._Planner._wanted", broken)
        answer = await kobo.call(
            "GET", f"{kobo.endpoint}/v1/library/sync", headers={"x-kobo-synctoken": kobo.token}
        )
        assert answer.status == 503
        assert "x-kobo-synctoken" not in answer.headers
        assert (await server.api("GET", "/kobo"))["devices"][0]["last_sync_ok"] is False
        patch.setattr("app.kobo.state.put_state", broken)
        book_id = next(iter(kobo.books))
        assert (await kobo.put_state(book_id, 9, "2026-12-25T18:30:00Z")).status == 500
    assert await kobo.sync() == []


async def test_12_damaged_file(server: Server) -> None:
    item = server.add("Broken")
    kobo = server.kobo()
    await kobo.sync()
    book_id = server.book_id(item)
    path = server.store.path(server.samples[0].kobo.path)
    good = path.read_bytes()
    path.chmod(0o644)
    path.write_bytes(good[:-10])

    assert (await kobo.call("GET", kobo.url(book_id))).status == 503
    assert "damaged" in (await server.api("GET", f"/library/{item}"))["warning"]
    assert await kobo.sync() == []  # not removed
    kobo.factory_reset()
    assert await kobo.sync() == []  # and not offered as new
    path.write_bytes(good)
    await kobo.settle()
    assert book_id in kobo.books
    assert (await server.api("GET", f"/library/{item}"))["warning"] is None


async def test_13_two_syncs_at_once(server: Server) -> None:
    for n in range(30):
        server.add(f"Book {n}")
    server.app.state.kobo.sync.page_size = 20
    kobo = server.kobo()
    first, second = await asyncio.gather(kobo.sync(), kobo.sync())
    assert first == second
    await kobo.settle()
    assert len(kobo.books) == 30
    chain = server.rows("SELECT created_at FROM sync_snapshots ORDER BY created_at")
    assert len({row["created_at"] for row in chain}) == len(chain)


async def test_two_devices_share_positions(server: Server) -> None:
    book_id = server.book_id(server.add("Shared"))
    one, two = server.kobo("A"), server.kobo("B")
    await one.sync()
    await two.sync()
    await one.put_state(book_id, 43, "2026-12-25T18:30:00Z")
    assert await one.sync() == []
    assert [list(o) for o in await two.sync()] == [["ChangedReadingState"]]
    assert two.positions[book_id]["progress"] == 43
    assert await two.sync() == []


# -- Random histories --------------------------------------------------------------------------


class Simulation:
    """Random edits and random faults. After the faults stop, device and server must agree."""

    def __init__(self, server: Server, seed: int, page_size: int) -> None:
        self.server, self.random = server, random.Random(seed)
        server.app.state.kobo.sync.page_size = page_size
        self.kobo = server.kobo(f"device-{page_size}-{seed}")
        self.page_size, self.count, self.clock = page_size, 0, 0

    def items(self, where: str = "deleted_at IS NULL") -> list[sqlite3.Row]:
        return self.server.rows(f"SELECT * FROM library_items WHERE {where} ORDER BY id")

    async def step(self) -> None:
        actions = {
            self.add: 5, self.toggle: 5, self.delete: 2, self.undelete: 1, self.retitle: 4,
            self.replace: 2, self.resend: 1, self.tag: 4, self.sync: 14, self.download: 6,
            self.read: 3, self.remove_on_device: 1, self.reset: 1,
        }  # fmt: skip
        await self.random.choices(list(actions), list(actions.values()))[0]()

    async def add(self) -> None:
        for _ in range(self.random.randint(1, max(2, self.page_size // 4))):
            self.count += 1
            self.server.add(f"Book {self.count}", sample=self.random.randint(0, 1))

    def pick(self, where: str = "deleted_at IS NULL") -> sqlite3.Row | None:
        rows = self.items(where)
        return self.random.choice(rows) if rows else None

    async def toggle(self) -> None:
        if item := self.pick():
            await self.server.api(
                "PUT", f"/library/{item['id']}/kobo", {"on_kobo": not item["on_kobo"]}
            )

    async def delete(self) -> None:
        if item := self.pick():
            await self.server.api("DELETE", f"/library/{item['id']}", expect=204)

    async def undelete(self) -> None:
        if item := self.pick("deleted_at IS NOT NULL"):
            await self.server.api("POST", f"/library/{item['id']}/undelete")

    async def retitle(self) -> None:
        if item := self.pick():
            title = f"{item['title'].split(' /')[0]} /{self.random.randint(0, 1)}"
            await self.server.api("PATCH", f"/library/{item['id']}", {"title": title})

    async def replace(self) -> None:
        if item := self.pick():
            self.server.add("", sample=self.random.randint(0, 1), replaces=item["id"])

    async def resend(self) -> None:
        if item := self.pick("deleted_at IS NULL AND on_kobo = 1"):
            await self.server.api("POST", f"/library/{item['id']}/resend")

    async def tag(self) -> None:
        tags = self.server.rows("SELECT * FROM collections ORDER BY created_at, id")
        item, choice = self.pick(), self.random.random()
        if not tags or choice < 0.2:
            self.count += 1
            await self.server.api("POST", "/collections", {"name": f"T{self.count}"}, expect=201)
            return
        tag = self.random.choice(tags)
        path = f"/collections/{tag['id']}"
        if choice < 0.3:
            await self.server.api("DELETE", path, expect=204)
        elif choice < 0.45:
            self.count += 1
            await self.server.api("PATCH", path, {"name": f"T{self.count}"})
        elif item:
            method = "PUT" if choice < 0.85 else "DELETE"
            await self.server.api(method, f"{path}/items/{item['id']}", expect=204)

    async def sync(self) -> None:
        chance = self.random.random()
        objects = await self.kobo.sync(lose_answer=chance < 0.25, lose_token=0.25 <= chance < 0.5)
        assert len(objects) <= self.page_size

    async def download(self) -> None:
        todo = [book_id for book_id in self.kobo.books if book_id not in self.kobo.files]
        for book_id in self.random.sample(todo, min(len(todo), self.random.randint(1, 4))):
            answer = await self.kobo.call("GET", self.kobo.url(book_id))
            assert answer.status in (200, 404)  # 404: replaced or deleted on the server
            if answer.status == 200:
                self.kobo.files[book_id] = answer.body

    async def read(self) -> None:
        if self.kobo.files:
            book_id = self.random.choice(sorted(self.kobo.files))
            self.clock += 1
            when = f"2026-12-01T{self.clock // 60:02}:{self.clock % 60:02}:00Z"
            progress = self.random.randint(0, 99)
            answer = await self.kobo.put_state(book_id, progress, when)
            assert answer.status == 200

    async def remove_on_device(self) -> None:
        if self.kobo.books:
            book_id = self.random.choice(sorted(self.kobo.books))
            answer = await self.kobo.call("DELETE", f"{self.kobo.endpoint}/v1/library/{book_id}")
            assert answer.status == 204
            for part in (self.kobo.books, self.kobo.files, self.kobo.positions):
                part.pop(book_id, None)

    async def reset(self) -> None:
        if self.random.random() < 0.5:
            self.kobo.factory_reset()
        else:
            self.kobo.token = None  # only the token is gone

    async def check(self) -> None:
        kobo = self.kobo
        await kobo.settle()
        wanted = {r["kobo_uuid"]: r for r in self.items("deleted_at IS NULL AND on_kobo = 1")}
        assert kobo.books.keys() == wanted.keys()
        for book_id, item in wanted.items():
            assert kobo.books[book_id]["Title"] == item["title"]
            assert kobo.books[book_id]["CoverImageId"] == f"{book_id}-{item['cover_rev']}"
        tags = {}
        for tag in self.server.rows("SELECT * FROM collections"):
            members = self.server.rows(
                "SELECT i.kobo_uuid FROM collection_items c JOIN library_items i"
                " ON i.id = c.item_id WHERE c.collection_id = ?",
                tag["id"],
            )
            names = sorted(m["kobo_uuid"] for m in members if m["kobo_uuid"] in wanted)
            tags[tag["id"]] = {"name": tag["name"], "items": names}
        assert kobo.tags == tags
        await kobo.download_all()
        for book_id, body in kobo.files.items():
            assert hashlib.sha256(body).hexdigest() == wanted[book_id]["kobo_sha"]
        # The device's own positions never come back changed.
        states = {
            row["kobo_uuid"]: row for row in self.server.rows("SELECT * FROM reading_states")
        }
        for book_id, position in kobo.positions.items():
            if book_id in states:
                assert position["progress"] == states[book_id]["progress"]
        assert await kobo.sync() == []

    def clean(self) -> None:
        with self.server.db.write() as conn:
            for table in (
                "sync_snapshots", "deliveries", "reading_history", "reading_states",
                "collection_items", "collections", "library_items", "kobo_tombstones", "devices",
            ):  # fmt: skip
                conn.execute(f"DELETE FROM {table}")


@pytest.mark.parametrize("page_size", [5, 20, 100])
async def test_02_random_histories(server: Server, page_size: int) -> None:
    for seed in range(SIM_RUNS):
        simulation = Simulation(server, seed, page_size)
        try:
            for _ in range(40):
                await simulation.step()
            await simulation.check()
        except AssertionError as error:
            raise AssertionError(f"seed {seed}, page size {page_size}") from error
        simulation.clean()


