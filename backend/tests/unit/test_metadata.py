"""Metadata tests. The provider answers use values recorded from the live APIs on 2026-12-25.

The schema below is a copy of docs/SPEC-BACKEND.md, section 4, so that this file does not depend
on `app.db`.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import sqlite3
import sys
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import respx
from fastapi import FastAPI
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from app.metadata import MetadataService, Options, discovery, recommend
from app.metadata.apple import cover_at
from app.metadata.covers import CoverRejected, CoverService, check_cover_url, draw_cover
from app.metadata.fusion import (
    AuthorRef,
    Record,
    SeriesLink,
    author_key,
    detect_language,
    fuse,
    normalize_query,
    rank_works,
    sanitize_description,
    title_key,
    to_isbn13,
    work_id,
)
from app.metadata.http_cache import (
    CachedHttp,
    CachePolicy,
    CircuitBreaker,
    Database,
    ProviderLimits,
    ProviderUnavailable,
    TokenBucket,
    parse_retry_after,
)
from app.metadata.series import (
    format_position,
    infer_series,
    openlibrary_series,
    position_order,
    strip_series,
)
from app.routes_metadata import create_metadata_router, decode_cursor, encode_cursor

SCHEMA = """
CREATE TABLE users (
  id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, is_admin INTEGER NOT NULL DEFAULT 0,
  pin_hash TEXT, proxy_identity TEXT UNIQUE,
  kobo_token TEXT NOT NULL UNIQUE, opds_token TEXT NOT NULL UNIQUE, created_at INTEGER NOT NULL);
CREATE TABLE sessions (
  token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users ON DELETE CASCADE,
  created_at INTEGER NOT NULL, expires_at INTEGER NOT NULL);
CREATE TABLE auth_failures (ip TEXT PRIMARY KEY, count INTEGER NOT NULL, locked_until INTEGER);
CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);

-- Metadata
CREATE TABLE authors (
  id TEXT PRIMARY KEY, name TEXT NOT NULL, apple_id TEXT UNIQUE, openlibrary_id TEXT UNIQUE,
  bio TEXT, photo_url TEXT, refreshed_at INTEGER);
CREATE TABLE series (
  id TEXT PRIMARY KEY, name TEXT NOT NULL, openlibrary_key TEXT UNIQUE, refreshed_at INTEGER);
CREATE TABLE works (
  id TEXT PRIMARY KEY, title TEXT NOT NULL, subtitle TEXT, title_key TEXT NOT NULL, author_key TEXT NOT NULL,
  description TEXT, language TEXT, first_published INTEGER, release_date TEXT, cover_url TEXT,
  rating REAL, rating_count INTEGER, rating_source TEXT, popularity REAL NOT NULL DEFAULT 0,
  kind TEXT NOT NULL DEFAULT 'book' CHECK (kind IN ('book','collection','graphic','companion')),
  genres TEXT NOT NULL DEFAULT '[]', subjects TEXT NOT NULL DEFAULT '[]', refreshed_at INTEGER NOT NULL);
CREATE INDEX works_key ON works(title_key, author_key);
CREATE TABLE work_aliases (alias_id TEXT PRIMARY KEY, work_id TEXT NOT NULL REFERENCES works);
CREATE TABLE work_authors (
  work_id TEXT NOT NULL REFERENCES works ON DELETE CASCADE, author_id TEXT NOT NULL REFERENCES authors,
  position INTEGER NOT NULL, PRIMARY KEY (work_id, author_id));
CREATE TABLE work_series (
  work_id TEXT NOT NULL REFERENCES works ON DELETE CASCADE, series_id TEXT NOT NULL REFERENCES series,
  position REAL, confidence TEXT NOT NULL CHECK (confidence IN ('provider','inferred')),
  PRIMARY KEY (work_id, series_id));
CREATE TABLE work_identifiers (
  scheme TEXT NOT NULL CHECK (scheme IN ('isbn13','apple','openlibrary','google','hardcover','gutenberg')),
  value TEXT NOT NULL, work_id TEXT NOT NULL REFERENCES works ON DELETE CASCADE, PRIMARY KEY (scheme, value));
CREATE TABLE http_cache (
  key TEXT PRIMARY KEY, provider TEXT NOT NULL, status INTEGER NOT NULL, body BLOB,
  fetched_at INTEGER NOT NULL, fresh_until INTEGER NOT NULL, stale_until INTEGER NOT NULL);
CREATE TABLE shelf_items (
  shelf TEXT NOT NULL, rank INTEGER NOT NULL, work_id TEXT NOT NULL REFERENCES works ON DELETE CASCADE,
  refreshed_at INTEGER NOT NULL, PRIMARY KEY (shelf, rank));
CREATE TABLE work_feedback (
  user_id INTEGER NOT NULL REFERENCES users, work_id TEXT NOT NULL REFERENCES works,
  value TEXT NOT NULL CHECK (value IN ('like','dismiss')), PRIMARY KEY (user_id, work_id));
CREATE VIRTUAL TABLE gutenberg_fts USING fts5(gid UNINDEXED, title, authors, language UNINDEXED);

-- Files and library
CREATE TABLE artifacts (
  sha256 TEXT PRIMARY KEY, format TEXT NOT NULL CHECK (format IN ('epub','kepub')),
  fixed_layout INTEGER NOT NULL DEFAULT 0, size_bytes INTEGER NOT NULL CHECK (size_bytes > 0),
  path TEXT NOT NULL UNIQUE, converter TEXT, verified_at INTEGER, created_at INTEGER NOT NULL);
CREATE TABLE library_items (
  id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users, work_id TEXT REFERENCES works,
  title TEXT NOT NULL, author TEXT NOT NULL, description TEXT, language TEXT NOT NULL DEFAULT 'en',
  publisher TEXT, published TEXT, series_name TEXT, series_position REAL,
  original_sha TEXT NOT NULL REFERENCES artifacts, kobo_sha TEXT NOT NULL REFERENCES artifacts,
  kobo_uuid TEXT NOT NULL UNIQUE, file_generation INTEGER NOT NULL DEFAULT 1,
  cover_path TEXT, cover_rev INTEGER NOT NULL DEFAULT 1,
  on_kobo INTEGER NOT NULL DEFAULT 1, resend_seq INTEGER NOT NULL DEFAULT 0,
  warning TEXT, metadata_updated_at INTEGER NOT NULL, created_at INTEGER NOT NULL, deleted_at INTEGER);
CREATE UNIQUE INDEX library_one_live ON library_items(user_id, work_id) WHERE deleted_at IS NULL AND work_id IS NOT NULL;
CREATE TABLE collections (
  id TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users, name TEXT NOT NULL,
  created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL, UNIQUE (user_id, name));
CREATE TABLE collection_items (
  collection_id TEXT NOT NULL REFERENCES collections ON DELETE CASCADE,
  item_id INTEGER NOT NULL REFERENCES library_items ON DELETE CASCADE,
  added_at INTEGER NOT NULL, PRIMARY KEY (collection_id, item_id));

-- Acquisition
CREATE TABLE jobs (
  id TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users, work_id TEXT REFERENCES works,
  origin TEXT NOT NULL CHECK (origin IN ('request','upload','drop')),
  state TEXT NOT NULL CHECK (state IN ('QUEUED','SEARCHING','DOWNLOADING','CONVERTING','READY_TO_SYNC',
                                       'SYNCED_TO_KOBO','NEEDS_PICK','FAILED','CANCELLED')),
  reason_code TEXT, reason TEXT, progress REAL, status_text TEXT,
  candidate_id INTEGER, attempts INTEGER NOT NULL DEFAULT 0, restarts INTEGER NOT NULL DEFAULT 0,
  library_item_id INTEGER REFERENCES library_items, replaces_item_id INTEGER REFERENCES library_items,
  bytes_done INTEGER, bytes_total INTEGER, state_changed_at INTEGER NOT NULL, progress_at INTEGER, deadline_at INTEGER, keep_looking_until INTEGER,
  created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL,
  CHECK (state NOT IN ('QUEUED','SEARCHING','DOWNLOADING','CONVERTING') OR deadline_at IS NOT NULL),
  CHECK (state NOT IN ('NEEDS_PICK','FAILED') OR (reason_code IS NOT NULL AND reason IS NOT NULL)));
CREATE UNIQUE INDEX jobs_one_active ON jobs(user_id, work_id)
  WHERE work_id IS NOT NULL AND state IN ('QUEUED','SEARCHING','DOWNLOADING','CONVERTING','NEEDS_PICK');
CREATE TABLE candidates (
  id INTEGER PRIMARY KEY, job_id TEXT NOT NULL REFERENCES jobs ON DELETE CASCADE,
  provider TEXT NOT NULL, provider_ref TEXT NOT NULL, title TEXT NOT NULL, author TEXT, format TEXT NOT NULL,
  size_bytes INTEGER, language TEXT, source_label TEXT NOT NULL, score INTEGER NOT NULL,
  warnings TEXT NOT NULL DEFAULT '[]', rejected_reason TEXT, payload TEXT NOT NULL,
  UNIQUE (job_id, provider, provider_ref));
CREATE TABLE job_events (
  id INTEGER PRIMARY KEY, job_id TEXT NOT NULL REFERENCES jobs ON DELETE CASCADE,
  at INTEGER NOT NULL, state TEXT NOT NULL, message TEXT NOT NULL);

-- Kobo
CREATE TABLE devices (
  id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users, device_hash TEXT NOT NULL,
  model TEXT, firmware TEXT, first_seen INTEGER NOT NULL, last_seen INTEGER NOT NULL, last_sync_at INTEGER, last_sync_ok INTEGER,
  UNIQUE (user_id, device_hash));
CREATE TABLE sync_snapshots (
  id TEXT PRIMARY KEY, device_id INTEGER NOT NULL REFERENCES devices ON DELETE CASCADE,
  parent_id TEXT, content BLOB NOT NULL, store_token TEXT, created_at INTEGER NOT NULL, acked_at INTEGER);
CREATE INDEX snapshots_device ON sync_snapshots(device_id, created_at);
CREATE TABLE deliveries (
  device_id INTEGER NOT NULL REFERENCES devices ON DELETE CASCADE, kobo_uuid TEXT NOT NULL,
  sha256 TEXT NOT NULL, fingerprint TEXT, ranges TEXT NOT NULL DEFAULT '[]',
  completed_at INTEGER, confirmed_at INTEGER, PRIMARY KEY (device_id, kobo_uuid, sha256));
