"""The whole server from `create_app()`: the way uvicorn runs it, with nothing left out.

Only the internet is fake. `Internet` answers for Apple Books, Open Library, and Project
Gutenberg, so a test never leaves this computer. Files, SQLite, `kepubify`, the job runner, and
the web app folder are real.

Set `NIGHTSTAND_CAPTURE` to a file name to save the real answers of the API. The web app checks
its schemas against that file (`frontend/src/api/backend.contract.test.ts`).
"""

from __future__ import annotations

import asyncio
import csv
import gzip
import hashlib
import io
import json
import os
import zipfile
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from PIL import Image
from test_fake_nickel import BASE, KEPUBIFY, FakeNickel, Wire, make_epub

from app.config import Settings
from app.main import create_app

PIN = "246810"
INDEX = '<!doctype html><title>Nightstand</title><div id="root"></div>'
BLURB = (
    "It is a truth universally acknowledged that a single man in possession of a good fortune "
    "must be in want of a wife. The Bennet family has five daughters and a small income."
)

pytestmark = pytest.mark.skipif(KEPUBIFY is None, reason="set KEPUBIFY_PATH to a kepubify binary")


# -- The internet ------------------------------------------------------------------------------


def gutenberg_catalog() -> bytes:
    """The provider refuses a catalog with fewer than 10,000 books."""
    out = io.StringIO()
    rows = csv.writer(out)
    rows.writerow(["Text#", "Type", "Issued", "Title", "Language", "Authors"])
    rows.writerow([1342, "Text", "1998-06-01", "Pride and Prejudice", "en", "Austen, Jane, 1775-1817"])
    for n in range(10_001):
        rows.writerow([100_000 + n, "Text", "2001-01-01", f"Filler Volume {n}", "en", "Nobody, A."])
    return gzip.compress(out.getvalue().encode())


CATALOG = gutenberg_catalog()


def ol_doc(key: str, title: str, author: str, year: int, **extra: Any) -> dict[str, Any]:
    return {
        "key": f"/works/{key}", "title": title, "author_name": [author],
        "author_key": [f"OL{sum(author.encode())}A"], "first_publish_year": year,
        "language": ["eng"], "readinglog_count": 900, "ratings_average": 4.2,
        "ratings_count": 300, "cover_i": 1, **extra,
    }  # fmt: skip


def in_series(position: str) -> dict[str, Any]:
    return {
        "series_key": ["OL1L"], "series_name": ["Anne of Green Gables"],
        "series_position": [position],
    }  # fmt: skip


BOOKS = [
    ol_doc("OL1W", "Pride and Prejudice", "Jane Austen", 1813, isbn=["9780141439518"]),
    ol_doc("OL2W", "Emma", "Jane Austen", 1815),
    ol_doc("OL3W", "Anne of Green Gables", "L. M. Montgomery", 1908, **in_series("1")),
    ol_doc("OL4W", "Anne of Avonlea", "L. M. Montgomery", 1909, **in_series("2")),
]
APPLE = {
    "kind": "ebook", "trackId": 498, "trackName": "Pride and Prejudice",
    "artistName": "Jane Austen", "artistId": 77, "genres": ["Classics", "Books"],
    "description": BLURB, "releaseDate": "1998-06-01T07:00:00Z", "averageUserRating": 4.5,
    "userRatingCount": 1200,
    "artworkUrl100": "https://is1-ssl.mzstatic.com/image/thumb/a/9780141439518.jpg/100x100bb.jpg",
}  # fmt: skip


