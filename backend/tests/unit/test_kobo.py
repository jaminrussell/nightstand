"""Kobo helpers, and the rules around them: sign-in, tokens, logs, OPDS, events, backups."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import itertools
import json
import logging
import sqlite3
import zipfile
import zlib
from datetime import datetime
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

import httpx
import pytest
from fastapi import FastAPI
from hypothesis import given
from hypothesis import strategies as st
from PIL import Image

from app import auth as auth_module
from app.auth import RateLimiter, redact, verify_rs256
from app.config import ConfigError, Settings
from app.db import Database, iso
from app.events import EventBus
from app.kobo import covers
from app.kobo.download import merge, parse_range
from app.kobo.resources import BASELINE, with_our_keys
from app.kobo.state import parse_time
from app.kobo.store_proxy import StoreProxy, request_headers
from app.kobo.sync import MAX_LEGACY_TOKEN, make_token, parse_token
from app.routes_core import core_lifespan, install_core, nightly_is_due, run_nightly

PUBLIC = "https://books.example.org"
SERVICES = "https://readingservices.kobo.com"


def make_settings(tmp_path: Path, **values: Any) -> Settings:
    defaults: dict[str, Any] = {
        "public_base_url": PUBLIC,
        "data_dir": tmp_path / "data",
        "drop_dir": tmp_path / "drop",
        "kobo_store_proxy": False,
        "kepubify_path": "/nonexistent/kepubify",
    }
    return Settings(_env_file=None, **{**defaults, **values})


class Site:
    """The app with one signed-in user."""

    def __init__(self, app: FastAPI, client: httpx.AsyncClient, store_calls: list[Any]) -> None:
        self.app, self.client, self.store_calls = app, client, store_calls
        self.db: Database = app.state.db

    def user(self) -> sqlite3.Row:
        with self.db.read() as conn:
            return conn.execute("SELECT * FROM users").fetchone()

    def add_book(self, title: str = "A Book", **values: Any) -> int:
        store = self.app.state.store
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w") as archive:
            archive.writestr("mimetype", "application/epub+zip")
            archive.writestr("META-INF/container.xml", CONTAINER)
            archive.writestr("b.opf", OPF)
            archive.writestr("c.xhtml", f"<html><body><p>{'word ' * 9000}</p></body></html>")
        path = store.root / "source.epub"
        path.write_bytes(out.getvalue())
        with self.db.write() as conn:
            return store.commit_import(conn, 1, store.import_book(path), title=title, **values)


CONTAINER = (
    '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles>'
    '<rootfile full-path="b.opf"/></rootfiles></container>'
)
OPF = (
    '<package xmlns="http://www.idpf.org/2007/opf"'
    ' xmlns:dc="http://purl.org/dc/elements/1.1/"><metadata><dc:title>T</dc:title>'
    "<dc:creator>Ann Author</dc:creator></metadata>"
    '<manifest><item id="c" href="c.xhtml"/></manifest><spine><itemref idref="c"/></spine></package>'
)


@pytest.fixture
async def site(tmp_path: Path, request: pytest.FixtureRequest):
    options = getattr(request, "param", {})
    settings = make_settings(tmp_path, **options)
    calls: list[httpx.Request] = []

    def store(call: httpx.Request) -> httpx.Response:
        calls.append(call)
        headers = {"set-cookie": "a=b", "x-kobo-sync": "continue", "x-other": "yes"}
        return httpx.Response(201, json={"ok": True}, headers=headers)

    app = FastAPI(lifespan=core_lifespan)
    fake = httpx.AsyncClient(transport=httpx.MockTransport(store))
    install_core(app, settings, proxy=StoreProxy(settings, fake))
    async with (
        core_lifespan(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app, client=("10.0.0.9", 1), raise_app_exceptions=False),
            base_url=PUBLIC,
            headers={"origin": PUBLIC},
        ) as client,
    ):
        site = Site(app, client, calls)
        if settings.auth_mode == "pin":
            body = {"setup_code": app.state.auth.setup_code, "name": "Mia", "pin": "246810"}
            answer = await client.post("/api/setup", json=body)
            assert answer.status_code == 201
        yield site


# -- Initialization ----------------------------------------------------------------------------


def test_reading_services_host_never_changes() -> None:
    base = f"{PUBLIC}/kobo/t"
    for proxy in (True, False):
        assert with_our_keys(BASELINE, PUBLIC, base, proxy=proxy)["reading_services_host"] == SERVICES
        assert with_our_keys({}, PUBLIC, base, proxy=proxy)["reading_services_host"] == SERVICES
        live = {"reading_services_host": "https://new.kobo.com", "other": 1}
        ours = with_our_keys(live, PUBLIC, base, proxy=proxy)
        assert ours["reading_services_host"] == "https://new.kobo.com"
        changed = {key for key in ours if ours[key] != live.get(key)}
        expected = {"library_sync", "image_host", "image_url_template", "image_url_quality_template"}
        assert changed == expected | (set() if proxy else {"oauth_host"})


def test_no_code_sends_sync_continue() -> None:
    for file in (Path(__file__).parents[2] / "app" / "kobo").glob("*.py"):
        for line in file.read_text().splitlines():
            if "x-kobo-sync" in line and "continue" in line:
                assert line.lstrip().startswith("#"), f"{file.name}: {line}"


# -- Tokens ------------------------------------------------------------------------------------


def test_token_round_trip() -> None:
    token = make_token("abc123")
    assert "." not in token
    assert parse_token(token).snapshot_id == "abc123"
    assert parse_token(None).kind == parse_token("  ").kind == "missing"
    assert parse_token("a.b").store_token == "a.b"
    assert parse_token("%%%").kind == "damaged"


def test_legacy_token_bomb() -> None:
    data = json.dumps({"data": {"raw_kobo_store_token": "x" * (MAX_LEGACY_TOKEN + 10)}}).encode()
    token = parse_token("z1:" + base64.b64encode(zlib.compress(data)).decode())
    assert (token.kind, token.store_token) == ("legacy", None)


@given(st.text(max_size=200))
def test_any_token_is_handled(text: str) -> None:
    parse_token(text)
    parse_token("z1:" + text)
    parse_token(base64.b64encode(text.encode("utf-8", "replace")).decode())


# -- Time, ranges, covers ----------------------------------------------------------------------


def test_parse_time() -> None:
    base = parse_time("2026-12-25T18:00:00Z")
    assert base is not None
    assert iso(base) == "2026-12-25T18:00:00Z"
    assert parse_time("2026-12-25T18:00:00.250Z") == base + 250
    assert parse_time("2026-12-25T18:00:00.2501234Z") == base + 250
    assert parse_time("2026-12-25T18:00:00") == base
    assert parse_time("2026-12-25T20:00:00.5+02:00") == base + 500
    assert [parse_time(bad) for bad in ("", "soon", None, 5, "2026-13-01T00:00:00Z")] == [None] * 5


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        (None, None),
        ("bytes=0-", (0, 100)),
        ("bytes=10-19", (10, 20)),
        ("bytes=90-500", (90, 100)),
        ("bytes=-30", (70, 100)),
        ("bytes=-500", (0, 100)),
        ("bytes=5-2", None),
        ("bytes=0-1,5-6", None),
        ("items=0-1", None),
        ("bytes=-", None),
    ],
)
def test_parse_range(header: str | None, expected: tuple[int, int] | None) -> None:
    assert parse_range(header, 100) == expected


def test_range_past_the_end() -> None:
    for header in ("bytes=100-", "bytes=100-200", "bytes=-0"):
        with pytest.raises(ValueError):
            parse_range(header, 100)


@given(st.lists(st.tuples(st.integers(0, 60), st.integers(0, 60)), max_size=12))
def test_merge_ranges(ranges: list[tuple[int, int]]) -> None:
    merged = merge(ranges)
    assert {n for a, b in merged for n in range(a, b)} == {n for a, b in ranges for n in range(a, b)}
    assert all(a[1] < b[0] for a, b in itertools.pairwise(merged))


def test_cover_ids() -> None:
    book_id = "0b0dbe35-8f63-5b1f-9d5c-000000000012"
    assert covers.book_id_of(f"{book_id}-3") == book_id
    assert covers.book_id_of(book_id) == book_id


async def test_covers(site: Site) -> None:
    item = site.add_book()
    big = io.BytesIO()
    Image.new("RGBA", (1000, 1500), (200, 0, 0, 128)).save(big, "PNG")
    answer = await site.client.post(f"/api/library/{item}/cover", files={"file": big.getvalue()})
    assert answer.status_code == 200
    assert answer.json()["cover_url"].endswith("v=2")
    with site.db.read() as conn:
        book_id = conn.execute("SELECT kobo_uuid FROM library_items").fetchone()[0]
    root = f"/kobo/{site.user()['kobo_token']}/images"
    for tail, size, mode in (
        ("355/530/false", (353, 530), "RGB"),
        ("5000/5000/false", (1000, 1500), "RGB"),  # never enlarged
        ("100/100/80/true", (67, 100), "L"),
    ):
        for _ in range(2):  # the second one comes from the disk
            answer = await site.client.get(f"{root}/{book_id}-2/{tail}/image.jpg")
            assert answer.headers["content-type"] == "image/jpeg"
            with Image.open(io.BytesIO(answer.content)) as image:
                assert (image.format, image.size, image.mode) == ("JPEG", size, mode)
                assert "progressive" not in image.info
    assert (await site.client.get(f"{root}/other-id/10/10/false/image.jpg")).status_code == 404
    site.app.state.settings.kobo_store_proxy = True
    answer = await site.client.get(f"{root}/other-id/10/20/false/image.jpg")
    assert answer.status_code == 307
    assert answer.headers["location"].startswith("https://cdn.kobo.com/book-images/other-id/10/20/")
    bad = await site.client.post(f"/api/library/{item}/cover", files={"file": b"not an image"})
    assert bad.status_code == 422


# -- Store proxy -------------------------------------------------------------------------------


def test_proxy_headers() -> None:
    sent = request_headers(
        {
            "Host": "x", "Cookie": "s", "CF-Ray": "1", "Cf-Access-Jwt-Assertion": "j",
            "X-Forwarded-For": "1.2.3.4", "X-Real-IP": "1.2.3.4", "Connection": "close, X-Hop",
            "X-Hop": "1", "x-kobo-synctoken": "ours", "Authorization": "Bearer kobo",
            "x-kobo-userkey": "key",
        }
    )  # fmt: skip
    assert sent == {"Authorization": "Bearer kobo", "x-kobo-userkey": "key"}


@pytest.mark.parametrize("site", [{"kobo_store_proxy": True}], indirect=True)
async def test_proxy_forwarding(site: Site) -> None:
    root = f"/kobo/{site.user()['kobo_token']}"
    answer = await site.client.get(f"{root}/v1/products/x?page=2")
    assert answer.status_code == 307
    assert answer.headers["location"] == "https://storeapi.kobo.com/v1/products/x?page=2"
    assert site.store_calls == []

    answer = await site.client.post(f"{root}/v1/analytics/event", json={"a": 1})
    assert (answer.status_code, answer.json()) == (201, {"ok": True})
    assert "set-cookie" not in answer.headers
    assert "x-kobo-sync" not in answer.headers
    assert answer.headers["x-other"] == "yes"
    assert str(site.store_calls[0].url) == "https://storeapi.kobo.com/v1/analytics/event"

    for path in ("/v3/x", "/v1/%2e%2e/admin", "/v1/a%2Fb", "/v1/a%5cb", "/", "/v1x/y", "//evil/v1/"):
        answer = await site.client.post(root + path)
        assert answer.status_code == 404, path
    answer = await site.client.post(f"{root}/v1/big", content=b"x" * (1024 * 1024 + 1))
    assert answer.status_code == 413
    assert len(site.store_calls) == 1


async def test_proxy_off(site: Site) -> None:
    root = f"/kobo/{site.user()['kobo_token']}"
    for path, expected in (
        ("/v1/user/loyalty/benefits", {"Benefits": {}}),
        ("/v1/analytics/gettests", {"Result": "Success", "TestKey": "", "Tests": {}}),
        ("/v1/anything", {}),
    ):
        answer = await site.client.get(root + path)
        assert (answer.status_code, answer.json()) == (200, expected)
        assert answer.headers["content-type"] == "application/json; charset=utf-8"
    assert (await site.client.post(f"{root}/oauth/connect/token")).json()["token_type"] == "Bearer"


# -- Sign-in and access ------------------------------------------------------------------------


async def test_session_and_csrf(site: Site) -> None:
    session = (await site.client.get("/api/session")).json()
    assert session["user"] == {"id": 1, "name": "Mia", "is_admin": True}
    with site.db.read() as conn:
        saved = conn.execute("SELECT token_hash FROM sessions").fetchone()[0]
    cookie = site.client.cookies["nightstand_session"]
    assert saved == hashlib.sha256(cookie.encode()).hexdigest()

    path = "/api/collections"
    for origin in ("https://evil.example", "null", PUBLIC + ".evil.example"):
        answer = await site.client.post(path, json={"name": "x"}, headers={"origin": origin})
        assert answer.status_code == 403
        assert answer.json()["error"]["code"] == "BAD_ORIGIN"
    del site.client.headers["origin"]
    assert (await site.client.post(path, json={"name": "x"})).status_code == 403
    site.client.headers["origin"] = PUBLIC
    assert (await site.client.post(path, json={"name": "x"})).status_code == 201

    answer = await site.client.delete("/api/session")
    assert answer.status_code == 204
    site.client.cookies.set("nightstand_session", cookie)
    answer = await site.client.get("/api/library")
    assert answer.status_code == 401
    assert answer.json()["error"]["code"] == "SIGN_IN"


async def test_cookie_flags_and_second_setup(site: Site) -> None:
    answer = await site.client.post("/api/session", json={"user_id": 1, "pin": "246810"})
    flags = answer.headers["set-cookie"].lower()
    assert all(flag in flags for flag in ("httponly", "secure", "samesite=lax", "max-age=15552000"))
    body = {"setup_code": "x", "name": "Eve", "pin": "111111"}
    assert (await site.client.post("/api/setup", json=body)).status_code == 403


async def test_pin_lockout(site: Site, monkeypatch: pytest.MonkeyPatch) -> None:
    clock = [1_800_000_000_000]
    monkeypatch.setattr(auth_module, "now_ms", lambda: clock[0])

    async def attempt(pin: str) -> httpx.Response:
        return await site.client.post("/api/session", json={"user_id": 1, "pin": pin})

    # At once: the limit must hold for parallel guesses too.
    answers = await asyncio.gather(*(attempt("000000") for _ in range(12)))
    codes = sorted(answer.status_code for answer in answers)
    assert codes == [401] * 5 + [429] * 7
    locked = await attempt("246810")
    assert locked.status_code == 429
    assert 0 < int(locked.headers["retry-after"]) <= 60
    clock[0] += 61_000
    assert (await attempt("000000")).status_code == 401
    clock[0] += 61_000
    assert (await attempt("246810")).status_code == 429  # now two minutes
    clock[0] += 61_000
    assert (await attempt("246810")).status_code == 200
    assert (await attempt("000000")).status_code == 401  # and the count starts again


async def test_validation_error_does_not_repeat_the_pin(site: Site) -> None:
    answer = await site.client.post("/api/session", json={"user_id": "x", "pin": "9" * 80})
    assert answer.status_code == 422
    assert "9999" not in answer.text


async def test_wrong_kobo_token(site: Site) -> None:
    codes = [
        (await site.client.get(f"/kobo/{n:064x}/v1/initialization")).status_code for n in range(40)
    ]
    assert codes == [404] * 30 + [429] * 10
    good = f"/kobo/{site.user()['kobo_token']}/v1/initialization"
    assert (await site.client.get(good)).status_code == 200


def test_auth_mode_none_needs_a_private_address(tmp_path: Path) -> None:
    for url in ("http://192.168.1.5:8787", "http://localhost:1", "http://nas.local", "http://100.99.1.2"):
        make_settings(tmp_path, auth_mode="none", public_base_url=url).check_startup()
    for url in (PUBLIC, "http://8.8.8.8", "http://0.0.0.0:80", "http://localhost.evil.com"):
        with pytest.raises(ConfigError):
            make_settings(tmp_path, auth_mode="none", public_base_url=url).check_startup()


@pytest.mark.parametrize(
    "site", [{"auth_mode": "proxy", "trusted_proxies": "10.0.0.0/24"}], indirect=True
)
async def test_proxy_mode(site: Site) -> None:
    code = site.app.state.auth.setup_code
    body = {"setup_code": code, "name": "Mia", "pin": "246810"}
    me = {"remote-user": "Mia@Example.org"}
    assert (await site.client.post("/api/setup", json=body, headers=me)).status_code == 201
    assert (await site.client.get("/api/library", headers=me)).status_code == 200
    assert (await site.client.get("/api/library")).status_code == 401
    other = httpx.ASGITransport(site.app, client=("203.0.113.7", 1))
    async with httpx.AsyncClient(transport=other, base_url=PUBLIC) as outside:
        assert (await outside.get("/api/library", headers=me)).status_code == 401


def test_rs256() -> None:
    # A fixed 2048-bit test key, made only for this test: p and q are Mersenne primes.
    p, q, e = 2**1279 - 1, 2**2203 - 1, 65537
    n, d = p * q, pow(e, -1, (p - 1) * (q - 1))
    size = (n.bit_length() + 7) // 8
    der = bytes.fromhex("3031300d060960864801650304020105000420")
    digest = der + hashlib.sha256(b"message").digest()
    block = b"\0\1" + b"\xff" * (size - len(digest) - 3) + b"\0" + digest
    signature = pow(int.from_bytes(block), d, n).to_bytes(size)
    assert verify_rs256(b"message", signature, n, e)
    assert not verify_rs256(b"messagE", signature, n, e)
    assert not verify_rs256(b"message", signature[:-1] + b"\0", n, e)
    assert not verify_rs256(b"message", b"\0" * size, n, e)


def test_rate_limiter() -> None:
    limiter = RateLimiter(2, 60)
    assert [limiter.hit("a"), limiter.hit("a"), limiter.hit("a"), limiter.hit("b")] == [
        True, True, False, True,
    ]  # fmt: skip


# -- Logs --------------------------------------------------------------------------------------


async def test_logs_hide_tokens(site: Site, caplog: pytest.LogCaptureFixture) -> None:
    secret = "ab" * 32
    assert redact(f"GET /kobo/{secret}/v1/x?a=1") == "GET /kobo/***/v1/x?a=1"
    assert redact(f"/opds/{secret}") == "/opds/***"
    with caplog.at_level(logging.INFO):
        logging.getLogger("uvicorn.access").info(
            '%s - "%s %s HTTP/%s" %d', "1.2.3.4:5", "GET", f"/kobo/{secret}/v1/x", "1.1", 200
        )
        logging.getLogger("x").warning("url %s", httpx.URL(f"https://a/opds/{secret}/all?token=t0p"))
        logging.getLogger("x").warning("%(where)s", {"where": f"/kobo/{secret}"})
    assert secret not in caplog.text
    assert "t0p" not in caplog.text
    assert caplog.text.count("/***") == 3


# -- Library API -------------------------------------------------------------------------------


async def test_library_list_and_edit(site: Site) -> None:
    empyrean = {"author": "Rebecca Yarros", "series_name": "The Empyrean"}
    for title, position in (("Iron Flame", 2.0), ("A Side Story", 1.5), ("Fourth Wing", 1.0)):
        site.add_book(title, series_position=position, **empyrean)
    site.add_book("The Alone Book")
    get = site.client.get

    async def titles(query: str) -> list[str]:
        return [item["title"] for item in (await get(f"/api/library?{query}")).json()["items"]]

    assert await titles("sort=series") == [
        "Fourth Wing", "A Side Story", "Iron Flame", "The Alone Book",
    ]  # fmt: skip
    assert await titles("sort=title&q=yarros") == ["Fourth Wing", "Iron Flame", "A Side Story"]
    assert await titles("filter=reading") == []

    answer = await site.client.patch("/api/library/1", json={"series_position": "2.5"})
    assert answer.json()["series_position"] == "2.5"
    assert (await site.client.patch("/api/library/1", json={"title": " "})).status_code == 422
    assert (await get("/api/library/99")).status_code == 404
    assert (await site.client.post("/api/library/1/replace", json={})).status_code == 503

    answer = await get("/api/library/1/download?format=epub")
    assert answer.headers["content-disposition"].endswith("Iron%20Flame.epub")
    assert zipfile.is_zipfile(io.BytesIO(answer.content))
    assert (await get("/api/library/1/download?format=kepub")).status_code == 404


async def test_library_pages(site: Site) -> None:
    for n in range(130):
        site.add_book(f"Book {n:03}")
    seen, cursor = [], ""
    while cursor is not None:
        page = (await site.client.get(f"/api/library?cursor={cursor}")).json()
        seen += [item["title"] for item in page["items"]]
        cursor = page["next_cursor"]
        if len(seen) == 60:
            site.add_book("Added while scrolling")
    assert seen == [f"Book {n:03}" for n in reversed(range(130))]
    assert (await site.client.get("/api/library?cursor=%00")).status_code == 400


async def test_rotate_token(site: Site) -> None:
    site.add_book()
    old = site.user()["kobo_token"]
    status = (await site.client.post("/api/kobo/rotate-token")).json()
    new = site.user()["kobo_token"]
    assert status["conf_line"] == f"api_endpoint={PUBLIC}/kobo/{new}"
    assert status["waiting_count"] == 1
    assert (await site.client.get(f"/kobo/{old}/v1/library/sync")).status_code == 404
    with site.db.read() as conn:
        assert conn.execute("SELECT resend_seq FROM library_items").fetchone()[0] == 1


async def test_settings_hide_secrets(site: Site) -> None:
    changes = {"shelfmark_api_key": "s3cret", "languages": "en,fr", "shelfmark_url": "http://sm:8084/"}
    answer = await site.client.patch("/api/system/settings", json=changes)
    assert answer.json()["shelfmark_api_key"] == {"set": True}
    assert answer.json()["languages"] == ["en", "fr"]
    assert site.app.state.settings.secret("shelfmark_api_key") == "s3cret"
    system = await site.client.get("/api/system")
    assert "s3cret" not in system.text
    assert system.json()["kepubify"] is None
    for bad in ({"shelfmark_url": "file:///x"}, {"public_base_url": "http://x"}, {"store_country": 5}):
        assert (await site.client.patch("/api/system/settings", json=bad)).status_code == 422
    fresh = make_settings(site.app.state.settings.data_dir.parent)
    fresh.load_overrides(site.db)
    assert fresh.secret("shelfmark_api_key") == "s3cret"


# -- OPDS --------------------------------------------------------------------------------------


async def test_opds(site: Site) -> None:
    site.add_book("Q&A <1>\x0b", series_name="The Empyrean", series_position=1.0)
    root = f"/opds/{site.user()['opds_token']}"
    client = site.client
    client.cookies.clear()
    atom = "{http://www.w3.org/2005/Atom}"
    for path in ("", "/recent", "/all", "/series", "/authors", "/search?q=q%26a", "/opensearch.xml",
                 "/series?name=The+Empyrean", "/authors?name=Ann+Author"):  # fmt: skip
        answer = await client.get(root + path)
        assert answer.status_code == 200, path
        feed = ElementTree.fromstring(answer.content)
        if path != "/opensearch.xml":
            assert feed.findall(f"{atom}entry"), path
    feed = ElementTree.fromstring((await client.get(f"{root}/all")).content)
    links = {
        link.get("rel"): link for link in feed.find(f"{atom}entry").findall(f"{atom}link")  # type: ignore[union-attr]
    }
    book = links["http://opds-spec.org/acquisition"]
    assert book.get("type") == "application/epub+zip"
    answer = await client.get(book.get("href") or "")
    assert zipfile.is_zipfile(io.BytesIO(answer.content))
    image = await client.get(links["http://opds-spec.org/image"].get("href") or "")
    assert image.headers["content-type"] == "image/jpeg"

    assert (await client.get(f"/opds/{'0' * 64}")).status_code == 404
    answer = await client.get("/opds/all")
    assert answer.status_code == 401
    assert answer.headers["www-authenticate"].startswith("Basic")
    assert (await client.get("/opds/all", auth=("mia", "246810"))).status_code == 200
    assert (await client.get("/opds/all", auth=("mia", "999999"))).status_code == 401


# -- Events ------------------------------------------------------------------------------------


async def test_event_bus() -> None:
    bus = EventBus(heartbeat=0.05)
    bus.register("library", lambda user_id, item_id: {"id": item_id})
    stream = bus.stream(1)
    assert b"heartbeat" in await anext(stream)
    bus.publish("job", {"id": "other"}, user_id=2)
    await asyncio.to_thread(bus.publish_library, 1, 7)
    assert await anext(stream) == b'event: library\ndata: {"id": 7}\n\n'
    assert b"heartbeat" in await anext(stream)
    bus.close()
    with pytest.raises(StopAsyncIteration):
        await anext(stream)


async def test_slow_listener_is_dropped() -> None:
    bus = EventBus()
    stream = bus.stream(1)
    await anext(stream)
    for n in range(2000):
        bus.publish("job", n, 1)
    await asyncio.sleep(0)
    received = [item async for item in stream]
    assert len(received) < 2000


# -- Database ----------------------------------------------------------------------------------


async def test_schema_rules(site: Site) -> None:
    sql = (
        "INSERT INTO jobs (id, user_id, origin, state, reason_code, reason, deadline_at,"
        " state_changed_at, created_at, updated_at) VALUES ('j', 1, 'upload', ?, ?, ?, ?, 1, 1, 1)"
    )
    for bad in (("QUEUED", None, None, None), ("FAILED", None, None, None), ("ODD", None, None, 1)):
        with pytest.raises(sqlite3.IntegrityError), site.db.write() as conn:
            conn.execute(sql, bad)
    with site.db.write() as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
        assert conn.execute("PRAGMA synchronous").fetchone()[0] == 1
        with pytest.raises(RuntimeError, match="nested"), site.db.write():
            pass
        conn.execute(sql, ("QUEUED", None, None, 1))
    health = await site.client.get("/api/health")
    assert (health.status_code, health.json()) == (200, {"status": "degraded"})


async def test_nightly(site: Site) -> None:
    site.add_book()
    state = site.app.state
    for _ in range(2):
        result = run_nightly(state.settings, site.db, state.store)
    assert (result["checked"], result["damaged"]) == (1, 0)
    copy = sqlite3.connect(state.settings.data_dir / "backups" / result["backup"])
    assert copy.execute("SELECT COUNT(*) FROM library_items").fetchone()[0] == 1
    copy.close()
    now = datetime(2026, 12, 25, 12, 0).astimezone()
    at = lambda hour, day=25: datetime(2026, 12, day, hour).astimezone().timestamp() * 1000
    assert nightly_is_due(int(at(2)), now)
    assert not nightly_is_due(int(at(4)), now)
    assert not nightly_is_due(int(at(4, 24)), now.replace(hour=1))