CREATE TABLE reading_states (
  user_id INTEGER NOT NULL REFERENCES users, kobo_uuid TEXT NOT NULL, rev INTEGER NOT NULL DEFAULT 1,
  origin_device_id INTEGER REFERENCES devices ON DELETE SET NULL,
  status TEXT NOT NULL CHECK (status IN ('ReadyToRead','Reading','Finished')),
  progress REAL, chapter_progress REAL, location_value TEXT, location_type TEXT, location_source TEXT,
  minutes_read INTEGER, minutes_left INTEGER, times_started INTEGER NOT NULL DEFAULT 0,
  device_modified TEXT NOT NULL, device_modified_ms INTEGER NOT NULL, updated_at INTEGER NOT NULL,
  PRIMARY KEY (user_id, kobo_uuid));
CREATE TABLE reading_history (
  id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, kobo_uuid TEXT NOT NULL, device_id INTEGER,
  status TEXT, progress REAL, location TEXT, device_modified TEXT, received_at INTEGER NOT NULL,
  suspected_reset INTEGER NOT NULL DEFAULT 0);
"""

# --------------------------------------------------------------------------- provider answers

NOW = 1_798_200_000.0  # 2026-12-25
YARROS = 802770747
ENGLISH = (
    "Twenty-year-old Violet Sorrengail was supposed to enter the Scribe Quadrant, living a quiet "
    "life among books and history. Now, the commanding general has ordered her to join the "
    "hundreds of candidates striving to become the elite of Navarre."
)
FRENCH = (
    "Violet Sorrengail, vingt ans, était destinée à une vie paisible parmi les livres. Mais la "
    "générale, sa mère, lui ordonne de rejoindre les candidats qui veulent devenir des dragonniers "
    "et qui sont prêts à tout pour survivre dans une école sans pitié."
)
HUNGARIAN = (
    "Lépj a sárkánylovasok képzésére szolgáló katonai iskola falai közé, és ismerd meg ezt az elit "
    "és brutális világot. A húszéves Violet Sorrengail nem harcosnak készült, de az anyja, a "
    "tábornok azt akarja, hogy ő is a jelöltek közé álljon."
)


def ebook(
    track: int,
    title: str,
    artist: str = "Rebecca Yarros",
    *,
    artist_id: int = YARROS,
    genres: tuple[str, ...] = ("Fantasy", "Sci-Fi & Fantasy"),
    ratings: int = 0,
    released: str = "2023-05-02",
    isbn: str = "",
    description: str = ENGLISH,
) -> dict[str, Any]:
    art = f"https://is1-ssl.mzstatic.com/image/thumb/Publication126/v4/a7/eb/{isbn or track}.jpg"
    item = {
        "kind": "ebook", "trackId": track, "trackName": title, "artistName": artist,
        "artistId": artist_id, "genres": [*genres, "Books"], "description": description,
        "releaseDate": f"{released}T07:00:00Z", "artworkUrl100": f"{art}/100x100bb.jpg",
    }  # fmt: skip
    return item | ({"averageUserRating": 4.5, "userRatingCount": ratings} if ratings else {})


def ol_doc(
    key: str,
    title: str,
    author: str | None = "Rebecca Yarros",
    *,
    author_id: str = "OL7825177A",
    year: int | None = 2023,
    isbn: tuple[str, ...] = (),
    language: tuple[str, ...] = ("eng",),
    subject: tuple[str, ...] = (),
    series: tuple[str, str, str] | None = None,
    readers: int = 0,
    ratings: int = 0,
    cover: int | None = 14407898,
    **extra: Any,
) -> dict[str, Any]:
    doc: dict[str, Any] = {"key": f"/works/{key}", "title": title, "readinglog_count": readers}
    if author:
        doc |= {"author_name": [author], "author_key": [author_id]}
    if series:
        doc |= {
            "series_key": [series[0]], "series_name": [series[1]], "series_position": [series[2]]
        }  # fmt: skip
    if ratings:
        doc |= {"ratings_average": 4.348485, "ratings_count": ratings}
    values = {"first_publish_year": year, "isbn": list(isbn), "language": list(language)}
    values |= {"subject": list(subject), "cover_i": cover}
    return doc | {k: v for k, v in values.items() if v} | extra


EMPYREAN = "OL331363L"
APPLE_YARROS = [
    ebook(6443545299, "Fourth Wing", ratings=1785, isbn="9781649374080"),
    ebook(6474303567, "Fourth Wing - Version française", ratings=109, released="2024-02-07",
          genres=("Romance",), description=FRENCH),
    ebook(6788968057, "Fourth Wing, The Graphic Novel: Volume One", released="2027-04-06",
          artist="Rebecca Yarros & Anabel Rossi", genres=("Comics & Graphic Novels",)),
    ebook(6448919432, "Iron Flame", ratings=1716, released="2023-11-07", isbn="9781649375858"),
    ebook(6480186648, "Onyx Storm", ratings=993, released="2025-01-21", isbn="9781649376947",
          genres=("Paranormal Romance", "Romance", "Fantasy")),
    ebook(6745891414, "Fourth Wing Special Edition", released="2024-11-18",
          description=HUNGARIAN),
    ebook(6593674688, "Fourth wing", released="2024-07-30", isbn="9789635802623",
          description=HUNGARIAN),
    ebook(1409702116, "The Last Letter", ratings=281, released="2019-02-26",
          genres=("Contemporary Romance", "Romance")),
    ebook(6756789951, "Variation", released="2026-01-21", description=FRENCH),
]  # fmt: skip
APPLE_OTHERS = [
    ebook(6823731140, "Summary Of Fourth Wing", "Simple Read", artist_id=6787567748),
    ebook(6752015459, "Study Guide: Fourth Wing by Rebecca Yarros (SuperSummary)", "SuperSummary",
          artist_id=1503360254, genres=("Education",)),
    ebook(6800138065, "FOURTH WING", "Robert S Doyon", artist_id=6785316778,
          genres=("Mysteries & Thrillers",)),
]  # fmt: skip
OL_YARROS = [
    ol_doc("OL29226517W", "Fourth Wing", readers=3788, ratings=132,
           isbn=("9780349436999", "1649377371", "9781649374080", "9781649374042"),
           language=("eng", "spa", "gre", "ger"), subject=("Fantasy", "Romantasy", "Dragons"),
           series=(EMPYREAN, "The Empyrean", "1")),
    ol_doc("OL34028551W", "Iron Flame", readers=1229, ratings=53, isbn=("9781649375858",),
           series=(EMPYREAN, "The Empyrean", "2"), subject=("Fantasy", "Romantasy", "Dragons")),
    ol_doc("OL41943074W", "Onyx Storm", readers=1123, ratings=41, year=2025,
           isbn=("9781649376947",), series=(EMPYREAN, "The Empyrean", "3"),
           subject=("Fiction, fantasy, romance", "Serie:The_Empyrean")),
    ol_doc("OL42434087W", "Empyrean Series, 3 Books Collection Set, Fourth Wing, Iron Flame, "
           "Onyx Storm, by Rebecca Yarros", year=2025, readers=53, subject=("book_set",)),
    ol_doc("OL27119539W", "Rebel - The Renegades #3", year=2017, readers=32,
           series=("OL331365L", "The Renegades", "3")),
    ol_doc("OL20853227W", "The Last Letter", year=2019, readers=197),
]  # fmt: skip
OL_NOISE = [
    ol_doc("OL42635816W", "Fourth Wing (The Empyrean Book 1)", None, readers=9),
    ol_doc("OL44081484W", "Fourth Wing", None, subtitle="The Official Coloring Book"),
    ol_doc("OL45106194W", "Fourth Wing (Special Edition)", isbn=("9780349446967",)),
]
OL_JUNK = [
    ol_doc("OL1000001W", "Untitled Empyrean", readers=70),
    ol_doc("OL1000002W", "The Empyrean 5", year=2026),
    ol_doc("OL1000003W", "Summary of Iron Flame by Rebecca Yarros"),
]
NOVELLA = ol_doc("OL1000015W", "The Edge of Basgiath", year=2024, readers=40,
                 series=(EMPYREAN, "The Empyrean", "1.5"))  # fmt: skip


class Providers:
    """Answers for Apple and Open Library. A test changes the lists or the failures."""

    def __init__(self) -> None:
        self.apple = [*APPLE_YARROS, *APPLE_OTHERS]
        self.openlibrary = [*OL_YARROS, *OL_NOISE]
        self.series = [OL_YARROS[2], OL_YARROS[0], NOVELLA, OL_YARROS[1]]
        self.author_docs = [*OL_YARROS, *OL_JUNK]
        self.charts: dict[int, list[dict[str, Any]]] = {}
        self.subjects: list[dict[str, Any]] = []
        self.trending: list[dict[str, Any]] = []
        self.failures: dict[str, Any] = {}
        self.requests: list[httpx.Request] = []

    def paths(self, host: str) -> list[str]:
        return [str(r.url.raw_path, "ascii") for r in self.requests if r.url.host == host]

    async def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        failure = self.failures.get(request.url.host)
        if isinstance(failure, asyncio.Event):
            await failure.wait()
        elif isinstance(failure, Exception):
            raise failure
        elif failure is not None:
            return failure
        found = (self._apple if "apple" in request.url.host else self._openlibrary)(request)
        return found if isinstance(found, httpx.Response) else httpx.Response(200, json=found)

    def _apple(self, request: httpx.Request) -> Any:
        path, params = request.url.path, request.url.params
        if "/toppaidebooks/" in path:
            genre = int(path.split("genre=")[1].split("/")[0])
            return {"feed": {"entry": [chart_entry(b) for b in self.charts.get(genre, [])]}}
        if "marketingtools" in request.url.host:
            return httpx.Response(503)
        if path == "/lookup" and "isbn" in params:
            wanted = params["isbn"].split(",")
            return {"results": [b for b in self._books() if any(i in str(b) for i in wanted)]}
        if path == "/lookup" and params.get("entity") == "ebook":
            artist = {"wrapperType": "artist", "artistId": YARROS, "artistName": "Rebecca Yarros"}
            mine = [b for b in self.apple if str(b["artistId"]) == params["id"]]
            return {"results": [artist, *mine]}
        if path == "/lookup":
            ids = params["id"].split(",")
            return {"results": [b for b in self._books() if str(b["trackId"]) in ids]}
        return {"results": self.apple}

    def _books(self) -> list[dict[str, Any]]:
        return [*self.apple, *(b for chart in self.charts.values() for b in chart)]

    def _openlibrary(self, request: httpx.Request) -> Any:
        path, params = request.url.path, request.url.params
        if path == "/trending/weekly.json":
            return {"works": self.trending}
        if path.startswith("/works/"):
            return {"key": path[:-5], "type": {"key": "/type/work"},
                    "description": {"type": "/type/text", "value": ENGLISH}}  # fmt: skip
        if path.startswith("/authors/"):
            return {"key": path[:-5], "name": "Rebecca Yarros", "photos": [],
                    "bio": {"type": "/type/text", "value": "Rebecca loves military heroes."}}  # fmt: skip
        query = params.get("q", "")
        if query.startswith("series_key:"):
            return {"docs": self.series}
        if query.startswith("author_key:"):
            return {"docs": self.author_docs}
        if query.startswith("subject"):
            return {"docs": self.subjects}
        if query.startswith("isbn:"):
            return {"docs": [d for d in self.openlibrary if query[5:] in d.get("isbn", [])]}
        return {"docs": self.openlibrary}


def chart_entry(book: dict[str, Any]) -> dict[str, Any]:
    """The RSS shape. It has one category and no rating."""
    art = book["artworkUrl100"].replace("100x100bb.jpg", "0x170bb.png")
    return {
        "im:name": {"label": book["trackName"]},
        "im:image": [{"label": art, "attributes": {"height": "170"}}],
        "summary": {"label": book["description"]},
        "id": {"attributes": {"im:id": str(book["trackId"])}},
        "im:artist": {
            "label": book["artistName"],
            "attributes": {
                "href": f"https://books.apple.com/ca/author/x/id{book['artistId']}?uo=2"
            },
        },
        "category": {"attributes": {"im:id": "1", "label": book["genres"][0]}},
        "im:releaseDate": {"label": f"{book['releaseDate'][:10]}T00:00:00-07:00"},
    }


# --------------------------------------------------------------------------- fixtures


class Clock:
    def __init__(self, now: float = NOW):
        self.now = now

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def db(tmp_path: Path) -> Database:
    path = tmp_path / "test.db"
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    conn.execute(
        "INSERT INTO users (id, name, kobo_token, opds_token, created_at) VALUES (1,'Ana','k','o',0)"
    )
    conn.commit()
    conn.close()
    return Database(path)


@pytest.fixture
def world():
    providers = Providers()
    with respx.mock(assert_all_called=False) as router:
        for host in ("itunes.apple.com", "rss.marketingtools.apple.com", "openlibrary.org"):
            router.route(host=host).mock(side_effect=providers.handle)
        router.route(host="standardebooks.org").respond(503)
        providers.router = router
        yield providers


def fast_limits(clock: Clock) -> dict[str, ProviderLimits]:
    names = ("apple", "openlibrary", "google", "hardcover", "standardebooks")
    return {
        name: ProviderLimits(TokenBucket(1e6, 1e6), CircuitBreaker(clock=clock)) for name in names
    }


@pytest.fixture
async def make_service(db: Database, clock: Clock, tmp_path: Path):
    made: list[tuple[MetadataService, httpx.AsyncClient]] = []

    def make(options: Options | None = None, **kwargs: Any) -> MetadataService:
        client = httpx.AsyncClient()
        kwargs = {
            "clock": clock,
            "limits": fast_limits(clock),
            "cover_dir": tmp_path / "c",
        } | kwargs
        service = MetadataService(db, options=options, client=client, **kwargs)
        made.append((service, client))
        return service

    yield make
    for service, client in made:
        await service.aclose()
        await client.aclose()


@pytest.fixture
def service(make_service, world) -> MetadataService:
    return make_service()


def titles(items: list[dict[str, Any]]) -> list[str]:
    return [i["title"] for i in items]


def by_title(items: list[dict[str, Any]], title: str) -> dict[str, Any]:
    return next(i for i in items if i["title"] == title)


def seed(db: Database, *records: Record, now: float = NOW) -> dict[str, str]:
    """Save records and return their work IDs by title."""
    with db.write() as conn:
        works = fuse(records)
        ids = discovery.save_works(conn, works, now)
    return {w.title: wid for w, wid in zip(works, ids, strict=True)}


def own(db: Database, wid: str, status: str | None = None, progress: float | None = None,
        *, item: int = 1, at: int = 1000, deleted: bool = False) -> None:  # fmt: skip
    """Put a book in the library, with an optional reading state from the Kobo."""
    sha, uuid = f"sha{item}", f"uuid{item}"
    with db.write() as conn:
        conn.execute("INSERT INTO artifacts (sha256, format, size_bytes, path, created_at)"
                     " VALUES (?,'kepub',1234,?,0)", (sha, sha))  # fmt: skip
        conn.execute(
            "INSERT INTO library_items (id, user_id, work_id, title, author, original_sha, kobo_sha,"
            " kobo_uuid, metadata_updated_at, created_at, deleted_at)"
            " VALUES (?,1,?,'t','a',?,?,?,0,0,?)",
            (item, wid, sha, sha, uuid, 1 if deleted else None),
        )
        if status:
            conn.execute(
                "INSERT INTO reading_states (user_id, kobo_uuid, status, progress, device_modified,"
                " device_modified_ms, updated_at) VALUES (1,?,?,?,'x',?,?)",
                (uuid, status, progress, at, at),
            )


def book(title: str, author: str = "Rebecca Yarros", **kwargs: Any) -> Record:
    provider = kwargs.pop("provider", "openlibrary")
    ident = kwargs.pop("ident", hashlib.md5(f"{title}{author}".encode()).hexdigest())
    link = kwargs.pop("series", None)
    if link:
        kwargs["series"] = [SeriesLink(link[0], key=link[0], position=link[1])]
    return Record(provider, ident, title, authors=[AuthorRef(author)], **kwargs)


def shelve(db: Database, key: str, ids: list[str], now: float = NOW) -> None:
    with db.write() as conn:
        conn.executemany(
            "INSERT INTO shelf_items VALUES (?,?,?,?)",
            [(key, i, wid, int(now * 1000)) for i, wid in enumerate(ids)],
        )


# --------------------------------------------------------------------------- keys and text


@pytest.mark.parametrize(
    ("title", "key"),
    [
        ("Fourth Wing", "fourth wing"),
        ("Fourth Wing (The Empyrean, #1)", "fourth wing"),
        ("Fourth Wing - Version française", "fourth wing"),
        ("Fourth Wing Special Edition", "fourth wing"),
        ("Fourth Wing, The Graphic Novel: Volume One", "fourth wing the graphic novel"),
        ("The Serpent & the Wings of Night", "serpent and the wings of night"),
        ("Les Misérables", "les miserables"),
        ("A Court of Mist and Fury", "court of mist and fury"),
        ("It", "it"),
        ("(500) Days", "days"),
        ("Четвертое крыло", "четвертое крыло"),
    ],
)
def test_title_key(title: str, key: str) -> None:
    assert title_key(title) == key


@pytest.mark.parametrize(
    ("name", "key"),
    [
        ("Rebecca Yarros", "yarros r"),
        ("Yarros, Rebecca", "yarros r"),
        ("J.R.R. Tolkien", "tolkien j"),
        ("Robert Downey, Jr.", "downey r"),
        ("Homer", "homer"),
        ("", ""),
    ],
)
def test_author_key(name: str, key: str) -> None:
    assert author_key(name) == key


def test_work_id_is_the_documented_hash() -> None:
    expected = "w_" + hashlib.sha256(b"fourth wing|yarros r").hexdigest()[:16]
    assert work_id("fourth wing", "yarros r") == expected
    assert fuse([book("Fourth Wing")])[0].id == expected


@pytest.mark.parametrize(
    ("value", "isbn"),
    [
        ("1649374046", "9781649374042"),
        ("1-64937-404-6", "9781649374042"),
        ("978-1-64937-404-2", "9781649374042"),
        ("080442957X", "9780804429573"),
        ("080442957x", "9780804429573"),
        ("1649374047", None),  # bad check digit
        ("9781649374043", None),
        ("9771649374042", None),
        ("fourth wing", None),
    ],
)
def test_isbn_normalization(value: str, isbn: str | None) -> None:
    assert to_isbn13(value) == isbn


def test_normalize_query() -> None:
    assert normalize_query("  Fourth   Wing  EPUB ") == "Fourth Wing"
    assert normalize_query("Ｆourth Wing kindle ebook") == "Fourth Wing"
    assert normalize_query("Kindle") == "Kindle"  # nothing else is left, so keep it


def test_description_keeps_only_safe_tags() -> None:
    dirty = (
        '<b onclick="x()">Bold</b> <a href="javascript:x">link</a><script>alert(1)</script>'
        "<img src=x onerror=alert(1)><i>open <p>text &amp; more &lt;script&gt;"
    )
    clean = sanitize_description(dirty)
    assert clean == "<b>Bold</b> link<i>open <p>text &amp; more &lt;script&gt;</p></i>"
    assert sanitize_description("One & two.\r\n\r\nThree.") == "<p>One &amp; two.</p><p>Three.</p>"
    assert sanitize_description("&lt;img src=x onerror=alert(1)&gt;") is not None
    assert "<img" not in sanitize_description("&lt;img src=x onerror=alert(1)&gt; a <b>b</b>")
    assert "<img" not in sanitize_description("&lt;img src=x&gt;")
    assert sanitize_description("  ") is None


def test_detect_language() -> None:
    assert detect_language(ENGLISH) == "en"
    assert detect_language(FRENCH) == "fr"
    assert detect_language(HUNGARIAN) == "hu"
    assert detect_language("Четвертое крыло") == "ru"
    assert detect_language("Too short") is None


# --------------------------------------------------------------------------- fusion


async def test_fourth_wing_is_one_novel(service: MetadataService) -> None:
    result = await service.search(1, "Fourth Wing")
    items = result["items"]
    novels = [
        i for i in items
        if i["title"] == "Fourth Wing" and i["authors"][0]["name"] == "Rebecca Yarros"
    ]  # fmt: skip
    assert items[0] in novels
    novel = items[0]
    assert novel["kind"] == "book"
    assert novel["year"] == 2023
    assert novel["rating"] == {"value": 4.5, "count": 1785, "source": "apple"}
    assert novel["series"]["name"] == "The Empyrean"
    assert novel["series"]["position"] == "1"

    graphic = by_title(items, "Fourth Wing, The Graphic Novel: Volume One")
    french = by_title(items, "Fourth Wing - Version française")
    assert graphic["kind"] == "graphic"
    assert len({novel["id"], graphic["id"], french["id"]}) == 3
    # Special and foreign editions with the same title do not add a second English novel.
    detail = await service.work(1, novel["id"])
    assert detail["language"] == "en"
    assert "9781649374042" in detail["isbn13"]
    assert len(novels) == 1
    others = [i for i in items if i["title"].startswith("Fourth") and i["kind"] == "book"]
    others = [i for i in others if i["authors"][0]["name"] == "Rebecca Yarros" and i != novel]
    assert {(await service.work(1, i["id"]))["language"] for i in others} == {"fr", "hu"}

    assert result["partial"] is False
    companions = [i for i in items if i["kind"] == "companion"]
    assert {"Summary Of Fourth Wing"} <= set(titles(companions))
    # They are not hidden, but they come after every real book by the author.
    assert items.index(companions[0]) > items.index(by_title(items, "Onyx Storm"))


def test_never_merge_across_kinds_volumes_or_languages() -> None:
    works = fuse(
        [
            book("Dune", "Frank Herbert", provider="apple", ident="1", isbn13=["9780441013593"]),
            book("Dune", "Frank Herbert", ident="2", isbn13=["9780441013593"]),
            book("Dune: The Graphic Novel", "Frank Herbert", isbn13=["9780441013593"]),
            book("Dune", "Frank Herbert", ident="3", language="fr", isbn13=["9780441013593"]),
            book("Dune Box Set", "Frank Herbert"),
            book("Summary of Dune by Frank Herbert", "Frank Herbert"),
            book("Saga: Volume 1", "Brian K. Vaughan"),
            book("Saga: Volume 2", "Brian K. Vaughan"),
            book("The Perfect Run", "Maxime J. Durand"),
            book("The Perfect Run 2", "Maxime J. Durand"),
            book("Mistborn: The Final Empire", "Brandon Sanderson"),
            book("Mistborn: The Well of Ascension", "Brandon Sanderson"),
        ]
    )
    assert len(works) == 11
    assert len({w.id for w in works}) == 11
    merged = next(w for w in works if len(w.records) == 2)
    assert {r.provider for r in merged.records} == {"apple", "openlibrary"}


def test_merge_rules_and_field_preference() -> None:
    apple = book("Whistler", "Ann Patchett", provider="apple", ident="1", description="From Apple",
                 cover_url="https://is1-ssl.mzstatic.com/a/1200x1200bb.jpg", release_date="2026-06-02",
                 rating=4.0, rating_count=3)  # fmt: skip
    library = book("Whistler: A Novel", "Patchett, Ann", description="From Open Library",
                   first_published=2025, cover_url="https://covers.openlibrary.org/b/id/1-L.jpg",
                   rating=4.4, rating_count=90)  # fmt: skip
    google = book("Whistlers", "Ann Patchett", provider="google", isbn13=["9780063511651"])
    apple.isbn13 = ["9780063511651"]
    (work,) = fuse([library, google, apple])
    assert work.description == "<p>From Apple</p>"
    assert "mzstatic" in work.cover_url
    assert (work.rating, work.rating_count, work.rating_source) == (4.4, 90, "openlibrary")
    assert work.first_published == 2025
    assert work.release_date == "2026-06-02"


def test_ranking_puts_summaries_and_box_sets_last_unless_asked() -> None:
    works = fuse(
        [
            book("Summary of Iron Flame", "Quick Read", rank=0, rating_count=900, rating=5.0),
            book("Iron Flame Box Set", rank=1),
            book("Iron Flame", rank=8, rating_count=10, rating=4.0),
        ]
    )
    assert rank_works(works, "iron flame")[0].title == "Iron Flame"
    assert rank_works(works, "iron flame box set")[0].title == "Iron Flame Box Set"


# --------------------------------------------------------------------------- series


@pytest.mark.parametrize(
    ("title", "name", "position", "clean"),
    [
        ("Iron Flame (The Empyrean, #2)", "The Empyrean", "2", "Iron Flame"),
        ("Fourth Wing (The Empyrean Book 1)", "The Empyrean", "1", "Fourth Wing"),
        ("Rebel - The Renegades #3", "The Renegades", "3", "Rebel"),
        ("The Assassin's Blade (Throne of Glass, #0.5)", "Throne of Glass", "0.5",
         "The Assassin's Blade"),
        ("Iron Flame: Book Two of The Empyrean", "The Empyrean", "2", "Iron Flame"),
        ("Forever Night (A Selena Raven Thriller—Book Nine)", "A Selena Raven Thriller", "9", "Forever Night"),
        ("Solitary Man (The Smith Brothers #3)", "The Smith Brothers", "3", "Solitary Man"),
    ],
)  # fmt: skip
def test_infer_series(title: str, name: str, position: str, clean: str) -> None:
    link = infer_series(title)
    assert (link.name, link.position, link.confidence) == (name, position, "inferred")
    assert strip_series(title) == clean


@pytest.mark.parametrize(
    "title",
    ["Fourth Wing", "Catch-22", "The Empyrean Books 1-3 (The Empyrean #1-3)", "The Book of Azrael",
     "Station Eleven (A Novel)", "Book Lovers"],
)  # fmt: skip
def test_no_series_is_invented(title: str) -> None:
    assert infer_series(title) is None


def test_positions_sort_as_decimals_and_stay_strings() -> None:
    values = ["10", None, "2", "1.5", "1", "3"]
    assert sorted(values, key=position_order) == ["1", "1.5", "2", "3", "10", None]
    assert [format_position(v) for v in (1.0, 1.5, "2.0", 10, 0, "1-3", None)] == [
        "1", "1.5", "2", "10", "0", None, None,
    ]  # fmt: skip


def test_misaligned_open_library_arrays_give_no_position() -> None:
    doc = {"series_key": ["OL1L", "OL2L"], "series_name": ["A", "B"], "series_position": ["2"]}
    assert [(s.key, s.position) for s in openlibrary_series(doc)] == [
        ("OL1L", None),
        ("OL2L", None),
    ]


async def test_empyrean_series_page_is_in_reading_order(service: MetadataService, db) -> None:
    novel = (await service.search(1, "Fourth Wing"))["items"][0]
    page = await service.series(1, novel["series"]["id"])
    assert page["name"] == "The Empyrean"
    order = [(i["series"]["position"], i["title"]) for i in page["items"]]
    assert order == [
        ("1", "Fourth Wing"),
        ("1.5", "The Edge of Basgiath"),
        ("2", "Iron Flame"),
        ("3", "Onyx Storm"),
    ]
    assert page["items"][0]["series"]["total"] == 3  # novellas do not count
    assert (page["owned"], page["next_unread_id"]) == (0, page["items"][0]["id"])

    own(db, page["items"][0]["id"], "Finished")
    page = await service.series(1, page["id"])
    assert (page["owned"], page["next_unread_id"]) == (1, page["items"][1]["id"])
    assert page["items"][0]["library"]["reading"]["status"] == "Finished"


# --------------------------------------------------------------------------- author page


async def test_author_page(service: MetadataService) -> None:
    novel = (await service.search(1, "Fourth Wing"))["items"][0]
    page = await service.author(1, novel["authors"][0]["id"])
    assert page["name"] == "Rebecca Yarros"
    assert page["bio"] == "Rebecca loves military heroes."
    assert page["photo_url"] is None

    groups = {g["series"]["name"]: g["items"] for g in page["series"]}
    assert [i["series"]["position"] for i in groups["The Empyrean"]] == ["1", "2", "3"]
    assert titles(groups["The Renegades"]) == ["Rebel"]
    assert list(groups) == ["The Empyrean", "The Renegades"]  # newest first
    assert titles(page["standalone"]) == ["The Last Letter"]

    others = titles(page["collections"])
    assert "Fourth Wing - Version française" in others
    assert "Variation" in others  # a French edition with an English title
    assert any("3 Books Collection Set" in t for t in others)
    everything = [
        *others,
        *titles(page["standalone"]),
        *(t for g in groups.values() for t in titles(g)),
    ]
    assert not any("Untitled" in t or "Summary" in t or t == "The Empyrean 5" for t in everything)
    assert await service.author(1, "a_missing") is None


# --------------------------------------------------------------------------- search


async def test_isbn10_uses_exact_lookup(service: MetadataService, world: Providers) -> None:
    for query in ("1649374046", "978-1-64937-404-2"):
        result = await service.search(1, query)
        assert titles(result["items"]) == ["Fourth Wing"]
    assert any(p.startswith("/lookup?isbn=9781649374042") for p in world.paths("itunes.apple.com"))
    assert any("isbn%3A9781649374042" in p for p in world.paths("openlibrary.org"))
    assert not any(p.startswith("/search?") for p in world.paths("itunes.apple.com"))


async def test_open_library_request_has_the_exact_fields(service, world: Providers) -> None:
    await service.search(1, "Fourth Wing")
    request = next(r for r in world.requests if r.url.host == "openlibrary.org")
    assert request.url.params["fields"] == (
        "key,title,subtitle,author_name,author_key,first_publish_year,isbn,cover_i,language,subject,"
        "series_key,series_name,series_position,ratings_average,ratings_count,readinglog_count,"
        "edition_count"
    )
    timeout = request.extensions["timeout"]
    assert (timeout["connect"], timeout["read"]) == (2.0, 6.0)


async def test_late_provider_gives_a_partial_answer_then_completes(make_service, world) -> None:
    service = make_service(search_budget=0.1)
    slow = world.failures["openlibrary.org"] = asyncio.Event()
    first = await service.search(1, "Fourth Wing")
    assert first["partial"] is True
    assert first["items"][0]["title"] == "Fourth Wing"
    assert first["items"][0]["series"] is None  # Open Library has not answered yet

    slow.set()
    await service.join()
    calls = len(world.requests)
    second = await service.search(1, "Fourth Wing")
    assert second["partial"] is False
    assert second["items"][0]["id"] == first["items"][0]["id"]
    assert second["items"][0]["series"]["position"] == "1"
    assert len(world.requests) == calls  # from the cache


async def test_provider_failures_do_not_break_search(make_service, world: Providers) -> None:
    google = world.router.route(host="www.googleapis.com").respond(
        429,
        json={"error": {"code": 429, "message": "Quota exceeded", "status": "RESOURCE_EXHAUSTED"}},
    )
    world.failures["openlibrary.org"] = httpx.ConnectTimeout("timeout")
    service = make_service(Options(google_books_key="secret-key"))
    result = await service.search(1, "Fourth Wing")
    assert result["items"][0]["title"] == "Fourth Wing"
    assert result["partial"] is False
    assert google.called
    sent = google.calls.last.request
    assert sent.headers["X-Goog-Api-Key"] == "secret-key"
    assert "secret-key" not in str(sent.url)


async def test_all_sources_down(make_service, world: Providers, clock: Clock) -> None:
    service = make_service()
    await service.search(1, "Fourth Wing")
    world.failures = {
        "openlibrary.org": httpx.Response(
            200, json={"detail": "Search is temporarily unavailable."}
        ),
        "itunes.apple.com": httpx.Response(503),
    }
    # The local catalogue still answers, so this is not an error.
    local = await service.search(1, "wing yarros fourth")
    assert local["items"][0]["title"] == "Fourth Wing"
    found = await service.search(1, "fourth win")
    assert found["items"][0]["title"] == "Fourth Wing"
    from app.metadata import SearchUnavailable

    with pytest.raises(SearchUnavailable):
        await service.search(1, "zzzz qqqq")


async def test_optional_providers_are_off_without_keys(service, world: Providers) -> None:
    await service.search(1, "Fourth Wing")
    assert {r.url.host for r in world.requests} == {"itunes.apple.com", "openlibrary.org"}
    states = {p["name"]: p["state"] for p in service.health()}
    assert states["google"] == states["hardcover"] == "off"


async def test_google_and_hardcover_answers_are_used(make_service, world: Providers) -> None:
    world.apple, world.openlibrary = [], []
    world.router.route(host="www.googleapis.com").respond(
        json={"totalItems": 1, "items": [{"id": "g1", "volumeInfo": {
            "title": "Fourth Wing", "authors": ["Rebecca Yarros"], "publishedDate": "2023-05-02",
            "description": ENGLISH, "language": "en", "averageRating": 4.0, "ratingsCount": 7,
            "industryIdentifiers": [{"type": "ISBN_10", "identifier": "1649374046"}],
            "imageLinks": {"thumbnail": "http://books.google.com/books/content?id=g1&edge=curl"}}}]}
    )  # fmt: skip
    hardcover = world.router.route(host="api.hardcover.app").respond(
        json={"data": {"search": {"results": {"hits": [{"document": {
            "id": "42", "title": "Fourth Wing", "author_names": ["Rebecca Yarros"],
            "isbns": ["9781649374042"], "release_year": 2023, "rating": 4.6, "ratings_count": 5000,
            "featured_series": {"position": 1, "series": {"id": 9, "name": "The Empyrean"}},
            "image": {"url": "https://assets.hardcover.app/x.jpg"}}}]}}}}
    )  # fmt: skip
    service = make_service(Options(google_books_key="k", hardcover_token="Bearer tok"))
    (item,) = (await service.search(1, "Fourth Wing"))["items"]
    assert item["series"]["name"] == "The Empyrean"
    assert item["series"]["position"] == "1"
    assert item["rating"]["source"] == "hardcover"
    assert hardcover.calls.last.request.headers["Authorization"] == "Bearer tok"
    detail = await service.work(1, item["id"])
    assert detail["isbn13"] == ["9781649374042"]


async def test_spelling_correction(service: MetadataService) -> None:
    result = await service.search(1, "rebeca yaros")
    assert result["corrected_query"] == "Rebecca Yarros"
    assert result["authors"][0]["name"] == "Rebecca Yarros"
    assert result["authors"][0]["book_count"] >= 5
    exact = await service.search(1, "rebeca yaros", exact=True)
    assert exact["corrected_query"] is None
    for typing in ("fourth wi", "yarros", "Fourth Wing", "iron"):
        assert (await service.search(1, typing))["corrected_query"] is None


async def test_search_types_and_paging(service: MetadataService, world: Providers) -> None:
    author = await service.search(1, "yarros", "author")
    assert {i["authors"][0]["name"] for i in author["items"][:5]} == {"Rebecca Yarros"}
    series = await service.search(1, "the empyrean", "series")
    assert {i["title"] for i in series["items"][:3]} == {"Fourth Wing", "Iron Flame", "Onyx Storm"}
    assert series["series"][0]["name"] == "The Empyrean"
    assert any("attribute=authorTerm" in p for p in world.paths("itunes.apple.com"))
    assert any("series_name" in p for p in world.paths("openlibrary.org"))

    world.apple = [ebook(900 + n, f"Wing Number {n + 1}", ratings=100 - n) for n in range(30)]
    world.openlibrary = []
    first = await service.search(1, "wing number")
    second = await service.search(1, "wing number", offset=first["next_cursor"])
    assert (len(first["items"]), len(second["items"])) == (20, 10)
    assert second["next_cursor"] is None
    assert not {i["id"] for i in first["items"]} & {i["id"] for i in second["items"]}
    assert (await service.search(1, "a"))["items"] == []


# --------------------------------------------------------------------------- catalogue


def test_partial_data_does_not_replace_better_data(db: Database) -> None:
    apple = book("Fourth Wing", provider="apple", ident="1", description=ENGLISH, rating=4.5,
                 rating_count=1785, genres=["Fantasy"], release_date="2023-05-02",
                 cover_url="https://is1-ssl.mzstatic.com/a/1200x1200bb.jpg")  # fmt: skip
    ids = seed(db, apple)
    again = seed(db, book("Fourth Wing", ident="OL1W", rating=4.3, rating_count=132,
                          description="Short.", series=("The Empyrean", "1"),
                          cover_url="https://covers.openlibrary.org/b/id/1-L.jpg"))  # fmt: skip
    assert ids == again
    with db.read() as conn:
        row = conn.execute("SELECT * FROM works").fetchone()
        assert row["rating_count"] == 1785
        assert "mzstatic" in row["cover_url"]
        assert "Scribe Quadrant" in row["description"]
        assert conn.execute("SELECT position FROM work_series").fetchone()[0] == 1.0


def test_later_merge_keeps_old_links_and_the_library(db: Database) -> None:
    first = seed(db, book("Whistlers", "Ann Patchett", provider="apple", ident="1"))["Whistlers"]
    second = seed(db, book("Whistler", "A. Patchett Jones", ident="OL1W"))["Whistler"]
    assert first != second
    own(db, first)
    shelve(db, "trending", [first, second])
    with db.write() as conn:
        recommend.set_feedback(conn, 1, first, "like", NOW)
        # A later answer proves that both records are one book.
        both = [
            book("Whistler", "Ann Patchett", provider="apple", ident="1", isbn13=["9780063511651"]),
            book("Whistler", "Ann Patchett", ident="OL1W", isbn13=["9780063511651"]),
        ]
        (survivor,) = discovery.save_works(conn, fuse(both), NOW)
        assert conn.execute("SELECT COUNT(*) FROM works").fetchone()[0] == 1
        for old in {first, second, survivor}:
            assert discovery.resolve_work(conn, old) == survivor
        assert conn.execute("SELECT work_id FROM library_items").fetchone()[0] == survivor
        assert conn.execute("SELECT work_id FROM work_feedback").fetchone()[0] == survivor
        assert discovery.shelf_ids(conn, "trending", NOW)[0] == [survivor]
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_two_owned_books_are_never_merged(db: Database) -> None:
    ids = seed(db, book("One Book", "A Writer"), book("Other Book", "B Writer"))
    own(db, ids["One Book"], item=1)
    own(db, ids["Other Book"], item=2)
    with db.write() as conn:
        assert discovery.merge_works(conn, ids["One Book"], ids["Other Book"]) is False
        assert conn.execute("SELECT COUNT(*) FROM works").fetchone()[0] == 2


def test_same_keys_but_different_books_get_stable_ids(db: Database) -> None:
    one = book("Mistborn: The Final Empire", "Brandon Sanderson", ident="OL1W")
    two = book("Mistborn: The Well of Ascension", "Brandon Sanderson", ident="OL2W")
    first, second = seed(db, one), seed(db, two)
    assert set(first.values()).isdisjoint(second.values())
    assert seed(db, two) == second
    assert seed(db, one) == first


async def test_work_detail(service: MetadataService, db: Database) -> None:
    novel = (await service.search(1, "Fourth Wing"))["items"][0]
    await service.set_feedback(1, novel["id"], "like")
    detail = await service.work(1, novel["id"])
    assert (
        detail["description_html"].startswith("Twenty-year-old")
        or "<p>" in detail["description_html"]
    )
    assert [b["series"]["position"] for b in detail["series_books"]] == ["1", "1.5", "2", "3"]
    more = titles(detail["more_by_author"])
    assert "The Last Letter" in more
    assert not {"Fourth Wing", "Iron Flame", "Variation"} & set(more)
    assert detail["feedback"] == "like"
    assert detail["release_date"] == "2023-05-02"
    assert await service.work(1, "w_missing") is None


async def test_work_detail_survives_an_outage(service, world: Providers, db: Database) -> None:
    wid = seed(db, book("Fourth Wing", ident="OL29226517W"))["Fourth Wing"]
    world.failures = {
        "openlibrary.org": httpx.ReadTimeout("slow"), "itunes.apple.com": httpx.Response(500)
    }  # fmt: skip
    detail = await service.work(1, wid)
    assert detail["title"] == "Fourth Wing"
    assert detail["description_html"] is None


async def test_cards_show_library_and_newest_job(service, db: Database) -> None:
    wid = seed(db, book("Fourth Wing"))["Fourth Wing"]
    own(db, wid, "Reading", 42)
    with db.write() as conn:
        for number, state in enumerate(("CANCELLED", "FAILED")):
            conn.execute(
                "INSERT INTO jobs (id, user_id, work_id, origin, state, reason_code, reason,"
                " state_changed_at, created_at, updated_at) VALUES (?,1,?,'request',?,?,?,1,?,1)",
                (f"j{number}", wid, state, "NO_COPIES", "No EPUB found.", number),
            )
    card = (await service.cards(1, [wid]))[wid]
    assert card["library"]["on_kobo"] is True
    assert card["library"]["kobo_status"] == "waiting"
    assert card["library"]["reading"]["progress"] == 42
    assert (card["job"]["id"], card["job"]["actions"]) == ("j1", ["retry", "upload"])
    assert (await service.cards(2, [wid]))[wid]["library"] is None  # another person


# --------------------------------------------------------------------------- shelves


def many(prefix: str, start: int, count: int = 14, **kwargs: Any) -> list[dict[str, Any]]:
    return [
        ebook(start + n, f"{prefix} {chr(65 + n) * 3}", f"Writer {prefix} {chr(65 + n)}",
              artist_id=start + n, ratings=500 - n, **kwargs)
        for n in range(count)
    ]  # fmt: skip


async def test_shelves(service: MetadataService, world: Providers, db: Database) -> None:
    shared = ebook(1, "Shared Hit", "Star Writer", artist_id=1, ratings=9000,
                   genres=("Romance", "Fantasy", "Paranormal Romance"))  # fmt: skip
    erotica = ebook(2, "Report For Booty", "X", artist_id=2, genres=("Erotic Romance", "Romance"))
    future = ebook(3, "Not Out Yet", "Y", artist_id=3, released="2027-05-12")
    fake = ebook(5, "Peculiar Stars", "R\u0435b\u0435cca Y\u0430rros", artist_id=5)
    foreign = ebook(4, "Le Feu", "Z", artist_id=4, description=FRENCH)
    fresh = many("Fresh", 700, 3, released="2026-12-01", genres=("Fiction & Literature",))
    world.charts = {
        9031: [shared, *fresh, *many("Quiet", 100, genres=("Literary Fiction",))],
        10044: [shared, *many("Dragon", 200, genres=("Epic Fantasy",))],
        10058: [shared, *many("Fae", 300, genres=("Paranormal Romance", "Fantasy", "Romance"))],
        9003: [shared, erotica, future, foreign, fake, *many("Kiss", 400, genres=("Romance",))],
    }
    world.trending = [ol_doc("OL17930368W", "Atomic Habits", "James Clear", readers=68834)]
    world.subjects = [OL_YARROS[0]]
    for key in ("trending", "romantasy", "romance", "new-releases", "free-classics"):
        assert await service.discovery.refresh(key) > 0

    calls = len(world.requests)
    home = await service.home(1)
    assert len(world.requests) == calls  # pages read only from SQLite
    shelves = {s["key"]: s for s in home["shelves"]}
    assert list(shelves) == ["trending", "romantasy", "romance", "new-releases", "free-classics"]
    assert titles(shelves["trending"]["items"])[:2] == ["Atomic Habits", "Shared Hit"]
    assert "Fourth Wing" in titles(shelves["romantasy"]["items"])
    assert not any(t.startswith("Dragon") for t in titles(shelves["romantasy"]["items"]))
    first_three = Counter(
        i["id"] for k in ("trending", "romantasy", "romance") for i in shelves[k]["items"]
    )
    assert max(first_three.values()) == 1
    romance = titles((await service.shelf(1, "romance"))["items"])
    assert "Shared Hit" in romance  # the full shelf still has it
    assert not {"Report For Booty", "Not Out Yet", "Le Feu", "Peculiar Stars"} & set(romance)
    assert titles(shelves["new-releases"]["items"]) == titles(fresh_cards(fresh))
    assert all(i["instant"] for i in shelves["free-classics"]["items"])
    assert shelves["trending"]["updated_at"] == discovery.iso(NOW * 1000)

    chips = {c["key"]: c for c in home["chips"]}
    assert set(chips) == {"romantasy", "romance"}  # only those with 12 books or more
    assert chips["romantasy"]["title"] == "Romantasy"
    assert chips["romantasy"]["kind"] == "genre"
    assert home["hero"]["kind"] == "spotlight"
    assert home["hero"]["work"]["title"] == "Shared Hit"  # it has a synopsis
    assert home["hero"]["blurb"].endswith("Navarre.")


def fresh_cards(books: list[dict[str, Any]]) -> list[dict[str, str]]:
    return [{"title": b["trackName"]} for b in books]


async def test_shelf_refresh_keeps_old_data_on_failure(service, world, clock, db) -> None:
    world.charts = {9003: many("Kiss", 400), 10057: many("Love", 500), 10059: many("Lord", 600)}
    assert await service.discovery.refresh("romance") == 42
    clock.now += 7 * 3600
    world.failures["itunes.apple.com"] = httpx.Response(503)
    # Inside 30 days the stale charts still answer.
    assert await service.discovery.refresh("romance") == 42
    await service.join()
    with db.write() as conn:
        conn.execute("DELETE FROM http_cache")
    with pytest.raises(ProviderUnavailable):
        await service.discovery.refresh("romance")
    assert len((await service.shelf(1, "romance"))["items"]) == 20
    clock.now += 31 * 86400
    assert (await service.shelf(1, "romance"))["items"] == []


async def test_scheduler_picks_missing_then_oldest(service, db, clock) -> None:
    wid = seed(db, book("Fourth Wing"))["Fourth Wing"]
    due = service.discovery._next_due
    assert await due() == "trending"
    for age, key in enumerate(discovery.SHELVES):
        shelve(db, key, [wid], NOW - age * 60)
    assert await due() is None
    clock.now += 6 * 3600
    assert await due() == list(discovery.SHELVES)[-1]
    service.discovery._retry_at[list(discovery.SHELVES)[-1]] = clock.now + 900
    assert await due() == list(discovery.SHELVES)[-2]


async def test_fill_covers_uses_one_call_for_many_books(service, world, db) -> None:
    ids = seed(
        db,
        book("Fourth Wing", ident="OL29226517W", isbn13=["9781649374080"]),
        book("Iron Flame", ident="OL34028551W", isbn13=["9781649375858"]),
    )
    shelve(db, "trending", list(ids.values()))
    await service.discovery.fill_covers()
    assert len(world.requests) == 1
    with db.read() as conn:
        rows = conn.execute("SELECT id, cover_url, description FROM works").fetchall()
    assert {r["id"] for r in rows} == set(ids.values())
    assert all("mzstatic" in r["cover_url"] and r["description"] for r in rows)


def test_standard_ebooks_feed_and_gutenberg_index(db: Database) -> None:
    feed = b"""<?xml version="1.0" encoding="utf-8"?>
    <feed xmlns="http://www.w3.org/2005/Atom"><title>Standard Ebooks</title><entry>
      <id>https://standardebooks.org/ebooks/j-j-connington/nemesis-at-raynham-parva</id>
      <title>Nemesis at Raynham Parva</title><author><name>J. J. Connington</name></author>
      <summary type="text">A retired chief constable investigates.</summary>
      <category scheme="https://standardebooks.org/vocab/subjects" term="Mystery"/>
    </entry></feed>"""
    (record,) = discovery.parse_standard_ebooks(feed)
    assert (record.title, record.genres) == ("Nemesis at Raynham Parva", ["Mystery"])
    with db.write() as conn:
        assert discovery._known_classics(conn) is None
        conn.executemany(
            "INSERT INTO gutenberg_fts (gid, title, authors, language) VALUES (?,?,?,'en')",
            [("1342", "Pride and Prejudice", "Austen"), ("84", "A Different Book", "X")],
        )
        assert discovery._known_classics(conn) == {1342}


# --------------------------------------------------------------------------- recommendations


def empyrean(db: Database) -> dict[str, str]:
    common = {"subjects": ["Fantasy", "Dragons", "Romantasy"], "rating_count": 50, "rating": 4.0}
    return seed(
        db,
        *(
            book(title, series=("The Empyrean", position), first_published=2023, **common)
            for title, position in (
                ("Fourth Wing", "1"), ("The Edge of Basgiath", "1.5"), ("Iron Flame", "2"),
                ("Onyx Storm", "3"),
            )
        ),
        book("Book Four", series=("The Empyrean", "4"), release_date="2027-05-12", **common),
    )  # fmt: skip


async def test_next_in_series(service: MetadataService, db: Database, clock: Clock) -> None:
    ids = empyrean(db)
    assert (await service.shelf(1, "next-in-series"))["items"] == []
    own(db, ids["Fourth Wing"], "Finished", item=1)
    (item,) = (await service.shelf(1, "next-in-series"))["items"]
    assert (item["title"], item["reason"]) == ("The Edge of Basgiath", "Next after Fourth Wing")

    hero = (await service.home(1))["hero"]
    assert (hero["kind"], hero["title"]) == ("continue_series", "Continue your series")
    assert hero["work"]["id"] == ids["The Edge of Basgiath"]

    own(db, ids["Iron Flame"], "Reading", 43, item=2)
    assert titles((await service.shelf(1, "next-in-series"))["items"]) == ["The Edge of Basgiath"]
    with db.write() as conn:
        conn.execute("UPDATE reading_states SET progress=71 WHERE kobo_uuid='uuid2'")
    hero = (await service.home(1))["hero"]
    assert (hero["kind"], hero["work"]["title"]) == ("next_in_series", "Onyx Storm")

    # "Not now" hides it for 30 days.
    await service.set_feedback(1, ids["Onyx Storm"], "dismiss")
    assert (await service.shelf(1, "next-in-series"))["items"] == []
    clock.now += 31 * 86400
    assert titles((await service.shelf(1, "next-in-series"))["items"]) == ["Onyx Storm"]

    # Book 4 is not out, so there is nothing after book 3.
    own(db, ids["Onyx Storm"], "Finished", item=3)
    assert (await service.shelf(1, "next-in-series"))["items"] == []


async def test_for_you(service: MetadataService, db: Database) -> None:
    ids = empyrean(db)
    fantasy = {"subjects": ["Fantasy", "Dragons"], "rating_count": 40, "rating": 4.0}
    more = seed(
        db,
        book("Dragon School", "Ana Other", first_published=2025, **fantasy),
        book("Old Dragons", "Bo Other", first_published=1950, **fantasy),
        book("The Last Letter", first_published=2019, subjects=["Military romance"]),
        book("Atomic Habits", "James Clear", subjects=["Habit"], rating=4.0, rating_count=40000),
        book("Dragones", "Eva Otra", language="es", **fantasy),
        book("Dragon Box Set", "Cy Other", **fantasy),
    )
    shelve(db, "trending", [more["Atomic Habits"]])
    # With no history, the shelf is the trending list, and home does not show it twice.
    assert titles((await service.shelf(1, "for-you"))["items"]) == ["Atomic Habits"]
    assert [s["key"] for s in (await service.home(1))["shelves"]] == ["trending"]

    own(db, ids["Fourth Wing"], "Finished")
    items = (await service.shelf(1, "for-you"))["items"]
    reasons = {i["title"]: i["reason"] for i in items}
    assert reasons["Dragon School"] == "Because you read Fourth Wing"
    assert reasons["The Last Letter"] == "More by Rebecca Yarros"
    assert titles(items).index("Dragon School") < titles(items).index("Old Dragons")
    assert not {"Fourth Wing", "Atomic Habits", "Dragones", "Dragon Box Set"} & set(reasons)
    assert len([i for i in items if i["authors"][0]["name"] == "Rebecca Yarros"]) <= 3

    await service.set_feedback(1, more["Dragon School"], "dismiss")
    assert "Dragon School" not in titles((await service.shelf(1, "for-you"))["items"])
    await service.set_feedback(1, more["Dragon School"], None)
    assert "Dragon School" in titles((await service.shelf(1, "for-you"))["items"])

    similar = titles((await service.similar(1, ids["Fourth Wing"]))["items"])
    assert "Dragon School" in similar
    assert "Fourth Wing" not in similar


async def test_likes_count_without_any_reading(service: MetadataService, db: Database) -> None:
    ids = seed(
        db,
        book("Legends & Lattes", "Travis Baldree", subjects=["Cozy fantasy", "Orcs"]),
        book("Nine Goblins", "T. Kingfisher", subjects=["Cozy fantasy", "Goblins"]),
    )
    await service.set_feedback(1, ids["Legends & Lattes"], "like")
    (item,) = (await service.shelf(1, "for-you"))["items"]
    assert (item["title"], item["reason"]) == ("Nine Goblins", "Because you liked Legends & Lattes")


# --------------------------------------------------------------------------- http cache


POLICY = CachePolicy(fresh=100, stale=1000)
URL = "https://api.example/data"


@pytest.fixture
async def cached(db: Database, clock: Clock):
    async with httpx.AsyncClient() as client:
        limits = {"p": ProviderLimits(TokenBucket(1e6, 1e6), CircuitBreaker(clock=clock))}
        http = CachedHttp(db, client, limits, clock=clock)
        yield http
        await http.tasks.close()


@respx.mock
async def test_stale_while_revalidate(cached: CachedHttp, clock: Clock) -> None:
    route = respx.get(URL).mock(
        side_effect=[httpx.Response(200, json={"n": n}) for n in (1, 2)] + [httpx.Response(500)] * 2
    )
    assert (await cached.get("p", URL, policy=POLICY)).json() == {"n": 1}
    assert (await cached.get("p", URL, policy=POLICY)).json() == {"n": 1}
    assert route.call_count == 1
    clock.now += 101
    old = await cached.get("p", URL, policy=POLICY)
    assert (old.json(), old.stale) == ({"n": 1}, True)
    await cached.tasks.join()
    assert (await cached.get("p", URL, policy=POLICY)).json() == {"n": 2}
    clock.now += 101  # the refresh fails, and the stale copy still answers
    assert (await cached.get("p", URL, policy=POLICY)).json() == {"n": 2}
    await cached.tasks.join()
    clock.now += 1000
    with pytest.raises(ProviderUnavailable):
        await cached.get("p", URL, policy=POLICY)


@respx.mock
async def test_one_call_for_identical_requests(cached: CachedHttp) -> None:
    arrived, release = asyncio.Event(), asyncio.Event()

    async def slow(_: httpx.Request) -> httpx.Response:
        arrived.set()
        await release.wait()
        return httpx.Response(200, json={"ok": 1})

    route = respx.get(URL).mock(side_effect=slow)
    waiting = [asyncio.create_task(cached.get("p", URL, policy=POLICY)) for _ in range(10)]
    await arrived.wait()
    waiting[0].cancel()  # one caller leaves; the others still get the answer
    release.set()
    results = await asyncio.gather(*waiting, return_exceptions=True)
    assert isinstance(results[0], asyncio.CancelledError)
    assert [r.json() for r in results[1:]] == [{"ok": 1}] * 9
    assert route.call_count == 1


@respx.mock
async def test_circuit_breaker(cached: CachedHttp, clock: Clock) -> None:
    route = respx.get(URL).respond(500)
    for _ in range(8):
        with pytest.raises(ProviderUnavailable):
            await cached.get("p", URL, policy=POLICY)
    assert route.call_count == 5
    clock.now += 301
    with pytest.raises(ProviderUnavailable):  # one trial call, and it fails
        await cached.get("p", URL, policy=POLICY)
    with pytest.raises(ProviderUnavailable):
        await cached.get("p", URL, policy=POLICY)
    assert route.call_count == 6
    clock.now += 301
    route.respond(200, json={})
    assert (await cached.get("p", URL, policy=POLICY)).found
    assert cached.limits["p"].breaker.failures == 0


@respx.mock
async def test_retry_after(cached: CachedHttp, clock: Clock) -> None:
    route = respx.get(URL).respond(429, headers={"Retry-After": "120"})
    for wait in (0, 60):
        clock.now += wait
        with pytest.raises(ProviderUnavailable):
            await cached.get("p", URL, policy=POLICY)
    assert route.call_count == 1
    clock.now += 61
    route.respond(200, json={})
    assert (await cached.get("p", URL, policy=POLICY)).found
    assert parse_retry_after("Fri, 25 Dec 2026 12:02:00 GMT", 1_798_200_000 - 0) is not None
    assert parse_retry_after("soon", NOW) is None


@respx.mock
async def test_not_found_and_bad_content(cached: CachedHttp, clock: Clock) -> None:
    route = respx.get(URL).respond(404)
    for _ in range(3):
        assert not (await cached.get("p", URL, policy=POLICY)).found
    assert route.call_count == 1
    clock.now += 6 * 3600 + 1  # "not found" is never served stale
    route.respond(200, html="<html>Please try again</html>")
    with pytest.raises(ProviderUnavailable):
        await cached.get("p", URL, policy=POLICY)
    route.respond(200, json={"detail": "Search is temporarily unavailable."})
    with pytest.raises(ProviderUnavailable):
        await cached.get("p", URL, policy=POLICY, require=("docs",))


async def test_token_bucket() -> None:
    time = Clock(0)

    async def sleep(seconds: float) -> None:
        time.now += seconds

    bucket = TokenBucket(rate=0.25, capacity=5, reserve=3, clock=time, sleep=sleep)
    for _ in range(2):
        await bucket.acquire(background=True)
    assert time.now == 0
    for _ in range(3):  # the reserve is there for a person who searches
        await bucket.acquire()
    assert time.now == 0
    await bucket.acquire()
    assert time.now == pytest.approx(4)
    started = 11
    while time.now < 60:
        await bucket.acquire()
        started += 1
    assert started - 5 <= 21


# --------------------------------------------------------------------------- covers


def picture(width: int = 800, height: int = 1200, kind: str = "JPEG") -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (width, height), "#336699").save(out, kind)
    return out.getvalue()


def opened(body: bytes) -> Image.Image:
    return Image.open(io.BytesIO(body))


APPLE_COVER = "https://is1-ssl.mzstatic.com/image/thumb/P/v4/9781649374080.jpg/1200x1200bb.jpg"


def test_apple_cover_sizes() -> None:
    small = APPLE_COVER.replace("1200x1200bb.jpg", "100x100bb.jpg")
    assert cover_at(small) == APPLE_COVER
    assert cover_at(APPLE_COVER, 3000).endswith("9781649374080.jpg/3000x3000bb.jpg")
    assert cover_at(APPLE_COVER.replace("1200x1200bb.jpg", "0x170bb.png")) == APPLE_COVER
    assert cover_at(None) is None


@pytest.mark.parametrize(
    "url",
    [
        "http://is1-ssl.mzstatic.com/a.jpg",
        "https://is9-ssl.mzstatic.com/a.jpg",
        "https://is1-ssl.mzstatic.com.evil.example/a.jpg",
        "https://evil.example/is1-ssl.mzstatic.com/a.jpg",
        "https://is1-ssl.mzstatic.com@127.0.0.1/a.jpg",
        "https://127.0.0.1/a.jpg",
        "https://169.254.169.254/latest/meta-data",
        "https://is1-ssl.mzstatic.com:8443/a.jpg",
        "https://is1-ssl.mzstatic.com\\@evil.example/a.jpg",
        "https://archive.org/a.jpg",
        "file:///etc/passwd",
        "https://[::1/a.jpg",
        "",
    ],
)
def test_cover_host_allowlist(url: str) -> None:
    with pytest.raises(CoverRejected):
        check_cover_url(url)


@respx.mock
async def test_cover_is_resized_and_kept_on_disk(tmp_path: Path) -> None:
    route = respx.get(APPLE_COVER).respond(200, content=picture())
    async with httpx.AsyncClient() as client:
        covers = CoverService(tmp_path, client)
        found = await asyncio.gather(
            *(covers.get(APPLE_COVER, w, "T", "A") for w in (160, 320, 640))
        )
        assert [opened(c.body).size for c in found] == [(160, 240), (320, 480), (640, 960)]
        assert opened((await covers.get(APPLE_COVER, 1200, "T", "A")).body).size == (800, 1200)
        assert not any(c.generated for c in found)
        await CoverService(tmp_path, client).get(APPLE_COVER, 320, "T", "A")
        assert route.call_count == 1
        with pytest.raises(ValueError):
            await covers.get(APPLE_COVER, 333, "T", "A")


@respx.mock
async def test_bad_upstream_gives_a_typeset_cover(tmp_path: Path) -> None:
    route = respx.get(APPLE_COVER)
    answers = [
        httpx.Response(404),
        httpx.Response(200, html="<html>error</html>"),
        httpx.Response(200, content=picture(1, 1, "GIF")),
        httpx.Response(302, headers={"location": "https://127.0.0.1/secret"}),
        httpx.ConnectTimeout("slow"),
    ]
    async with httpx.AsyncClient() as client:
        for answer in answers:
            covers = CoverService(tmp_path, client)
            route.mock(side_effect=[answer])
            for _ in range(2):  # the second time, it does not call again
                cover = await covers.get(APPLE_COVER, 320, "Fourth Wing", "Rebecca Yarros")
                assert cover.generated
                assert opened(cover.body).size == (320, 480)
        assert route.call_count == len(answers)
        internal = await covers.get("https://127.0.0.1/a.jpg", 160, "T", "A")
        assert internal.generated


@respx.mock
async def test_redirect_hosts_are_opt_in(tmp_path: Path) -> None:
    """Open Library sends every large cover to archive.org, which is not on the list."""
    url = "https://covers.openlibrary.org/b/id/14407898-L.jpg?default=false"
    target = "https://archive.org/download/l_covers_0014/0014407898-L.jpg"
    respx.get(url).respond(302, headers={"location": target})
    archive = respx.get(target).respond(200, content=picture())
    async with httpx.AsyncClient() as client:
        assert (await CoverService(tmp_path, client).get(url, 160, "T", "A")).generated
        assert not archive.called
        allowed = CoverService(tmp_path, client, redirect_hosts={"archive.org"})
        assert not (await allowed.get(url, 160, "T", "A")).generated


@respx.mock
async def test_redirect_suffix_allows_archive_subdomains_only(tmp_path: Path) -> None:
    url = "https://covers.openlibrary.org/b/id/14407898-L.jpg?default=false"
    hop1 = "https://archive.org/download/l_covers_0014/0014407898-L.jpg"
    hop2 = "https://ia801400.us.archive.org/12/items/l_covers_0014/0014407898-L.jpg"
    evil = "https://evilarchive.org/bad.jpg"
    respx.get(url).respond(302, headers={"location": hop1})
    respx.get(hop1).respond(302, headers={"location": hop2})
    respx.get(hop2).respond(200, content=picture())
    async with httpx.AsyncClient() as client:
        svc = CoverService(tmp_path, client, redirect_hosts=("archive.org", ".archive.org"))
        assert not (await svc.get(url, 160, "T", "A")).generated
        # Must reject lookalike suffix without a leading dot boundary
        url2 = "https://covers.openlibrary.org/b/id/99999999-L.jpg?default=false"
        respx.get(url2).respond(302, headers={"location": evil})
        evil_route = respx.get(evil).respond(200, content=picture())
        assert (await svc.get(url2, 160, "T", "A")).generated
        assert not evil_route.called


@pytest.mark.parametrize(
    ("title", "author"),
    [
        ("Fourth Wing", "Rebecca Yarros"),
        ("Преступление и наказание", ""),
        (
            "The Strange Case of Dr. Jekyll and Mr. Hyde and Several Other Very Long Tales " * 4,
            "R.",
        ),
        ("Llanfairpwllgwyngyllgogerychwyrndrobwllllantysiliogogoch" * 3, "Welsh"),
        ("", ""),
    ],
)
def test_typeset_cover_fits(title: str, author: str) -> None:
    for width in (160, 1200):
        image = opened(draw_cover(title, author, width)).convert("L")
        assert image.size == (width, width * 3 // 2)
        low, high = image.getextrema()
        assert low < 90
        assert high > 220  # dark text on light paper
        margin = image.crop((width - round(width * 0.09), 4, width - 4, image.height - 4))
        assert margin.getextrema()[0] > 180  # no text runs off the edge


# --------------------------------------------------------------------------- routes


@pytest.fixture
async def api(service: MetadataService):
    app = FastAPI()
    app.state.metadata_service = service
    app.state.get_current_user = lambda request: (
        SimpleNamespace(id=1) if request.headers.get("x-user") else None
    )
    app.include_router(create_metadata_router())
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://app", headers={"x-user": "1"}
    ) as client:
        yield client


async def test_routes(api: httpx.AsyncClient, db: Database, world: Providers) -> None:
    empty = (await api.get("/api/home")).json()
    assert empty == {"shelves": [], "hero": None, "chips": []}

    found = (await api.get("/api/search", params={"q": "Fourth Wing", "type": "all"})).json()
    assert set(found) == {"items", "authors", "series", "corrected_query", "partial", "next_cursor"}
    card = found["items"][0]
    assert {
        "id", "title", "subtitle", "authors", "cover_url", "year", "series", "genres", "kind",
        "rating", "instant", "library", "job", "reason",
    } <= set(card)  # fmt: skip
    assert set(card["series"]) == {"id", "name", "position", "total", "confidence"}

    work = (await api.get(f"/api/works/{card['id']}")).json()
    assert {
        "description_html", "subjects", "language", "release_date", "isbn13", "series_books",
        "more_by_author", "feedback",
    } <= set(work)  # fmt: skip
    series = (await api.get(f"/api/series/{card['series']['id']}")).json()
    assert [i["series"]["position"] for i in series["items"]] == ["1", "1.5", "2", "3"]
    author = (await api.get(f"/api/authors/{card['authors'][0]['id']}")).json()
    assert set(author) == {"id", "name", "bio", "photo_url", "series", "standalone", "collections"}
    assert "items" in (await api.get(f"/api/works/{card['id']}/similar")).json()

    path = f"/api/works/{card['id']}/feedback"
    assert (await api.put(path, json={"value": "like"})).status_code == 204
    assert (await api.get(f"/api/works/{card['id']}")).json()["feedback"] == "like"
    assert (await api.put(path, json={"value": None})).status_code == 204
    assert (await api.get(f"/api/works/{card['id']}")).json()["feedback"] is None

    ids = [i["id"] for i in found["items"]]
    more = seed(db, *(book(f"Title {n} x", f"Writer {n} z") for n in range(30)))
    shelve(db, "trending", [*ids, *more.values()])
    seen: list[str] = []
    cursor: str | None = ""
    while cursor is not None:
        page = (await api.get("/api/shelves/trending", params={"cursor": cursor})).json()
        seen += [i["id"] for i in page["items"]]
        cursor = page["next_cursor"]
    assert seen == [*ids, *more.values()]
    home = (await api.get("/api/home")).json()
    assert home["shelves"][0]["key"] == "trending"
    assert len(home["shelves"][0]["items"]) == 20


async def test_cover_route(api: httpx.AsyncClient, db: Database, world: Providers) -> None:
    ids = seed(
        db,
        book("Fourth Wing", provider="apple", cover_url=APPLE_COVER),
        book("Plain", cover_url="https://169.254.169.254/latest/meta-data"),
    )
    upstream = world.router.get(APPLE_COVER).respond(200, content=picture())
    url = f"/api/covers/{ids['Fourth Wing']}"
    good = await api.get(url, params={"w": 160, "v": "abc"})
    assert good.headers["content-type"] == "image/jpeg"
    assert "immutable" in good.headers["cache-control"]
    assert opened(good.content).size == (160, 240)
    again = await api.get(url, params={"w": 160}, headers={"if-none-match": good.headers["etag"]})
    assert again.status_code == 304
    assert upstream.call_count == 1

    blocked = await api.get(f"/api/covers/{ids['Plain']}", params={"w": 640, "v": "abc"})
    assert blocked.headers["x-cover-source"] == "generated"
    assert "immutable" not in blocked.headers["cache-control"]
    assert opened(blocked.content).size == (640, 960)
    assert (await api.get(url, params={"w": 333})).status_code == 422
    assert (await api.get("/api/covers/w_missing")).status_code == 404


@pytest.mark.parametrize(
    ("method", "path", "body", "status", "code"),
    [
        ("GET", "/api/works/w_nope", None, 404, "NOT_FOUND"),
        ("GET", "/api/works/w_nope/similar", None, 404, "NOT_FOUND"),
        ("PUT", "/api/works/w_nope/feedback", {"value": "like"}, 404, "NOT_FOUND"),
        ("PUT", "/api/works/w_nope/feedback", {"value": "love"}, 422, "INVALID_REQUEST"),
        ("PUT", "/api/works/w_nope/feedback", {}, 422, "INVALID_REQUEST"),
        ("GET", "/api/authors/a_nope", None, 404, "NOT_FOUND"),
        ("GET", "/api/series/s_nope", None, 404, "NOT_FOUND"),
        ("GET", "/api/shelves/nope", None, 404, "NOT_FOUND"),
        ("GET", "/api/shelves/trending?cursor=%21%21", None, 400, "BAD_CURSOR"),
        ("GET", "/api/search?q=x&type=isbn", None, 422, "INVALID_REQUEST"),
    ],
)
async def test_route_errors(api, method: str, path: str, body: Any, status: int, code: str) -> None:
    response = await api.request(method, path, json=body)
    assert response.status_code == status
    error = response.json()["error"]
    assert error["code"] == code
    assert set(error) == {"code", "message", "retryable", "details"}


async def test_search_outage_is_not_an_empty_result(api, world: Providers) -> None:
    world.failures = {
        "openlibrary.org": httpx.Response(503), "itunes.apple.com": httpx.Response(503)
    }  # fmt: skip
    response = await api.get("/api/search", params={"q": "Fourth Wing"})
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "SEARCH_UNAVAILABLE"
    assert response.json()["error"]["retryable"] is True


async def test_every_route_needs_a_user(api: httpx.AsyncClient) -> None:
    paths = ("home", "shelves/trending", "search?q=x", "works/w", "works/w/similar", "authors/a",
             "series/s", "covers/w")  # fmt: skip
    for path in paths:
        response = await api.get(f"/api/{path}", headers={"x-user": ""})
        assert response.status_code == 401, path
    response = await api.put("/api/works/w/feedback", json={"value": None}, headers={"x-user": ""})
    assert response.status_code == 401


async def test_router_accepts_injected_dependencies(service: MetadataService) -> None:
    app = FastAPI()
    app.include_router(create_metadata_router(lambda: service, lambda: {"id": 1}))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://a") as c:
        assert (await c.get("/api/home")).status_code == 200


def test_cursor_round_trip() -> None:
    assert decode_cursor(encode_cursor(40)) == 40
    assert decode_cursor(None) == 0
    assert encode_cursor(None) is None


# --------------------------------------------------------------------------- the real database


async def test_works_with_the_app_database(tmp_path: Path, world: Providers, clock: Clock) -> None:
    """The same service on `app.db` and its migrations, when they are present."""
    app_db = pytest.importorskip("app.db")
    database = app_db.Database(tmp_path / "app.db")
    database.migrate()
    with database.write() as conn:
        conn.execute(
            "INSERT INTO users (id, name, kobo_token, opds_token, created_at)"
            " VALUES (1,'Ana','k','o',0)"
        )
    settings = SimpleNamespace(
        store_country="CA", languages=["en"], contact_email=None, data_dir=tmp_path,
        secret=lambda name: None,
    )  # fmt: skip
    async with httpx.AsyncClient() as client:
        service = MetadataService.from_settings(
            settings, database, client=client, clock=clock, limits=fast_limits(clock)
        )
        novel = (await service.search(1, "Fourth Wing"))["items"][0]
        assert (await service.series(1, novel["series"]["id"]))["items"][1]["title"] == (
            "The Edge of Basgiath"
        )
        assert (await service.home(1))["shelves"] == []
        await service.start()
        await service.aclose()
    database.close()