class Internet(httpx.AsyncBaseTransport):
    def __init__(self) -> None:
        self.hosts: list[str] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.hosts.append(request.url.host)
        path, query = request.url.path, request.url.params.get("q", "").casefold()
        match request.url.host:
            case "itunes.apple.com" if path in ("/search", "/lookup"):
                term = request.url.params.get("term", "").casefold()
                wanted = path == "/lookup" or "pride" in term
                return httpx.Response(200, json={"results": [APPLE] if wanted else []})
            case "openlibrary.org" if path == "/trending/weekly.json":
                return httpx.Response(200, json={"works": BOOKS})
            case "openlibrary.org" if path == "/search.json":
                word = next((w for w in ("pride", "anne", "emma") if w in query), None)
                docs = [b for b in BOOKS if word is None or word in b["title"].casefold()]
                if "series_key" in query:
                    docs = BOOKS[2:]
                return httpx.Response(200, json={"docs": docs})
            case "www.gutenberg.org" if path.endswith("pg_catalog.csv.gz"):
                return httpx.Response(200, content=CATALOG)
            case "www.gutenberg.org" if path == "/ebooks/1342.epub3.images":
                cached = "https://www.gutenberg.org/cache/epub/1342/pg1342-images-3.epub"
                return httpx.Response(302, headers={"location": cached})
            case "www.gutenberg.org" if path.startswith("/cache/epub/1342/"):
                return httpx.Response(200, content=make_epub("Pride and Prejudice", "Jane Austen"))
            case "is1-ssl.mzstatic.com":
                picture = io.BytesIO()
                Image.new("RGB", (800, 1200), "#884422").save(picture, "JPEG")
                return httpx.Response(
                    200, content=picture.getvalue(), headers={"content-type": "image/jpeg"}
                )
        return httpx.Response(503)


# -- The server --------------------------------------------------------------------------------


def make_settings(tmp_path: Path) -> Settings:
    static = tmp_path / "static"
    (static / "assets").mkdir(parents=True, exist_ok=True)
    for name, text in {
        "index.html": INDEX,
        "manifest.webmanifest": '{"name": "Nightstand"}',
        "sw.js": "// worker",
        "workbox-1a2b.js": "// workbox",
        "assets/index-Ab12.js": "console.log(1)",
        "assets/face-Ab12.woff2": "wOF2",
    }.items():
        (static / name).write_text(text)
    return Settings(
        _env_file=None,
        public_base_url=BASE,
        auth_mode="pin",
        data_dir=tmp_path / "data",
        drop_dir=tmp_path / "drop",
        static_dir=static,
        kobo_store_proxy=False,
        kepubify_path=KEPUBIFY or "",
    )


class Home:
    """A browser and a Kobo in the same house."""

    def __init__(self, app: FastAPI, browser: httpx.AsyncClient, internet: Internet) -> None:
        self.app, self.browser, self.internet = app, browser, internet
        self.answers: dict[str, Any] = {}

    async def ask(
        self, method: str, path: str, expect: int = 200, *, keep: str | None = None, **request: Any
    ) -> Any:
        answer = await self.browser.request(method, path, **request)
        assert answer.status_code == expect, (method, path, answer.status_code, answer.text)
        body = answer.json() if answer.content else None
        if keep:
            self.answers[keep] = body
        return body

    async def set_up(self) -> dict[str, Any]:
        body = {"setup_code": self.app.state.auth.setup_code, "name": "Mia", "pin": PIN}
        return await self.ask("POST", "/api/setup", 201, json=body)

    async def upload(self, title: str, author: str = "Ada Writer") -> dict[str, Any]:
        file = {"file": (f"{title}.epub", make_epub(title, author), "application/epub+zip")}
        return await self.ask("POST", "/api/uploads", 202, files=file, keep="job_upload")

    async def job(self, job_id: str, state: str) -> dict[str, Any]:
        """Wait for the real job runner."""

        async def reached() -> dict[str, Any] | None:
            job = await self.ask("GET", f"/api/jobs/{job_id}")
            assert job["state"] == state or job["state"] not in ("FAILED", "NEEDS_PICK"), job
            return job if job["state"] == state else None

        return await until(reached)

    async def item(self, item_id: int) -> dict[str, Any]:
        """As the shelf page sees it: from the list, not from the page of one book."""
        page = await self.ask("GET", "/api/library")
        return next(item for item in page["items"] if item["id"] == item_id)

    async def kobo(self) -> FakeNickel:
        """The conf line is all that a real Kobo gets."""
        line = (await self.ask("GET", "/api/kobo"))["conf_line"]
        return FakeNickel(Wire(self.app), line.removeprefix("api_endpoint="))


async def until[T](check: Callable[[], Awaitable[T | None]], seconds: float = 30) -> T:
    async with asyncio.timeout(seconds):
        while (found := await check()) is None:
            await asyncio.sleep(0.05)
        return found


@asynccontextmanager
async def running(settings: Settings, address: str = "10.0.0.9") -> AsyncIterator[Home]:
    internet = Internet()
    app = create_app(settings, transport=internet)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app, client=(address, 1), raise_app_exceptions=False),
            base_url=BASE,
            headers={"origin": BASE},
        ) as browser,
    ):
        yield Home(app, browser, internet)


@pytest.fixture
async def home(tmp_path: Path) -> AsyncIterator[Home]:
    async with running(make_settings(tmp_path)) as home:
        yield home


# -- 1. First run and sign-in ------------------------------------------------------------------


async def test_first_run_and_sign_in(home: Home, caplog: pytest.LogCaptureFixture) -> None:
    first = await home.ask("GET", "/api/session")
    assert first["user"] is None
    assert first["needs_setup"] is True
    assert first["people"] == []
    error = await home.ask("GET", "/api/kobo", 401)
    assert error["error"].keys() == {"code", "message", "retryable", "details"}

    code = home.app.state.auth.setup_code
    wrong = {"setup_code": "nope", "name": "Mia", "pin": PIN}
    assert (await home.ask("POST", "/api/setup", 403, json=wrong))["error"]["code"] == "BAD_SETUP_CODE"
    session = await home.ask("POST", "/api/setup", 201, json={**wrong, "setup_code": code})
    assert session["user"] == {"id": 1, "name": "Mia", "is_admin": True}
    assert session["needs_setup"] is False

    await home.ask("DELETE", "/api/session", 204)
    await home.ask("GET", "/api/home", 401)
    person = (await home.ask("GET", "/api/session"))["people"][0]
    body = {"user_id": int(person["id"]), "pin": "000000"}
    await home.ask("POST", "/api/session", 401, json=body)
    session = await home.ask("POST", "/api/session", json={**body, "pin": PIN})
    assert session["user"]["name"] == "Mia"

    kobo = await home.ask("GET", "/api/kobo")
    assert kobo["conf_line"].startswith(f"api_endpoint={BASE}/kobo/")
    assert kobo["devices"] == []
    assert isinstance((await home.ask("GET", "/api/home"))["shelves"], list)
    system = await home.ask("GET", "/api/system")
    assert system["kepubify"] == "kepubify 5.1.0"
    assert {p["name"] for p in system["providers"]} == {
        "gutenberg", "standardebooks", "shelfmark", "prowlarr",
    }  # fmt: skip


async def test_setup_code_is_in_the_log(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    async with running(make_settings(tmp_path)) as home:
        code = home.app.state.auth.setup_code
        assert f"Setup code: {code}" in caplog.text
        await home.set_up()
        shown = json.dumps(await home.ask("GET", "/api/system"))
        assert code not in shown


async def test_changes_must_come_from_our_own_page(home: Home) -> None:
    body = {"setup_code": home.app.state.auth.setup_code, "name": "Mia", "pin": PIN}
    for origin in ("https://evil.example", "null", ""):
        answer = await home.ask("POST", "/api/setup", 403, json=body, headers={"origin": origin})
        assert answer["error"]["code"] == "BAD_ORIGIN"
    del home.browser.headers["origin"]
    await home.ask("POST", "/api/setup", 403, json=body)
    # The same computer under its other name.
    local = {"origin": BASE.replace("127.0.0.1", "localhost")}
    await home.ask("POST", "/api/setup", 201, json=body, headers=local)


# -- 2 to 5. One book, from the upload to the Kobo and back ------------------------------------


async def test_upload_to_kobo_and_back(home: Home) -> None:
    await home.set_up()

    # 2. Upload, check, convert.
    started = await home.upload("The Long Night")
    assert started["origin"] == "upload"
    assert started["state"] in ("CONVERTING", "READY_TO_SYNC")
    job = await home.job(started["id"], "READY_TO_SYNC")
    item = await home.item(job["library_item_id"])
    assert (item["title"], item["author"]) == ("The Long Night", "Ada Writer")
    assert (item["format"], item["kobo_status"], item["on_kobo"]) == ("kepub", "waiting", True)
    assert item["warning"] is None
    assert item["reading"] is None

    activity = await home.ask("GET", "/api/activity")
    assert activity["now"].endswith("Z")
    assert [j["id"] for j in activity["active"]] == [job["id"]]
    states = [e["state"] for e in activity["events"] if e["job_id"] == job["id"]]
    assert states == ["READY_TO_SYNC", "CONVERTING"]
    cover = await home.browser.get(item["cover_url"])
    assert cover.headers["content-type"] == "image/jpeg"

    # 3. The Kobo.
    kobo = await home.kobo()
    await kobo.boot()
    assert kobo.resources["reading_services_host"] == "https://readingservices.kobo.com"
    objects = await kobo.sync()
    assert [list(o) for o in objects] == [["NewEntitlement"]]
    ((book_id, metadata),) = kobo.books.items()
    assert metadata["Title"] == "The Long Night"
    assert metadata["DownloadUrls"][0]["Format"] == "KEPUB"
    assert metadata["DownloadUrls"][0]["Size"] == item["size_bytes"]

    data = await kobo.download(book_id)
    digest = hashlib.sha256(data).hexdigest()
    files = home.app.state.settings.data_dir / "files"
    assert data == (files / digest[:2] / f"{digest}.kepub.epub").read_bytes()
    with zipfile.ZipFile(io.BytesIO(data)) as book:
        assert b'class="koboSpan"' in book.read("OEBPS/c1.xhtml")

    assert (await home.ask("GET", f"/api/jobs/{job['id']}"))["state"] == "SYNCED_TO_KOBO"
    item = await home.item(item["id"])
    assert item["kobo_status"] == "sent"
    assert item["downloaded_by_kobo_at"] is not None
    assert item["confirmed_at"] is None
    assert (await home.ask("GET", "/api/activity"))["active"] == []

    # 4. Reading.
    assert (await kobo.put_state(book_id, 42, "2026-12-25T18:30:00Z")).status == 200
    item = await home.item(item["id"])
    assert item["reading"]["status"] == "Reading"
    assert item["reading"]["progress"] == 42
    assert item["reading"]["minutes_left"] == 180
    assert item["confirmed_at"] is not None
    assert item["kobo_status"] == "confirmed"
    assert await kobo.sync() == []

    # 5. Off the Kobo, but not out of the library.
    path = f"/api/library/{item['id']}/kobo"
    assert (await home.ask("PUT", path, json={"on_kobo": False}))["kobo_status"] == "removing"
    objects = await kobo.sync()
    assert [list(o) for o in objects] == [["ChangedEntitlement"]]
    entitlement = objects[0]["ChangedEntitlement"]["BookEntitlement"]
    assert (entitlement["Id"], entitlement["IsRemoved"]) == (book_id, True)
    assert kobo.books == {}
    await kobo.settle()
    item = await home.item(item["id"])
    assert (item["kobo_status"], item["on_kobo"]) == ("off", False)
    assert item["reading"]["progress"] == 42
    file = await home.browser.get(f"/api/library/{item['id']}/download?format=epub")
    assert file.content == make_epub("The Long Night")


# -- 6. The web app ----------------------------------------------------------------------------


async def test_web_app_addresses(home: Home) -> None:
    pages = (
        "/", "/search?q=x", "/shelf", "/shelf/", "/book/w_123", "/book/lib-7", "/series/s_1",
        "/author/a_1", "/activity", "/settings", "/settings/kobo", "/browse/sci-fi", "/login",
        "/setup", "/docs", "/index.html", "/apiary",
    )  # fmt: skip
    for path in pages:
        answer = await home.browser.get(path)
        assert (answer.status_code, answer.text) == (200, INDEX), path
        assert answer.headers["content-type"].startswith("text/html")
        assert answer.headers["cache-control"] == "no-cache"

    for path, kind, cache in (
        ("/manifest.webmanifest", "application/manifest+json", "no-cache"),
        ("/sw.js", "text/javascript", "no-cache"),
        ("/workbox-1a2b.js", "text/javascript", "public, max-age=86400"),
        ("/assets/index-Ab12.js", "text/javascript", "public, max-age=31536000, immutable"),
        ("/assets/face-Ab12.woff2", "font/woff2", "public, max-age=31536000, immutable"),
    ):
        answer = await home.browser.get(path)
        assert answer.status_code == 200, path
        assert answer.headers["content-type"].startswith(kind), path
        assert answer.headers["cache-control"] == cache
        again = await home.browser.get(path, headers={"if-none-match": answer.headers["etag"]})
        assert again.status_code == 304
        assert again.headers["cache-control"] == cache


async def test_unknown_addresses_are_real_404(home: Home) -> None:
    for path in (
        "/api", "/api/", "/api/does-not-exist", "/api/home/more", "/assets", "/assets/",
        "/assets/old-Zz99.js", "/assets/%2e%2e/index.html", "/kobo",
        "/kobo/badtoken/v1/initialization", f"/opds/{'ab' * 32}", "/workbox-old.js",
        "/icons/none.png", "/%2e%2e/data/app.db",
    ):  # fmt: skip
        answer = await home.browser.get(path, follow_redirects=True)
        assert answer.status_code == 404, path
        assert answer.json()["error"]["code"] == "NOT_FOUND", path
        assert "immutable" not in answer.headers.get("cache-control", "")
    assert (await home.browser.post("/api/does-not-exist")).status_code == 404
    assert (await home.browser.post("/kobo/badtoken/v1/library/tags")).status_code == 404
    assert (await home.browser.delete("/api/home")).status_code == 405
    assert (await home.browser.post("/shelf")).status_code == 405
    assert (await home.browser.head("/shelf")).status_code == 200


async def test_missing_web_app_is_a_clear_error(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    settings.static_dir = tmp_path / "not-built"
    async with running(settings) as home:
        assert (await home.ask("GET", "/shelf", 503))["error"]["code"] == "NO_WEB_APP"
        assert await home.ask("GET", "/api/health") == {"status": "ok"}


# -- Search, request, and the same book in every answer ----------------------------------------


async def test_search_request_and_contract(home: Home) -> None:
    """Every answer that the web app reads, with real content in it."""
    ask, answers = home.ask, home.answers
    await ask("GET", "/api/session", keep="session_first_run")
    await home.set_up()
    await ask("GET", "/api/session", keep="session")
    await ask("GET", "/api/home", 200, keep="home_empty")

    found = await ask("GET", "/api/search?q=pride+and+prejudice", keep="search")
    card = found["items"][0]
    assert (card["title"], card["library"], card["job"]) == ("Pride and Prejudice", None, None)
    assert found["authors"] == [] or found["authors"][0]["name"] == "Jane Austen"
    work = f"/api/works/{card['id']}"
    detail = await ask("GET", work)
    assert "truth universally acknowledged" in detail["description_html"]
    cover = await home.browser.get(f"{card['cover_url']}&w=320")
    assert cover.headers["content-type"] == "image/jpeg"
    assert cover.headers["x-cover-source"] == "upstream"

    # One tap. The job runner finds it at Gutenberg, downloads it, and converts it.
    job = await ask("POST", "/api/jobs", 201, json={"work_id": card["id"]}, keep="job_new")
    again = await ask("POST", "/api/jobs", 200, json={"work_id": card["id"]})
    assert again["id"] == job["id"]
    job = await home.job(job["id"], "READY_TO_SYNC")
    assert [p["name"] for p in job["providers"]] == ["gutenberg"]
    candidates = await ask("GET", f"/api/jobs/{job['id']}/candidates", keep="candidates")
    assert candidates["items"][0]["source_label"] == "Project Gutenberg"

    # The job, the card, and the library show the same facts.
    item = await home.item(job["library_item_id"])
    assert (item["work_id"], item["format"]) == (card["id"], "kepub")
    detail = await ask("GET", work, keep="work")
    assert detail["library"] == item
    assert detail["job"].items() >= {"id": job["id"], "state": "READY_TO_SYNC", "work": None}.items()
    assert job["work"]["library"] == item
    assert job["work"]["job"]["id"] == job["id"]
    assert job["work"]["release_date"] == detail["release_date"]

    kobo = await home.kobo()
    await kobo.boot()
    await kobo.sync()
    ((book_id, _),) = kobo.books.items()
    await kobo.download(book_id)
    await kobo.put_state(book_id, 42, "2026-12-25T18:30:00Z")
    detail = await ask("GET", work)
    assert (detail["job"]["state"], detail["job"]["status_text"]) == ("SYNCED_TO_KOBO", "On your Kobo")
    assert detail["library"]["reading"]["progress"] == 42

    # Another copy: the old file stays until the new one is ready.
    replace = f"/api/library/{item['id']}/replace"
    other = await ask("POST", replace, 202, json={"mode": "pick"}, keep="job_pick")
    assert other["replaces_item_id"] == item["id"]
    waiting = await home_job_needs_pick(home, other["id"])
    assert waiting["actions"] == ["pick", "cancel"]
    await ask("GET", "/api/activity", keep="activity")
    await ask("POST", f"/api/jobs/{other['id']}/cancel")
    file = {"file": ("new.epub", make_epub("Pride and Prejudice", "Jane Austen", filler=999))}
    other = await ask("POST", replace, 202, files=file)
    await home.job(other["id"], "READY_TO_SYNC")

    # A series, an author, and the shelves that the scheduler filled in the background.
    anne = (await ask("GET", "/api/search?q=anne+of+green+gables"))["items"][0]
    series = await ask("GET", f"/api/series/{anne['series']['id']}", keep="series")
    assert [i["series"]["position"] for i in series["items"]] == ["1", "2"]
    author = await ask("GET", f"/api/authors/{anne['authors'][0]['id']}", keep="author")
    assert author["name"] == "L. M. Montgomery"

    async def shelves() -> list[Any] | None:
        return (await ask("GET", "/api/home", keep="home"))["shelves"] or None

    shelf = (await until(shelves))[0]
    assert shelf["key"] == "trending"
    await ask("GET", "/api/shelves/trending", keep="shelf")

    await ask("PUT", f"{work}/feedback", 204, json={"value": "like"})
    assert (await ask("GET", work))["feedback"] == "like"

    await ask("GET", "/api/library", keep="library")
    await ask("GET", "/api/kobo", keep="kobo")
    checked = await ask("POST", "/api/system/check")
    system = await ask("GET", "/api/system", keep="system")
    assert system["providers"] == checked["providers"], "a page view does not check again"
    health = {p["name"]: p for p in system["providers"]}
    assert health["gutenberg"]["ok"] is True
    assert health["gutenberg"]["checked_at"] is not None
    assert health["shelfmark"]["enabled"] is False

    allowed = {"itunes.apple.com", "openlibrary.org", "www.gutenberg.org", "is1-ssl.mzstatic.com",
               "standardebooks.org", "covers.openlibrary.org",
               "rss.marketingtools.apple.com"}  # fmt: skip
    assert set(home.internet.hosts) <= allowed
    if target := os.environ.get("NIGHTSTAND_CAPTURE"):
        text = json.dumps(answers, indent=1, ensure_ascii=False)
        token = answers["kobo"]["api_endpoint"].rsplit("/", 1)[1]
        Path(target).write_text(text.replace(token, "0" * 64) + "\n", encoding="utf-8")


async def home_job_needs_pick(home: Home, job_id: str) -> dict[str, Any]:
    async def reached() -> dict[str, Any] | None:
        job = await home.ask("GET", f"/api/jobs/{job_id}", keep="job_needs_pick")
        return job if job["state"] == "NEEDS_PICK" else None

    return await until(reached)


# -- Drop folder, events, and restarts ---------------------------------------------------------


async def test_drop_folder(home: Home) -> None:
    await home.set_up()
    folder = home.app.state.settings.drop_dir
    (folder / "Dropped.epub").write_bytes(make_epub("Dropped"))
    (folder / "notes.epub").write_text("not a book")

    async def moved() -> bool | None:
        await home.app.state.drop_folder.tick()
        done = (folder / ".done" / "Dropped.epub").exists()
        return (done and (folder / ".rejected" / "notes.epub.txt").exists()) or None

    await until(moved)
    (item,) = (await home.ask("GET", "/api/library"))["items"]
    assert (item["title"], item["format"]) == ("Dropped", "kepub")


async def test_events(home: Home) -> None:
    await home.set_up()
    cookie = "; ".join(f"{name}={value}" for name, value in home.browser.cookies.items())
    stream = asyncio.create_task(
        Wire(home.app)("GET", "/api/events", headers={"cookie": cookie}, cut_after=20_000)
    )
    await until(lambda: listening(home))
    job = await home.upload("Live")
    await home.job(job["id"], "READY_TO_SYNC")
    await asyncio.sleep(0.1)
    home.app.state.bus.close()  # as at shutdown
    answer = await asyncio.wait_for(stream, 5)
    assert answer.headers["content-type"].startswith("text/event-stream")
    events = [part.split("\ndata: ") for part in answer.body.decode().split("\n\n") if part]
    found = [(kind.removeprefix("event: "), json.loads(data)) for kind, data in events]
    assert found[0][0] == "heartbeat"
    assert ("READY_TO_SYNC", job["id"]) in [(d["state"], d["id"]) for k, d in found if k == "job"]
    assert "Live" in [d["title"] for k, d in found if k == "library"]


async def listening(home: Home) -> bool | None:
    return bool(home.app.state.bus._subscribers) or None


async def test_restart_keeps_everything_and_stops_cleanly(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    before = asyncio.all_tasks()
    async with running(settings) as home:
        await home.set_up()
        cookies = dict(home.browser.cookies)
        job = await home.upload("Kept")
        await home.job(job["id"], "READY_TO_SYNC")
        endpoint = (await home.ask("GET", "/api/kobo"))["api_endpoint"]
        assert len(asyncio.all_tasks() - before) >= 5  # dispatcher, watchdog, shelves, drop, night
    await asyncio.sleep(0)
    left = {task for task in asyncio.all_tasks() - before if not task.done()}
    assert left == set()

    async with running(settings) as home:
        assert home.app.state.auth.setup_code is None
        home.browser.cookies.update(cookies)
        (item,) = (await home.ask("GET", "/api/library"))["items"]
        assert item["title"] == "Kept"
        assert (await home.ask("GET", "/api/kobo"))["api_endpoint"] == endpoint
