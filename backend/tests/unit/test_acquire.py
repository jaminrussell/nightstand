"""Acquisition: gates, providers, the job runner, the drop folder, and the routes.

Nothing here uses the network. Time limits run on a virtual clock: the event loop jumps to its next
timer, so a 45-minute download takes a few milliseconds.
"""

from __future__ import annotations

import asyncio
import csv
import errno
import gzip
import hashlib
import io
import json
import os
import selectors
import shutil
import sqlite3
import sys
import tempfile
import zipfile
from collections.abc import Callable, Coroutine
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import respx
from fastapi import FastAPI
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from app.acquire import (
    AcquireError,
    AcquisitionService,
    ArtifactError,
    Candidate,
    DropFolder,
    FetchFailed,
    GutenbergProvider,
    Health,
    Limits,
    ProviderUnavailable,
    ProwlarrProvider,
    ShelfmarkProvider,
    StandardEbooksProvider,
    Wanted,
    create_service,
)
from app.acquire.gutenberg import CATALOG_URL, parse_catalog, readable_authors
from app.acquire.jobs import ACTIVE
from app.acquire.prowlarr import choose_file, read_release_name
from app.acquire.scoring import (
    AUTO_PICK,
    author_similarity,
    evaluate,
    identity_problem,
    recommended,
    title_similarity,
)
from app.acquire.standardebooks import FEED_URL, book_page_link
from app.routes_acquire import create_acquire_router

# == Schema ====================================================================================

# Section 4 of docs/SPEC-BACKEND.md: the tables that acquisition uses. Lines with "+" are the
# additions of `app/migrations/001_init.sql`. `test_schema_is_the_same_as_the_migration` checks
# that both stay the same.
SCHEMA = """
CREATE TABLE users (
  id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, is_admin INTEGER NOT NULL DEFAULT 0,
  pin_hash TEXT, proxy_identity TEXT UNIQUE,
  kobo_token TEXT NOT NULL UNIQUE, opds_token TEXT NOT NULL UNIQUE, created_at INTEGER NOT NULL);
CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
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
CREATE VIRTUAL TABLE gutenberg_fts USING fts5(gid UNINDEXED, title, authors, language UNINDEXED);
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
  damaged_at INTEGER,                         -- +
  kobo_changed_at INTEGER NOT NULL,           -- +
  warning TEXT, metadata_updated_at INTEGER NOT NULL, created_at INTEGER NOT NULL, deleted_at INTEGER);
CREATE UNIQUE INDEX library_one_live ON library_items(user_id, work_id) WHERE deleted_at IS NULL AND work_id IS NOT NULL;
CREATE TABLE jobs (
  id TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users, work_id TEXT REFERENCES works,
  origin TEXT NOT NULL CHECK (origin IN ('request','upload','drop')),
  state TEXT NOT NULL CHECK (state IN ('QUEUED','SEARCHING','DOWNLOADING','CONVERTING','READY_TO_SYNC',
                                       'SYNCED_TO_KOBO','NEEDS_PICK','FAILED','CANCELLED')),
  reason_code TEXT, reason TEXT, progress REAL, status_text TEXT,
  candidate_id INTEGER, attempts INTEGER NOT NULL DEFAULT 0, restarts INTEGER NOT NULL DEFAULT 0,
  library_item_id INTEGER REFERENCES library_items, replaces_item_id INTEGER REFERENCES library_items,
  bytes_done INTEGER, bytes_total INTEGER, state_changed_at INTEGER NOT NULL, progress_at INTEGER,
  deadline_at INTEGER, keep_looking_until INTEGER,
  title TEXT,                                 -- +
  mode TEXT NOT NULL DEFAULT 'auto' CHECK (mode IN ('auto','pick')),   -- +
  allow_mismatch INTEGER NOT NULL DEFAULT 0,  -- +
  providers TEXT NOT NULL DEFAULT '[]',       -- +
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
  attempted_at INTEGER, failure TEXT,         -- +
  UNIQUE (job_id, provider, provider_ref));
CREATE TABLE job_events (
  id INTEGER PRIMARY KEY, job_id TEXT NOT NULL REFERENCES jobs ON DELETE CASCADE,
  at INTEGER NOT NULL, state TEXT NOT NULL, message TEXT NOT NULL);
"""

MIGRATION = Path(__file__).resolve().parents[2] / "app/migrations/001_init.sql"
T0 = 1_770_000_000_000
MINUTE = 60_000
DAY = 24 * 60 * MINUTE
USER, OTHER = 1, 2


# == Test doubles ==============================================================================


class InlineDb:
    """The interface of `app.db.Database` without threads, so that virtual time can run it."""

    def __init__(self, schema: str = SCHEMA) -> None:
        self.conn = sqlite3.connect(":memory:", isolation_level=None, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.executescript(schema)

    @contextmanager
    def _transaction(self, begin: str):
        self.conn.execute(begin)
        try:
            yield self.conn
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        self.conn.execute("COMMIT")

    def read(self):
        return self._transaction("BEGIN")

    async def run_read(self, fn, *args, **kwargs):
        with self._transaction("BEGIN") as conn:
            return fn(conn, *args, **kwargs)

    async def run_write(self, fn, *args, **kwargs):
        with self._transaction("BEGIN IMMEDIATE") as conn:
            return fn(conn, *args, **kwargs)

    def one(self, sql: str, *args: Any) -> sqlite3.Row:
        return self.conn.execute(sql, args).fetchone()

    def all(self, sql: str, *args: Any) -> list[sqlite3.Row]:
        return self.conn.execute(sql, args).fetchall()

    def run(self, sql: str, *args: Any) -> int | None:
        return self.conn.execute(sql, args).lastrowid


class Clock:
    def __init__(self, now: int = T0) -> None:
        self.now = now

    def __call__(self) -> int:
        return self.now


@dataclass
class Info:
    title: str = "Fourth Wing"
    author: str = "Rebecca Yarros"
    fixed_layout: bool = False
    is_kepub: bool = False
    warnings: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Stored:
    sha256: str
    format: str
    size_bytes: int


async def _call(value: Any, *args: Any) -> Any:
    """A scripted answer: a value, an exception, or an async function."""
    if isinstance(value, BaseException) or (
        isinstance(value, type) and issubclass(value, BaseException)
    ):
        raise value
    return await value(*args) if callable(value) else value


class FakeArtifacts:
    """An `ArtifactPipeline`. Each step can answer, raise, or hang."""

    def __init__(self) -> None:
        self.info: Any = Info()
        self.converter: Any = "kepubify 5.1.0"
        self.putter: Any = None
        self.cover: Any = None
        self.validated: list[str] = []

    async def validate(self, path: Path):
        self.validated.append(path.name)
        return Info() if path.name.startswith("kobo-") else await _call(self.info, path)

    async def put(self, path: Path, format: str, *, fixed_layout=False, converter=None):
        await _call(self.putter)
        data = path.read_bytes()
        return Stored(hashlib.sha256(data).hexdigest(), format, len(data))

    async def convert(self, source: Path, dest: Path) -> str:
        version = await _call(self.converter)
        dest.write_bytes(source.read_bytes() + b"koboSpan")
        return version

    async def save_cover(self, info: Any) -> str | None:
        return await _call(self.cover)

    def commit(self, conn, user_id, imported, *, work_id=None, replaces_item_id=None, **details):
        for file in (imported.original, imported.kobo):
            conn.execute(
                "INSERT OR IGNORE INTO artifacts (sha256, format, size_bytes, path, created_at) "
                "VALUES (?, ?, ?, ?, 0)",
                (file.sha256, file.format, file.size_bytes, f"files/{file.sha256}"),
            )
        shas = (imported.original.sha256, imported.kobo.sha256)
        if replaces_item_id is not None:
            conn.execute(
                "UPDATE library_items SET original_sha = ?, kobo_sha = ?, warning = ?, "
                "file_generation = file_generation + 1, "
                "kobo_uuid = 'uuid-' || id || '-' || (file_generation + 1) WHERE id = ?",
                (*shas, imported.warning, replaces_item_id),
            )
            return replaces_item_id
        item_id = conn.execute(
            "INSERT INTO library_items (user_id, work_id, title, author, original_sha, kobo_sha, "
            "kobo_uuid, warning, kobo_changed_at, metadata_updated_at, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, 0, 0)",
            (user_id, work_id, details.get("title") or imported.info.title,
             details.get("author") or imported.info.author, *shas,
             f"uuid-new-{hashlib.sha256(os.urandom(8)).hexdigest()}", imported.warning),
        ).lastrowid  # fmt: skip
        conn.execute(
            "UPDATE library_items SET kobo_uuid = 'uuid-' || id || '-1' WHERE id = ?", (item_id,)
        )
        return item_id


class FakeProvider:
    enabled = True

    def __init__(self, name: str = "shelfmark", found: Any = (), fetch: Any = None) -> None:
        self.name, self.label = name, name.capitalize()
        self.found, self.fetcher = found, fetch
        self.queries: list[tuple[str, str | None]] = []
        self.fetched: list[str] = []

    async def health(self) -> Health:
        return Health(True)

    async def search(self, wanted: Wanted, deadline: float) -> list[Candidate]:
        self.queries.append((wanted.search_title, wanted.query_author))
        return list(await _call(self.found, wanted))

    async def fetch(self, c: Candidate, dest: Path, progress) -> Path:
        self.fetched.append(c.provider_ref)
        action = (
            self.fetcher.get(c.provider_ref) if isinstance(self.fetcher, dict) else self.fetcher
        )
        result = await _call(action, c, dest, progress) if action is not None else None
        if result is not None:
            return result
        dest.write_bytes(b"PK\x03\x04" + c.provider_ref.encode())
        return dest


class Events:
    def __init__(self) -> None:
        self.jobs: list[str] = []
        self.items: list[int] = []

    def publish_job(self, user_id: int, job_id: str) -> None:
        self.jobs.append(job_id)

    def publish_library(self, user_id: int, item_id: int) -> None:
        self.items.append(item_id)


class BrokenEvents:
    def publish_job(self, user_id: int, job_id: str) -> None:
        raise RuntimeError("bus")

    publish_library = publish_job


class _JumpingSelector(selectors.SelectSelector):
    loop: VirtualLoop

    def select(self, timeout=None):
        ready = super().select(0)
        if not ready:
            assert timeout is not None, "deadlock: nothing is ready and there is no timer"
            self.loop.now += max(0.0, timeout)
        return ready


class VirtualLoop(asyncio.SelectorEventLoop):
    """Real asyncio, but a wait takes no time: the clock jumps to the next timer."""

    def __init__(self) -> None:
        self.now = 1000.0
        selector = _JumpingSelector()
        selector.loop = self
        super().__init__(selector)

    def time(self) -> float:
        return self.now

    def clock(self) -> int:
        return T0 + round((self.now - 1000.0) * 1000)


def run_virtual[T](main: Callable[[VirtualLoop], Coroutine[Any, Any, T]]) -> T:
    loop = VirtualLoop()
    try:
        return loop.run_until_complete(main(loop))
    finally:
        for _ in range(20):  # some fakes swallow several cancellations on purpose
            tasks = asyncio.all_tasks(loop)
            if not tasks:
                break
            for task in tasks:
                task.cancel()
            loop.run_until_complete(asyncio.wait(tasks, timeout=1))
        loop.close()


def candidate(ref: str = "good", **changes: Any) -> Candidate:
    values: dict[str, Any] = {
        "provider": "shelfmark", "provider_ref": ref, "title": "Fourth Wing",
        "author": "Rebecca Yarros", "format": "epub", "size_bytes": 2_400_000, "language": "en",
        "source_label": "Shelfmark", "payload": {"ref": ref}, **changes,
    }  # fmt: skip
    return Candidate(**values)


def seed(db: InlineDb) -> None:
    for uid, name in ((USER, "Reader"), (OTHER, "Other")):
        db.run(
            "INSERT INTO users (id, name, kobo_token, opds_token, created_at) VALUES (?,?,?,?,0)",
            uid, name, f"k{uid}", f"o{uid}",
        )  # fmt: skip
    add_work(db, "w_fw", "Fourth Wing", "Rebecca Yarros")


def add_work(db: InlineDb, work_id: str, title: str, author: str, subtitle: str | None = None):
    from app.metadata.fusion import author_key, title_key

    db.run(
        "INSERT INTO works (id, title, subtitle, title_key, author_key, language, refreshed_at) "
        "VALUES (?, ?, ?, ?, ?, 'en', 0)",
        work_id, title, subtitle, title_key(title), author_key(author),
    )  # fmt: skip
    db.run("INSERT OR IGNORE INTO authors (id, name) VALUES (?, ?)", author, author)
    db.run("INSERT INTO work_authors VALUES (?, ?, 0)", work_id, author)


def put_job(db: InlineDb, state: str, now: int, *, job_id: str = "j_1", **changes: Any) -> str:
    values: dict[str, Any] = {
        "id": job_id, "user_id": USER, "work_id": "w_fw", "origin": "request", "state": state,
        "state_changed_at": now, "created_at": now, "updated_at": now,
        "deadline_at": now + 60_000 if state in ACTIVE else None, **changes,
    }  # fmt: skip
    if state in ("FAILED", "NEEDS_PICK"):
        values.setdefault("reason_code", "NO_COPIES")
        values.setdefault("reason", "No EPUB found in 1 source.")
    marks = ", ".join("?" * len(values))
    db.run(f"INSERT INTO jobs ({', '.join(values)}) VALUES ({marks})", *values.values())
    return job_id


def put_candidate(db: InlineDb, ref: str, score: int = 95, *, job_id: str = "j_1", **changes: Any):
    values = {
        "job_id": job_id, "provider": "shelfmark", "provider_ref": ref, "title": "Fourth Wing",
        "author": "Rebecca Yarros", "format": "epub", "source_label": "Shelfmark", "score": score,
        "language": "en", "payload": "{}", **changes,
    }  # fmt: skip
    marks = ", ".join("?" * len(values))
    return db.run(
        f"INSERT INTO candidates ({', '.join(values)}) VALUES ({marks})", *values.values()
    )


def put_item(db: InlineDb, work_id: str | None = "w_fw", **changes: Any) -> int:
    db.run("INSERT OR IGNORE INTO artifacts (sha256, format, size_bytes, path, created_at) "
           "VALUES ('old', 'kepub', 9, 'files/old', 0)")  # fmt: skip
    values = {
        "user_id": USER, "work_id": work_id, "title": "Fourth Wing", "author": "Rebecca Yarros",
        "original_sha": "old", "kobo_sha": "old", "kobo_uuid": "uuid-old", "kobo_changed_at": 0,
        "metadata_updated_at": 0, "created_at": 0, **changes,
    }  # fmt: skip
    marks = ", ".join("?" * len(values))
    return db.run(
        f"INSERT INTO library_items ({', '.join(values)}) VALUES ({marks})", *values.values()
    )


@pytest.fixture
def db() -> InlineDb:
    database = InlineDb()
    seed(database)
    return database


FAST = Limits(poll_seconds=0.01, min_free_bytes=0)


def make_service(db, tmp_path: Path, *providers, limits: Limits = FAST, **options):
    artifacts = options.pop("artifacts", None) or FakeArtifacts()
    options.setdefault("clock", Clock())
    service = AcquisitionService(
        db, providers, artifacts, options.pop("events", None), data_dir=tmp_path, limits=limits,
        **options,
    )  # fmt: skip
    service.upload_dir.mkdir(parents=True, exist_ok=True)
    return service


async def settle(service: AcquisitionService, job_id: str) -> dict[str, Any]:
    """Run the dispatcher by hand until the job needs no more work."""
    for _ in range(50):
        await service.dispatch_tick()
        tasks = [run.task for run in service._runs.values() if run.task]
        if tasks:
            await asyncio.wait(tasks, timeout=5)
        job = await service.get_job(USER, job_id)
        if job["state"] not in ACTIVE:
            return job
    raise AssertionError(f"still {job['state']}")


def make_epub(title="Fourth Wing", author="Rebecca Yarros", chars=20_000) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as book:
        book.writestr("mimetype", "application/epub+zip", zipfile.ZIP_STORED)
        book.writestr(
            "META-INF/container.xml",
            '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles>'
            '<rootfile full-path="book.opf" media-type="application/oebps-package+xml"/>'
            "</rootfiles></container>",
        )
        book.writestr(
            "book.opf",
            '<package xmlns="http://www.idpf.org/2007/opf" version="3.0">'
            '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
            f"<dc:title>{title}</dc:title><dc:creator>{author}</dc:creator>"
            "<dc:language>en</dc:language></metadata>"
            '<manifest><item id="a" href="a.xhtml" media-type="application/xhtml+xml"/></manifest>'
            '<spine><itemref idref="a"/></spine></package>',
        )
        text = "word " * (chars // 5)
        book.writestr(
            "a.xhtml",
            f'<html xmlns="http://www.w3.org/1999/xhtml"><body><p>{text}</p></body></html>',
        )
    return out.getvalue()


# == Schema ====================================================================================


def test_schema_is_the_same_as_the_migration():
    if not MIGRATION.exists():
        pytest.skip("the migration is not written yet")
    ours, real = InlineDb(), InlineDb(MIGRATION.read_text("utf-8"))
    for (table,) in ours.all("SELECT name FROM sqlite_master WHERE type = 'table'"):
        if table.startswith("gutenberg_fts_"):
            continue
        columns = [
            {
                row["name"]: (row["type"], row["notnull"])
                for row in d.all(f"PRAGMA table_xinfo({table})")
            }
            for d in (ours, real)
        ]
        assert columns[0] == columns[1], table


def test_an_active_job_without_a_deadline_is_impossible(db):
    with pytest.raises(sqlite3.IntegrityError):
        put_job(db, "SEARCHING", T0, deadline_at=None)


# == Gates and score ===========================================================================

FOURTH_WING = Wanted("w_fw", "Fourth Wing", "Rebecca Yarros", language="en")


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"categories": (3030,)}, "Audiobook"),
        ({"categories": (7000, 3999)}, "Audiobook"),
        ({"title": "Fourth Wing Audiobook"}, "Audiobook"),
        ({"title": "Fourth Wing (Unabridged)"}, "Audiobook"),
        ({"release_name": "Fourth Wing narrated by R. Soler"}, "Audiobook"),
        ({"format": "m4b"}, "Audiobook"),
        ({"format": "mp3"}, "Audiobook"),
        ({"title": "Fourth Wing AAX"}, "Audiobook"),
        ({"duration_seconds": 72_000}, "Audiobook"),
        ({"format": "mobi"}, "Wrong format: MOBI"),
        ({"format": "pdf"}, "Wrong format: PDF"),
        ({"format": "azw3"}, "Wrong format: AZW3"),
        ({"format": "unknown"}, "Unknown format"),
        ({"language": "de"}, "Wrong language: German"),
        ({"language": "French"}, "Wrong language: French"),
        ({"language": None, "title": "Fourth Wing (German Edition)"}, "Wrong language: German"),
        ({"size_bytes": 0}, "Too small to be a book"),
        ({"size_bytes": 20 * 1024 - 1}, "Too small to be a book"),
        ({"size_bytes": 200 * 1024 * 1024 + 1}, "Too large to be an EPUB"),
        ({"title": "Iron Flame"}, "Different title"),
    ],
)
def test_gate_rejects_with_a_reason(changes, reason):
    verdict = evaluate(candidate(**changes), FOURTH_WING)
    assert verdict.rejected_reason == reason
    assert verdict.candidate.score == 0


@pytest.mark.parametrize(
    "changes",
    [
        {},
        {"format": "kepub"},
        {"format": "EPUB"},
        {"author": "Yarros, Rebecca"},
        {"author": "R. Yarros"},
        {"title": "Fourth Wing (The Empyrean Book 1)"},
        {"title": "FOURTH WING: Discover your new fantasy romance obsession"},
        {"language": "eng"},
        {"size_bytes": None},
        {"size_bytes": 20 * 1024},
    ],
)
def test_a_good_copy_is_picked_automatically(changes):
    verdict = evaluate(candidate(**changes), FOURTH_WING)
    assert verdict.accepted
    assert verdict.candidate.score >= AUTO_PICK
    assert verdict.candidate.format in ("epub", "kepub")


@pytest.mark.parametrize(
    ("changes", "warning"),
    [
        ({"title": "Fourth Wing Box Set"}, "box_set"),
        ({"title": "Fourth Wing: The Empyrean Books 1-3"}, "box_set"),
        ({"title": "Fourth Wing: The Graphic Novel"}, "graphic"),
        ({"title": "Fourth Wing (Sample)"}, "sample"),
        ({"title": "Fourth Wing: Summary"}, "sample"),
        ({"title": "Fourth Wing Excerpt"}, "sample"),
        ({"author": "Rebecca Ross"}, "author_mismatch"),
        ({"author": "BookHabits"}, "author_mismatch"),
    ],
)
def test_a_doubtful_copy_is_visible_but_never_automatic(changes, warning):
    verdict = evaluate(candidate(**changes), FOURTH_WING)
    assert verdict.accepted
    assert warning in verdict.candidate.warnings
    assert verdict.candidate.score < AUTO_PICK
    assert not recommended(verdict.candidate.score, verdict.candidate.warnings, "en")


def test_score_edges():
    assert evaluate(candidate(provider="gutenberg"), FOURTH_WING).candidate.score == 100
    small = evaluate(candidate(size_bytes=50_000), FOURTH_WING).candidate
    assert small.warnings == ["tiny_file"]
    french = evaluate(candidate(language="fr"), FOURTH_WING, ["en", "fr"])
    assert french.accepted and french.candidate.warnings == ["language"]
    # The penalty does not apply when the wanted title has the word.
    summary = Wanted("w", "The Sample", "A. Writer")
    assert (
        evaluate(candidate(title="The Sample", author="A. Writer"), summary).candidate.warnings
        == []
    )
    journals = Wanted("w", "The Unabridged Journals of Sylvia Plath", "Sylvia Plath")
    book = candidate(title=journals.title, author=journals.author)
    assert evaluate(book, journals).candidate.score >= AUTO_PICK


@pytest.mark.parametrize(
    ("wanted", "title"),
    [
        ("Harry Potter and the Chamber of Secrets", "Harry Potter and the Order of the Phoenix"),
        ("A Court of Mist and Fury", "A Court of Thorns and Roses"),
        ("Mistborn: The Final Empire", "Mistborn: The Hero of Ages"),
        ("Dune", "Dune - Dune Messiah"),
        ("Dune", "Dune Messiah"),
        ("The Wandering Inn: Book 1", "The Wandering Inn: Book 2"),
    ],
)
def test_another_book_of_the_same_author_is_never_automatic(wanted, title):
    verdict = evaluate(
        candidate(title=title, author="Same Author"), Wanted("w", wanted, "Same Author")
    )
    assert verdict.candidate.score < AUTO_PICK


def test_similarity_of_real_spellings():
    moby = Wanted("w", "Moby Dick", "Herman Melville")
    assert title_similarity(moby, "Moby Dick; Or, The Whale") == 100
    assert title_similarity(FOURTH_WING, "Rebecca Yarros - The Empyrean 01 - Fourth Wing") == 100
    assert author_similarity("Ursula K. Le Guin", "Le Guin, Ursula K.") == 100
    assert author_similarity("Sarah J. Maas", "S. J. Maas") == 100
    assert author_similarity("Neil Gaiman", "Terry Pratchett, Neil Gaiman") == 100
    assert author_similarity("Stephen King", "Susan King") < 80
    assert author_similarity("Stephen King", None) is None


def test_identity_check():
    assert identity_problem(Info(), FOURTH_WING) is None
    assert identity_problem(Info(author="Unknown"), FOURTH_WING) is None
    assert identity_problem(Info(title="Fourth Wing (The Empyrean)"), FOURTH_WING) is None
    wrong = identity_problem(Info(title="Iron Flame"), FOURTH_WING)
    assert wrong == 'The file is "Iron Flame" by Rebecca Yarros.'
    assert identity_problem(Info(author="James Patterson"), FOURTH_WING)


# == Gutenberg =================================================================================


def catalog(rows: list[tuple[str, str, str, str, str]], filler: int = 0) -> bytes:
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["Text#", "Type", "Issued", "Title", "Language", "Authors", "Subjects", "LoCC",
                     "Bookshelves"])  # fmt: skip
    for gid, kind, title, language, authors in rows:
        writer.writerow([gid, kind, "1998-06-01", title, language, authors, "", "PR", ""])
    for number in range(filler):
        writer.writerow(
            [90_000 + number, "Text", "", f"Filler {number}", "en", "Nobody", "", "", ""]
        )
    return gzip.compress(out.getvalue().encode())


CATALOG = catalog(
    [
        ("1342", "Text", "Pride and Prejudice", "en", "Austen, Jane, 1775-1817"),
        ("37431", "Text", "Pride and Prejudice, a play\nfounded on the novel", "en",
         "MacKaye, Mary Keith Medbery, 1845-1924"),
        ("20687", "Text", "Pride and Prejudice", "fi", "Austen, Jane, 1775-1817"),
        ("26435", "Sound", "Pride and Prejudice", "en", "Austen, Jane, 1775-1817"),
        ("2701", "Text", "Moby Dick; Or, The Whale", "en", "Melville, Herman, 1819-1891"),
    ],
    filler=30,
)  # fmt: skip


def test_catalog_parsing():
    rows = parse_catalog(CATALOG)
    assert rows[0] == ("1342", "Pride and Prejudice", "Jane Austen", "en")
    assert rows[1][1] == "Pride and Prejudice, a play founded on the novel"
    assert "26435" not in {row[0] for row in rows}  # audio
    assert readable_authors("Homer; Butler, Samuel, 1835-1902 [Translator]") == "Homer"
    for bad in (b"<html>", CATALOG[:-20], gzip.compress(b"a,b\n1,2\n")):
        with pytest.raises(ValueError):
            parse_catalog(bad)


@respx.mock
async def test_gutenberg_index_search_and_download(db, tmp_path):
    feed = respx.get(CATALOG_URL).respond(content=CATALOG)
    blocked = respx.route(path__startswith="/ebooks/search").respond(500)
    respx.get("https://www.gutenberg.org/ebooks/1342.epub3.images").respond(
        302, headers={"location": "https://www.gutenberg.org/cache/epub/1342/pg1342-images-3.epub"}
    )
    book = make_epub("Pride and Prejudice", "Jane Austen")
    respx.get("https://www.gutenberg.org/cache/epub/1342/pg1342-images-3.epub").respond(
        content=book
    )
    clock = Clock()
    async with httpx.AsyncClient() as client:
        provider = GutenbergProvider(client, db, clock=clock, min_rows=10)
        assert not (await provider.health()).ok
        wanted = Wanted("w", "Pride and Prejudice", "Jane Austen", language="en")
        deadline = asyncio.get_running_loop().time() + 30
        found = await provider.search(wanted.variants()[0], deadline)
        assert {c.provider_ref for c in found} == {"1342", "20687"}
        verdicts = {c.provider_ref: evaluate(c, wanted) for c in found}
        assert verdicts["1342"].candidate.score >= AUTO_PICK
        assert verdicts["20687"].rejected_reason == "Wrong language: Finnish"

        # A title-only query is wider. Query text is never FTS5 syntax.
        assert len(await provider.search(wanted.variants()[-1], deadline)) == 3
        moby = Wanted("w", "Moby Dick: Or, the Whale", "Herman Melville")
        assert [c.provider_ref for c in await provider.search(moby, deadline)] == ["2701"]
        for text in ('" OR title:*', "NEAR(", "---", "AND"):
            await provider.search(Wanted("w", text), deadline)
        assert feed.call_count == 1

        progress: list[tuple[int | None, int | None]] = []

        async def on_progress(done=None, total=None, **_):
            progress.append((done, total))

        path = await provider.fetch(found[0], tmp_path / "a.epub", on_progress)
        assert path.read_bytes() == book
        assert progress[-1] == (len(book), len(book))

        # Weekly: nothing new after a day, one new download after a week.
        clock.now += DAY
        await provider.maintain()
        assert feed.call_count == 1
        clock.now += 7 * DAY
        await provider.maintain()
        assert feed.call_count == 2
    assert not blocked.called


@respx.mock
async def test_a_bad_catalog_never_replaces_a_good_index(db):
    feed = respx.get(CATALOG_URL)
    feed.side_effect = [
        httpx.Response(200, content=CATALOG),
        httpx.Response(200, content=b"<html>maintenance</html>"),
        httpx.Response(200, content=catalog([("1", "Text", "Only", "en", "")])),
        httpx.Response(503),
    ]
    async with httpx.AsyncClient() as client:
        provider = GutenbergProvider(client, db, min_rows=10)
        await provider.refresh()
        for _ in range(3):
            with pytest.raises(ProviderUnavailable):
                await provider.refresh()
    assert db.one("SELECT count(*) FROM gutenberg_fts")[0] == 34


@respx.mock
async def test_a_web_page_with_status_200_is_not_a_book(tmp_path, db):
    respx.get("https://www.gutenberg.org/ebooks/1.epub3.images").respond(html="<html>Hi</html>")
    respx.get("https://www.gutenberg.org/ebooks/2.epub3.images").respond(
        302, headers={"location": "https://evil.example/book.epub"}
    )
    respx.get("https://www.gutenberg.org/ebooks/3.epub3.images").respond(404)

    async def on_progress(*_, **__):
        pass

    async with httpx.AsyncClient() as client:
        provider = GutenbergProvider(client, db)
        for gid in ("1", "2", "3"):
            with pytest.raises(FetchFailed) as error:
                await provider.fetch(
                    candidate(payload={"gid": gid}), tmp_path / f"{gid}.epub", on_progress
                )
            assert error.value.code == "BAD_FILE"
    assert list(tmp_path.iterdir()) == []


# == Standard Ebooks ===========================================================================

SE_BOOK = "https://standardebooks.org/ebooks/jane-austen/emma/downloads/jane-austen_emma.epub"
SE_FEED = f"""<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom" xmlns:dc="http://purl.org/dc/terms/"><entry>
<title>Emma</title><author><name>Jane Austen</name></author><dc:language>en-GB</dc:language>
<link href="{SE_BOOK.replace(".epub", "_advanced.epub")}" rel="http://opds-spec.org/acquisition/open-access" type="application/epub+zip"/>
<link href="{SE_BOOK}" length="600000" rel="http://opds-spec.org/acquisition/open-access" type="application/epub+zip"/>
</entry><entry><title>Emma Elsewhere</title>
<link href="https://evil.example/e.epub" rel="http://opds-spec.org/acquisition" type="application/epub+zip"/>
</entry></feed>"""


@respx.mock(assert_all_called=False)
async def test_standard_ebooks(respx_mock, tmp_path):
    feed = respx_mock.get(FEED_URL).respond(content=SE_FEED.encode())
    respx_mock.get(SE_BOOK).respond(html="<html>Your download starts now</html>")
    emma = Wanted("w", "Emma", "Jane Austen")

    async def on_progress(*_, **__):
        pass

    async with httpx.AsyncClient() as client:
        off = StandardEbooksProvider(client, lambda: None)
        assert not off.enabled
        assert (await off.health()).ok
        with pytest.raises(ProviderUnavailable):
            await off.search(emma, 0)
        assert not feed.called
        assert book_page_link(emma) == "https://standardebooks.org/ebooks?query=Emma"

        provider = StandardEbooksProvider(client, "reader@example.com")
        found = await provider.search(emma, 0)
        assert [c.payload["url"] for c in found] == [SE_BOOK]
        assert evaluate(found[0], emma).candidate.score == 100
        await provider.search(emma, 0)
        assert feed.call_count == 1  # the feed is cached
        assert feed.calls[0].request.headers["authorization"].startswith("Basic ")
        # The HTML page is an error. The provider does not look for a way around it.
        with pytest.raises(FetchFailed) as error:
            await provider.fetch(found[0], tmp_path / "e.epub", on_progress)
        assert "web page" in error.value.message

        respx_mock.get(FEED_URL).respond(401)
        with pytest.raises(ProviderUnavailable, match="Patrons Circle"):
            await StandardEbooksProvider(client, "wrong@example.com").search(emma, 0)


# == Shelfmark v1.9.1 ==========================================================================

SHELF = "http://shelfmark:8084"
RELEASE = {
    "source": "direct", "source_id": "abc/123", "title": "Fourth Wing", "format": "epub",
    "language": "en", "size": "2.4 MB", "content_type": "ebook", "download_url": "opaque",
    "extra": {"author": "Rebecca Yarros"},
}  # fmt: skip


class FakeShelfmark:
    """The HTTP contract of section 3.4."""

    def __init__(self, router: respx.Router) -> None:
        self.releases: list[dict[str, Any]] = [RELEASE]
        self.search_status, self.errors = 200, None
        self.states = ["queued", "downloading", "complete"]
        self.file = make_epub()
        self.queued: list[Any] = []
        self.cancelled: list[str] = []
        self.searches: list[httpx.QueryParams] = []
        router.get(f"{SHELF}/api/health").respond(json={"status": "ok"})
        router.get(f"{SHELF}/api/releases").mock(side_effect=self.search)
        router.post(f"{SHELF}/api/releases/download").mock(side_effect=self.queue)
        router.get(f"{SHELF}/api/status").mock(side_effect=self.status)
        router.get(f"{SHELF}/api/localdownload").mock(side_effect=self.collect)
        router.delete(url__regex=rf"{SHELF}/api/download/.+/cancel").mock(side_effect=self.cancel)

    def search(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["x-api-key"] == "secret"
        self.searches.append(request.url.params)
        body: dict[str, Any] = {"releases": self.releases}
        if self.errors:
            body["errors"] = self.errors
        return httpx.Response(self.search_status, json=body)

    def queue(self, request: httpx.Request) -> httpx.Response:
        self.queued.append(json.loads(request.content))
        return httpx.Response(200, json={"status": "queued"})

    def status(self, request: httpx.Request) -> httpx.Response:
        state = self.states.pop(0) if len(self.states) > 1 else self.states[0]
        if state == "missing":
            return httpx.Response(200, json={"downloading": {}})
        task = {"progress": 40.0, "status_message": f"Now {state}"}
        return httpx.Response(200, json={state: {"abc/123": task}})

    def collect(self, request: httpx.Request) -> httpx.Response:
        assert request.url.params["id"] == "abc/123"
        assert request.headers["x-api-key"] == "secret"
        return httpx.Response(200, content=self.file)

    def cancel(self, request: httpx.Request) -> httpx.Response:
        self.cancelled.append(request.url.raw_path.decode())
        return httpx.Response(200, json={"status": "cancelled"})


@pytest.fixture
async def shelf():
    with respx.mock(assert_all_called=False) as router:
        fake = FakeShelfmark(router)
        async with httpx.AsyncClient() as client:
            fake.provider = ShelfmarkProvider(
                client, SHELF, "secret", poll_seconds=0.01, missing_seconds=0.05
            )
            yield fake


async def ignore(*_: Any, **__: Any) -> None:
    pass


async def test_shelfmark_contract(shelf, tmp_path):
    assert (await shelf.provider.health()).ok
    later = asyncio.get_running_loop().time() + 30
    [found] = await shelf.provider.search(FOURTH_WING.variants()[0], later)
    assert dict(shelf.searches[0]) == {
        "provider": "manual", "book_id": "w_fw", "title": "Fourth Wing",
        "author": "Rebecca Yarros", "languages": "en", "content_type": "ebook",
    }  # fmt: skip
    assert found.size_bytes == int(2.4 * 1024 * 1024)
    assert evaluate(found, FOURTH_WING).candidate.score >= AUTO_PICK

    seen = []

    async def progress(done=None, total=None, *, fraction=None, text=None):
        seen.append((fraction, text))

    path = await shelf.provider.fetch(found, tmp_path / "x.epub", progress)
    assert path.read_bytes() == shelf.file
    assert shelf.queued == [RELEASE]  # the release goes back unchanged
    assert (0.4, "Now downloading") in seen
    assert shelf.cancelled == []


async def test_shelfmark_zip_with_one_epub(shelf, tmp_path):
    def pack(*names: str) -> bytes:
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w") as archive:
            for name in names:
                archive.writestr(name, make_epub())
        return out.getvalue()

    found = candidate(payload={"release": RELEASE})
    shelf.states, shelf.file = ["complete"], pack("Book/fourth wing.epub", "Book/cover.jpg")
    path = await shelf.provider.fetch(found, tmp_path / "x.epub", ignore)
    assert path.read_bytes() == make_epub()

    for contents in (pack("a.epub", "b.epub"), pack("a.pdf"), b"PK\x03\x04broken", b"<html>"):
        shelf.file = contents
        with pytest.raises(FetchFailed) as error:
            await shelf.provider.fetch(found, tmp_path / "y.epub", ignore)
        assert error.value.code == "BAD_FILE"
    assert [p.name for p in tmp_path.iterdir()] == ["x.epub"]


async def test_shelfmark_down_is_source_down_not_no_copies(shelf, db, tmp_path):
    shelf.search_status, shelf.releases = 503, []
    service = make_service(db, tmp_path, shelf.provider, FakeProvider("gutenberg"))
    job, _ = await service.create_job(USER, "w_fw")
    job = await settle(service, job["id"])
    assert (job["state"], job["reason_code"]) == ("FAILED", "SOURCE_DOWN")
    assert job["reason"] == "Shelfmark did not respond."
    assert job["actions"] == ["retry", "upload"]
    assert {p["name"]: p["result"] for p in job["providers"]} == {
        "shelfmark": "unavailable", "gutenberg": "empty",
    }  # fmt: skip

    # A 200 with errors and no release is the same. With releases, the errors are only a note.
    later = asyncio.get_running_loop().time() + 30
    shelf.search_status, shelf.errors = 200, [{"message": "indexer timeout"}]
    with pytest.raises(ProviderUnavailable, match="indexer timeout"):
        await shelf.provider.search(FOURTH_WING, later)
    shelf.releases = [RELEASE]
    found = await shelf.provider.search(FOURTH_WING, later)
    assert len(found) == 1 and found.message == "indexer timeout"


async def test_shelfmark_failures_and_cancel(shelf, tmp_path):
    found = candidate(payload={"release": RELEASE})
    for states in (["missing"], ["queued", "missing"], ["error"], ["cancelled"]):
        shelf.states = states
        with pytest.raises(FetchFailed) as error:
            await shelf.provider.fetch(found, tmp_path / "x.epub", ignore)
        assert error.value.code == "DOWNLOAD_STALLED"

    await asyncio.sleep(0.02)  # the cancel calls run in the background
    shelf.cancelled.clear()
    shelf.states = ["downloading"]
    task = asyncio.create_task(shelf.provider.fetch(found, tmp_path / "x.epub", ignore))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0.02)
    assert shelf.cancelled == ["/api/download/abc%2F123/cancel"]


async def test_shelfmark_end_to_end(shelf, db, tmp_path):
    service = make_service(db, tmp_path, shelf.provider)
    job, created = await service.create_job(USER, "w_fw")
    assert created and job["state"] == "QUEUED"
    job = await settle(service, job["id"])
    assert (job["state"], job["reason"]) == ("READY_TO_SYNC", None)
    item = db.one("SELECT * FROM library_items")
    assert item["id"] == job["library_item_id"]
    assert item["original_sha"] == hashlib.sha256(shelf.file).hexdigest()
    assert item["kobo_sha"] != item["original_sha"]
    states = [e["state"] for e in db.all("SELECT state FROM job_events ORDER BY id")]
    assert states == ["QUEUED", "SEARCHING", "DOWNLOADING", "CONVERTING", "READY_TO_SYNC"]
    assert not (tmp_path / "incoming" / job["id"]).exists()


# == Prowlarr and TorBox =======================================================================


def test_release_names():
    assert read_release_name("Rebecca Yarros - Fourth Wing (2023) [EPUB]", FOURTH_WING) == (
        "Fourth Wing", "Rebecca Yarros",
    )  # fmt: skip
    assert read_release_name("Fourth.Wing.by.Rebecca.Yarros.EPUB", FOURTH_WING)[0] == "Fourth Wing"


def test_torrent_file_list_gates():
    epub = {"id": 1, "short_name": "Fourth Wing.epub", "size": 2_000_000}
    assert choose_file([epub, {"id": 2, "short_name": "cover.jpg"}], "Fourth Wing") is epub
    kepub = {"id": 3, "short_name": "Iron Flame.kepub.epub", "size": 2_000_000}
    assert choose_file([epub, kepub], "Fourth Wing") is epub
    for files in (
        [epub, {"id": 2, "short_name": "Chapter 01.mp3"}],
        [{"id": 2, "short_name": "Fourth Wing.mobi"}],
        [kepub, {"id": 4, "short_name": "Onyx Storm.epub", "size": 2_000_000}],
        [{**epub, "size": 100}],
    ):
        with pytest.raises(FetchFailed):
            choose_file(files, "Fourth Wing")


@respx.mock
async def test_prowlarr_and_torbox(tmp_path):
    def release(title: str, category: int = 7020, **more: Any) -> dict[str, Any]:
        return {"guid": title, "title": title, "indexer": "Idx", "protocol": "torrent",
                "size": 2_000_000, "categories": [{"id": category}], "seeders": 5,
                "magnetUrl": "magnet:?xt=1", **more}  # fmt: skip

    search = respx.get("http://prowlarr:9696/api/v1/search").respond(
        json=[
            release("Rebecca Yarros - Fourth Wing [EPUB]"),
            release("Rebecca Yarros - Fourth Wing [M4B]"),
            release("Rebecca Yarros - Fourth Wing", 3030),
            release("Rebecca Yarros - Fourth Wing [PDF]"),
            release("Fourth Wing EPUB nzb", protocol="usenet"),
        ]
    )
    torbox = "https://api.torbox.app/v1/api/torrents"
    respx.post(f"{torbox}/createtorrent").respond(json={"success": True, "data": {"torrent_id": 7}})
    files = [{"id": 3, "short_name": "Fourth Wing.epub", "size": 2_000_000}]
    respx.get(f"{torbox}/mylist").mock(
        side_effect=[
            httpx.Response(200, json={"success": True, "data": {"id": 7, "progress": 0.5}}),
            httpx.Response(200, json={"success": True, "data": {
                "id": 7, "progress": 1, "download_present": True, "files": files}}),
        ]
    )  # fmt: skip
    link = respx.get(f"{torbox}/requestdl").respond(
        json={"success": True, "data": "https://cdn.example/f"}
    )
    respx.get("https://cdn.example/f").respond(content=make_epub())
    async with httpx.AsyncClient() as client:
        assert not ProwlarrProvider(client, "http://prowlarr:9696", "k", None).enabled
        provider = ProwlarrProvider(client, "http://prowlarr:9696", "k", "t", poll_seconds=0.01)
        later = asyncio.get_running_loop().time() + 30
        found = await provider.search(FOURTH_WING.variants()[0], later)
        params = search.calls[0].request.url.params
        assert (params["type"], params["categories"]) == ("book", "7020")
        verdicts = [evaluate(c, FOURTH_WING) for c in found]
        assert [v.rejected_reason for v in verdicts] == [
            None, "Audiobook", "Audiobook", "Wrong format: PDF",
        ]  # fmt: skip
        assert verdicts[0].candidate.score >= AUTO_PICK
        path = await provider.fetch(verdicts[0].candidate, tmp_path / "a.epub", ignore)
        assert path.read_bytes() == make_epub()
        assert link.calls[0].request.url.params["file_id"] == "3"


# == Jobs ======================================================================================


async def test_next_candidate_when_a_file_is_bad(db, tmp_path):
    artifacts = FakeArtifacts()

    async def check(path: Path):
        if path.read_bytes().endswith(b"three"):
            return Info()
        raise ArtifactError("BAD_FILE", "CRC")

    artifacts.info = check
    provider = FakeProvider(
        found=[candidate("one"), candidate("two"), candidate("three")],
        fetch={"one": FetchFailed("DOWNLOAD_STALLED", "stopped")},
    )
    service = make_service(db, tmp_path, provider, artifacts=artifacts)
    job, _ = await service.create_job(USER, "w_fw")
    job = await settle(service, job["id"])
    assert job["state"] == "READY_TO_SYNC"
    assert provider.fetched == ["one", "two", "three"]
    failures = [r["failure"] for r in db.all("SELECT failure FROM candidates ORDER BY id")]
    assert failures == ["DOWNLOAD_STALLED", "BAD_FILE", None]


async def test_stops_after_three_candidates(db, tmp_path):
    artifacts = FakeArtifacts()
    artifacts.info = ArtifactError("BAD_FILE", "CRC")
    provider = FakeProvider(found=[candidate(str(n)) for n in range(5)])
    service = make_service(db, tmp_path, provider, artifacts=artifacts)
    job, _ = await service.create_job(USER, "w_fw")
    job = await settle(service, job["id"])
    assert provider.fetched == ["0", "1", "2"]
    assert (job["state"], job["reason_code"], job["candidate_count"]) == (
        "NEEDS_PICK",
        "BAD_FILE",
        2,
    )
    assert job["actions"] == ["pick", "retry", "upload", "cancel"]
    choices = await service.list_candidates(USER, job["id"])
    assert choices["rejected_count"] == 3 and len(choices["items"]) == 2

    # A copy that the user picks is the only one that is tried.
    job = await service.pick(USER, job["id"], choices["items"][1]["id"])
    assert job["state"] == "QUEUED"
    job = await settle(service, job["id"])
    assert provider.fetched[3:] == ["4"]
    assert (job["state"], job["candidate_count"]) == ("NEEDS_PICK", 1)


async def test_fallback_queries_before_no_copies(db, tmp_path):
    add_work(db, "w_ed", "Educated", "Tara Westover", "A Memoir")
    empty, other = FakeProvider("shelfmark"), FakeProvider("gutenberg")
    service = make_service(db, tmp_path, empty, other)
    job, _ = await service.create_job(USER, "w_ed")
    job = await settle(service, job["id"])
    assert empty.queries == [
        ("Educated: A Memoir", "Tara Westover"), ("Educated", "Tara Westover"), ("Educated", None),
    ]  # fmt: skip
    assert (job["state"], job["reason_code"]) == ("FAILED", "NO_COPIES")
    assert job["reason"] == "No EPUB found in 2 sources."

    async def only_short(wanted: Wanted):
        short = wanted.search_title == "Educated"
        return [candidate(title="Educated", author="Tara Westover")] if short else []

    empty.found = only_short
    service.artifacts.info = Info(title="Educated", author="Tara Westover")
    job = await service.retry(USER, job["id"])
    assert (await settle(service, job["id"]))["state"] == "READY_TO_SYNC"


async def test_low_confidence_and_pick_mode(db, tmp_path):
    provider = FakeProvider(found=[candidate("box", title="Fourth Wing Box Set"),
                                   candidate("mp3", format="mp3")])  # fmt: skip
    service = make_service(db, tmp_path, provider)
    job, _ = await service.create_job(USER, "w_fw")
    job = await settle(service, job["id"])
    assert (job["state"], job["reason_code"]) == ("NEEDS_PICK", "LOW_CONFIDENCE")
    assert job["actions"] == ["pick", "cancel"]
    choices = await service.list_candidates(USER, job["id"])
    assert [c["warnings"] for c in choices["items"]] == [["box_set"]]
    assert choices["hidden"] == [{"title": "Fourth Wing", "reason": "Audiobook"}]

    await service.cancel(USER, job["id"])
    provider.found = [candidate("good")]
    job, created = await service.create_job(USER, "w_fw", "pick")
    assert created
    job = await settle(service, job["id"])
    assert (job["state"], provider.fetched) == ("NEEDS_PICK", [])
    assert (await service.list_candidates(USER, job["id"]))["items"][0]["recommended"] is True


async def test_wrong_book_and_use_anyway(db, tmp_path):
    artifacts = FakeArtifacts()
    artifacts.info = Info(title="Iron Flame")
    provider = FakeProvider(found=[candidate("only")])
    service = make_service(db, tmp_path, provider, artifacts=artifacts)
    job, _ = await service.create_job(USER, "w_fw")
    job = await settle(service, job["id"])
    assert (job["state"], job["reason_code"]) == ("FAILED", "WRONG_BOOK")
    assert job["reason"] == 'The file is "Iron Flame" by Rebecca Yarros.'
    assert job["actions"] == ["use_anyway"]
    job = await service.use_anyway(USER, job["id"])
    assert job["state"] == "CONVERTING"
    assert (await settle(service, job["id"]))["state"] == "READY_TO_SYNC"
    assert provider.fetched == ["only"]  # the same file, not a new download
    with pytest.raises(AcquireError) as error:
        await service.retry(USER, job["id"])
    assert error.value.status == 409


async def test_conversion_failure_keeps_the_epub(db, tmp_path):
    artifacts = FakeArtifacts()
    artifacts.converter = RuntimeError("kepubify is not installed")
    artifacts.cover = OSError("no cover")
    service = make_service(db, tmp_path, FakeProvider(found=[candidate()]), artifacts=artifacts)
    job, _ = await service.create_job(USER, "w_fw")
    assert (await settle(service, job["id"]))["state"] == "READY_TO_SYNC"
    item = db.one("SELECT * FROM library_items")
    assert item["kobo_sha"] == item["original_sha"]
    assert "standard EPUB" in item["warning"]


async def test_drm_and_disk_full(db, tmp_path):
    artifacts = FakeArtifacts()
    artifacts.info = ArtifactError("DRM", "sinf.xml")
    service = make_service(db, tmp_path, FakeProvider(found=[candidate()]), artifacts=artifacts)
    job, _ = await service.create_job(USER, "w_fw")
    job = await settle(service, job["id"])
    assert (job["state"], job["reason_code"], job["actions"]) == ("FAILED", "DRM", ["upload"])

    artifacts.info, artifacts.putter = Info(), OSError(errno.ENOSPC, "full")
    job = await service.retry(USER, job["id"])
    job = await settle(service, job["id"])
    assert (job["state"], job["reason_code"], job["actions"]) == ("FAILED", "DISK_FULL", ["retry"])
    # The good file is still there, so a retry does not download it again.
    artifacts.putter = None
    count = len(service.providers[0].fetched)
    job = await service.retry(USER, job["id"])
    assert (await settle(service, job["id"]))["state"] == "READY_TO_SYNC"
    assert len(service.providers[0].fetched) == count


async def test_replace_keeps_the_old_file_until_the_new_one_is_ready(db, tmp_path):
    item_id = put_item(db)
    artifacts = FakeArtifacts()
    artifacts.info = ArtifactError("BAD_FILE", "CRC")
    provider = FakeProvider(found=[candidate("a"), candidate("b")])
    service = make_service(db, tmp_path, provider, artifacts=artifacts)
    job = await service.replace_by_search(USER, item_id)
    assert job["replaces_item_id"] == item_id
    job = await settle(service, job["id"])
    assert job["state"] == "NEEDS_PICK"  # mode "pick"
    choices = (await service.list_candidates(USER, job["id"]))["items"]
    await service.pick(USER, job["id"], choices[0]["id"])
    job = await settle(service, job["id"])
    assert (job["state"], job["reason_code"]) == ("NEEDS_PICK", "BAD_FILE")
    old = db.one("SELECT * FROM library_items")
    assert (old["kobo_sha"], old["kobo_uuid"], old["file_generation"]) == ("old", "uuid-old", 1)

    artifacts.info = Info()
    await service.pick(USER, job["id"], choices[1]["id"])
    job = await settle(service, job["id"])
    assert (job["state"], job["library_item_id"]) == ("READY_TO_SYNC", item_id)
    new = db.one("SELECT * FROM library_items")
    assert new["kobo_sha"] != "old" and new["file_generation"] == 2
    assert new["kobo_uuid"] == f"uuid-{item_id}-2"


async def test_a_deleted_book_does_not_come_back(db, tmp_path):
    item_id = put_item(db)
    service = make_service(db, tmp_path, FakeProvider(found=[candidate()]))
    job = await service.replace_by_search(USER, item_id, "auto")
    db.run("UPDATE library_items SET deleted_at = 1")
    assert (await settle(service, job["id"]))["state"] == "CANCELLED"
    assert db.one("SELECT file_generation FROM library_items")[0] == 1


async def test_keep_looking_retries_daily_for_30_days(db, tmp_path):
    clock, provider = Clock(), FakeProvider()
    service = make_service(db, tmp_path, provider, clock=clock)
    job, _ = await service.create_job(USER, "w_fw")
    job = await settle(service, job["id"])
    job = await service.set_keep_looking(USER, job["id"], True)
    assert job["keep_looking_until"] is not None and job["state"] == "FAILED"
    clock.now += DAY - MINUTE
    await service.watchdog_tick()
    assert (await service.get_job(USER, job["id"]))["state"] == "FAILED"  # visible as failed
    searches = 0
    for _ in range(40):
        clock.now += DAY + MINUTE
        await service.watchdog_tick()
        if (await service.get_job(USER, job["id"]))["state"] == "QUEUED":
            searches += 1
            await settle(service, job["id"])
    assert 28 <= searches <= 30
    assert (await service.get_job(USER, job["id"]))["keep_looking_until"] is None

    await service.set_keep_looking(USER, job["id"], True)
    provider.found = [candidate()]
    clock.now += DAY
    await service.watchdog_tick()
    job = await settle(service, job["id"])
    assert (job["state"], job["keep_looking_until"]) == ("READY_TO_SYNC", None)


async def test_cancel_stops_the_running_task(db, tmp_path):
    stopped = asyncio.Event()

    async def hang(*_):
        try:
            await asyncio.sleep(3600)
        finally:
            stopped.set()

    service = make_service(db, tmp_path, FakeProvider(found=[candidate()], fetch=hang))
    job, _ = await service.create_job(USER, "w_fw")
    await service.dispatch_tick()
    while (await service.get_job(USER, job["id"]))["state"] != "DOWNLOADING":
        await asyncio.sleep(0.01)
    job = await service.cancel(USER, job["id"])
    assert job["state"] == "CANCELLED"
    await asyncio.wait_for(stopped.wait(), 1)
    assert (await service.cancel(USER, job["id"]))["state"] == "CANCELLED"  # safe to repeat
    assert service._runs == {}


async def test_progress_is_saved(db, tmp_path):
    gate = asyncio.Event()

    async def slow(c, dest, progress):
        await progress(500, 1000, text="Now downloading")
        await gate.wait()

    service = make_service(db, tmp_path, FakeProvider(found=[candidate()], fetch=slow))
    job, _ = await service.create_job(USER, "w_fw")
    await service.dispatch_tick()
    while (job := await service.get_job(USER, job["id"]))["progress"] is None:
        await asyncio.sleep(0.01)
    assert (job["progress"], job["bytes_done"], job["bytes_total"]) == (0.5, 500, 1000)
    assert job["status_text"] == "Now downloading" and job["progress_at"]
    gate.set()
    assert (await settle(service, job["id"]))["state"] == "READY_TO_SYNC"


async def test_an_upload_goes_into_the_open_job(db, tmp_path):
    artifacts = FakeArtifacts()
    artifacts.info = ArtifactError("BAD_FILE", "CRC")
    provider = FakeProvider(found=[candidate("box", title="Fourth Wing Box Set")])
    service = make_service(db, tmp_path, provider, artifacts=artifacts)
    job, _ = await service.create_job(USER, "w_fw")
    await settle(service, job["id"])

    async def upload():
        path = service.upload_dir / "x"
        path.write_bytes(b"PK\x03\x04mine")
        return await service.add_upload(USER, path, "mine.epub", work_id="w_fw")

    again = await upload()
    assert (again["id"], again["state"]) == (job["id"], "CONVERTING")
    failed = await settle(service, job["id"])
    # A bad upload does not lose the copies that were found before.
    assert (failed["state"], failed["candidate_count"]) == ("NEEDS_PICK", 1)
    assert "pick" in failed["actions"]
    artifacts.info = Info()
    await upload()
    assert (await settle(service, job["id"]))["state"] == "READY_TO_SYNC"
    assert provider.fetched == []


async def test_an_upload_without_a_target_finds_the_work_and_never_makes_a_copy(db, tmp_path):
    service = make_service(db, tmp_path)

    async def upload():
        path = service.upload_dir / "x"
        path.write_bytes(b"PK\x03\x04same")
        job = await service.add_upload(USER, path, "some_file.epub")
        return await settle(service, job["id"])

    first, second = await upload(), await upload()
    assert first["work"]["id"] == "w_fw" and first["title"] == "Fourth Wing"
    assert first["library_item_id"] == second["library_item_id"]
    assert db.one("SELECT count(*) FROM library_items")[0] == 1


# == Deadlines =================================================================================


async def test_watchdog_queued(db, tmp_path):
    clock = Clock()
    service = make_service(db, tmp_path, FakeProvider(), clock=clock)
    job, _ = await service.create_job(USER, "w_fw")  # and no dispatcher runs
    clock.now += 5 * MINUTE - 1
    await service.watchdog_tick()
    assert (await service.get_job(USER, job["id"]))["state"] == "QUEUED"
    clock.now += 1
    await service.watchdog_tick()
    job = await service.get_job(USER, job["id"])
    assert (job["state"], job["reason_code"]) == ("FAILED", "WORKER_STALLED")
    assert not (await service.health())["ok"]


@pytest.mark.parametrize(
    ("scores", "state", "code"),
    [
        ([95], "DOWNLOADING", None),
        ([60], "NEEDS_PICK", "LOW_CONFIDENCE"),
        ([], "FAILED", "SOURCE_DOWN"),
    ],
)
async def test_watchdog_searching(db, tmp_path, scores, state, code):
    clock = Clock()
    service = make_service(db, tmp_path, FakeProvider(), clock=clock)
    pending = json.dumps([{"name": "shelfmark", "result": "pending", "message": None}])
    put_job(db, "SEARCHING", T0, deadline_at=T0 + 90_000, providers=pending)
    for number, score in enumerate(scores):
        put_candidate(db, str(number), score)
    clock.now += 90_000
    await service.watchdog_tick()
    job = await service.get_job(USER, "j_1")
    assert (job["state"], job["reason_code"]) == (state, code)


async def test_watchdog_downloading(db, tmp_path):
    clock = Clock()
    service = make_service(db, tmp_path, FakeProvider(), clock=clock)
    first, second = put_candidate_job(db)
    clock.now += 5 * MINUTE
    await service.watchdog_tick()
    row = db.one("SELECT * FROM jobs")
    assert (row["state"], row["candidate_id"], row["attempts"]) == ("DOWNLOADING", second, 1)
    assert row["deadline_at"] == clock.now + 5 * MINUTE
    clock.now += 5 * MINUTE
    await service.watchdog_tick()
    job = await service.get_job(USER, "j_1")
    # A stalled copy can still be picked by hand.
    assert (job["state"], job["reason_code"], job["candidate_count"]) == (
        "NEEDS_PICK", "DOWNLOAD_STALLED", 2,
    )  # fmt: skip
    assert first != second


def put_candidate_job(db: InlineDb) -> tuple[int, int]:
    put_job(db, "DOWNLOADING", T0, deadline_at=T0 + 5 * MINUTE)
    first, second = put_candidate(db, "a"), put_candidate(db, "b")
    db.run("UPDATE jobs SET candidate_id = ?", first)
    return first, second


async def test_watchdog_converting(db, tmp_path):
    clock = Clock()
    service = make_service(db, tmp_path, clock=clock)
    put_job(db, "CONVERTING", T0, deadline_at=T0 + 3 * MINUTE, origin="upload")
    book = service._book("j_1")
    book.parent.mkdir(parents=True)
    book.write_bytes(b"PK\x03\x04")
    clock.now += 3 * MINUTE
    await service.watchdog_tick()
    job = await service.get_job(USER, "j_1")
    assert (job["state"], job["reason_code"]) == ("FAILED", "WORKER_STALLED")
    # The file is still there, so a retry continues with it.
    await service.retry(USER, "j_1")
    assert (await settle(service, "j_1"))["state"] == "READY_TO_SYNC"


async def test_watchdog_serves_the_validated_epub_when_conversion_hangs(db, tmp_path):
    clock, artifacts, events = Clock(), FakeArtifacts(), Events()

    async def hang():
        await asyncio.sleep(3600)

    artifacts.converter = hang
    service = make_service(db, tmp_path, FakeProvider(found=[candidate()]), clock=clock,
                           artifacts=artifacts, events=events)  # fmt: skip
    job, _ = await service.create_job(USER, "w_fw")
    await service.dispatch_tick()
    while not (service._runs[job["id"]].validated and artifacts.validated):
        await asyncio.sleep(0.01)
    clock.now += 3 * MINUTE + 10
    await service.watchdog_tick()
    job = await service.get_job(USER, job["id"])
    assert job["state"] == "READY_TO_SYNC"
    item = db.one("SELECT * FROM library_items")
    assert item["original_sha"] == item["kobo_sha"] and "standard EPUB" in item["warning"]
    assert events.items == [item["id"]]


async def test_watchdog_settles_a_job_even_when_its_own_logic_fails(db, tmp_path, monkeypatch):
    clock = Clock()
    service = make_service(db, tmp_path, clock=clock)
    put_job(db, "SEARCHING", T0)
    monkeypatch.setattr(service, "_decide", lambda *_: 1 / 0)
    clock.now += 2 * MINUTE
    await service.watchdog_tick()
    assert (await service.get_job(USER, "j_1"))["state"] == "FAILED"


def test_download_that_never_ends_is_stopped_after_45_minutes(tmp_path):
    async def trickle(c, dest, progress):
        done = 0
        while True:
            done += 1
            await progress(done, 10_000_000)
            await asyncio.sleep(30)

    async def main(loop: VirtualLoop):
        db = InlineDb()
        seed(db)
        provider = FakeProvider(
            found=[candidate("slow"), candidate("good")], fetch={"slow": trickle}
        )
        service = make_service(
            db, tmp_path, provider, clock=loop.clock, limits=Limits(min_free_bytes=0)
        )
        await service.start()
        start = loop.clock()
        job, _ = await service.create_job(USER, "w_fw")
        while (job := await service.get_job(USER, job["id"]))["state"] in ACTIVE:
            await asyncio.sleep(5)
        await service.stop()
        return job, loop.clock() - start, provider.fetched

    job, spent, fetched = run_virtual(main)
    assert job["state"] == "READY_TO_SYNC" and fetched == ["slow", "good"]
    assert 45 * MINUTE <= spent <= 46 * MINUTE


def test_a_long_download_does_not_stall_other_books(tmp_path):
    async def forever(c, dest, progress):
        await asyncio.sleep(10**6)

    async def main(loop: VirtualLoop):
        db = InlineDb()
        seed(db)
        provider = FakeProvider(found=[candidate("slow")], fetch=forever)
        service = make_service(
            db, tmp_path, provider, clock=loop.clock, limits=Limits(min_free_bytes=0)
        )
        await service.start()
        await service.create_job(USER, "w_fw")
        await asyncio.sleep(5)
        provider.fetcher = None
        job, _ = await service.create_job(OTHER, "w_fw")
        await asyncio.sleep(5)
        state = (await service.get_job(OTHER, job["id"]))["state"]
        await service.stop()
        return state

    assert run_virtual(main) == "READY_TO_SYNC"


# == Restart ===================================================================================


@pytest.mark.parametrize("state", ACTIVE)
async def test_restart_recovery(db, tmp_path, state):
    clock = Clock()
    service = make_service(db, tmp_path, FakeProvider(), clock=clock)
    put_job(db, state, T0, deadline_at=T0 + 1)
    clock.now += DAY  # the server was off
    for restart in range(1, 4):
        await db.run_write(service._recover)
        row = db.one("SELECT * FROM jobs")
        assert row["state"] == "QUEUED"
        assert row["restarts"] == (0 if state == "QUEUED" else restart)
        assert row["deadline_at"] == clock.now + 5 * MINUTE
        db.run("UPDATE jobs SET state = ?", state)
    await db.run_write(service._recover)
    row = db.one("SELECT * FROM jobs")
    if state == "QUEUED":  # waiting is not a crash
        assert row["state"] == "QUEUED"
    else:
        assert (row["state"], row["reason_code"]) == ("FAILED", "INTERRUPTED")


async def test_restart_continues_the_same_step(db, tmp_path):
    provider = FakeProvider()
    service = make_service(db, tmp_path, provider)
    first, second = put_candidate_job(db)
    db.run("UPDATE jobs SET candidate_id = ?", second)
    await db.run_write(service._recover)
    assert (await settle(service, "j_1"))["state"] == "READY_TO_SYNC"
    assert (provider.queries, provider.fetched) == ([], ["b"])
    assert first != second


async def test_start_and_stop(db, tmp_path):
    put_job(db, "DOWNLOADING", T0)
    db.run("UPDATE jobs SET candidate_id = ?", put_candidate(db, "a"))
    orphan = tmp_path / "incoming" / "j_gone"
    orphan.mkdir(parents=True)
    service = make_service(db, tmp_path, FakeProvider(), events=BrokenEvents())
    await service.start()
    for _ in range(200):
        await asyncio.sleep(0.01)
        if (await service.get_job(USER, "j_1"))["state"] == "READY_TO_SYNC":
            break
    assert (await service.health())["ok"]
    # The watchdog starts a dead dispatcher again.
    service._loops["dispatcher"].cancel()
    await asyncio.sleep(0.02)
    await service.watchdog_tick()
    assert not service._loops["dispatcher"].done()
    await service.stop()
    assert not orphan.exists()
    assert (await service.get_job(USER, "j_1"))["state"] == "READY_TO_SYNC"


# == Property: no job hangs ====================================================================


async def _hang(*_):
    await asyncio.sleep(10**9)


async def _stubborn(*_):
    """Swallows cancellation, like a library with a broad `except`."""
    for _ in range(8):
        try:
            await asyncio.sleep(10**9)
        except asyncio.CancelledError:
            pass


async def _cancels_itself(*_):
    raise asyncio.CancelledError


async def _slow(*_):
    await asyncio.sleep(70)


async def _trickle(c, dest, progress):
    done = 0
    while True:
        done += 1
        await progress(done, None, text=f"part {done}")
        await asyncio.sleep(200)


async def _repeat(c, dest, progress):
    while True:  # activity, but no progress
        await progress(1, 100)
        await asyncio.sleep(10)


async def _web_page(c, dest, progress):
    dest.write_bytes(b"<html>")


async def _elsewhere(c, dest, progress):
    return Path("/etc/hostname")


async def _no_file(c, dest, progress):
    return dest


async def _good_search(wanted):
    return [candidate("a"), candidate("b"), candidate("c"), candidate("d")]


async def _weak_search(wanted):
    return [candidate("box", title="Fourth Wing Box Set"), candidate("mp3", format="mp3")]


async def _empty_search(wanted):
    return []


async def _slow_search(wanted):
    await asyncio.sleep(70)
    return [candidate("late")]


async def _junk_search(wanted):
    return [None, 3]


BREAKS = [_hang, _stubborn, _cancels_itself, RuntimeError("boom"), OSError(errno.ENOSPC, "full")]
SEARCHES = [_good_search, _weak_search, _empty_search, _slow_search, _junk_search,
            ProviderUnavailable("down"), TimeoutError(), *BREAKS]  # fmt: skip
FETCHES = [None, _slow, _trickle, _repeat, _web_page, _elsewhere, _no_file,
           ProviderUnavailable("down"), FetchFailed("BAD_FILE", "bad"), *BREAKS]  # fmt: skip
CHECKS = [Info(), Info(title="Iron Flame"), Info(is_kepub=True), Info(fixed_layout=True),
          ArtifactError("BAD_FILE", "bad"), ArtifactError("DRM", "drm"), *BREAKS]  # fmt: skip
STEPS = [None, None, _slow, *BREAKS]


@dataclass
class Start:
    state: str
    restarts: int
    mode: str
    age: int
    candidates: int
    has_book: bool
    origin: str


starts = st.builds(
    Start,
    state=st.sampled_from(ACTIVE),
    restarts=st.integers(0, 3),
    mode=st.sampled_from(["auto", "auto", "pick"]),
    age=st.integers(0, 10 * MINUTE),
    candidates=st.integers(0, 3),
    has_book=st.booleans(),
    origin=st.sampled_from(["request", "upload"]),
)

# QUEUED, SEARCHING, three downloads and conversions, and a watchdog delay for each step.
LONGEST = (5 + 1.5 + 3 * (45 + 3)) * 60 + 9 * 20


@settings(max_examples=250, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    jobs=st.lists(starts, min_size=1, max_size=4),
    searches=st.lists(st.sampled_from(SEARCHES), min_size=0, max_size=3),
    fetches=st.lists(st.sampled_from(FETCHES), min_size=4, max_size=4),
    check=st.sampled_from(CHECKS),
    converter=st.sampled_from(["v5", "v5", _slow, *BREAKS]),
    putter=st.sampled_from(STEPS),
    cover=st.sampled_from(STEPS),
    events=st.sampled_from([Events, BrokenEvents]),
    dispatcher_dead=st.booleans(),
    kills=st.lists(st.integers(1, 4000), max_size=2),
)
def test_every_job_settles_inside_its_deadline(
    jobs, searches, fetches, check, converter, putter, cover, events, dispatcher_dead, kills
):
    folder = Path(tempfile.mkdtemp(prefix="acquire-"))

    def build(db: InlineDb, loop: VirtualLoop) -> AcquisitionService:
        artifacts = FakeArtifacts()
        artifacts.info, artifacts.converter = check, converter
        artifacts.putter, artifacts.cover = putter, cover
        actions = dict(zip(["a", "b", "c", "late"], fetches, strict=True))
        names = ["shelfmark", "gutenberg", "prowlarr"]
        providers = [FakeProvider(n, s, actions) for n, s in zip(names, searches, strict=False)]
        service = make_service(db, folder, *providers, artifacts=artifacts, events=events(),
                               clock=loop.clock, limits=Limits(min_free_bytes=0))  # fmt: skip
        if dispatcher_dead:

            async def dead() -> None:
                await asyncio.sleep(10**9)

            service.dispatch_tick = dead
        return service

    async def main(loop: VirtualLoop) -> None:
        db = InlineDb()
        seed(db)
        service = build(db, loop)
        for number, start in enumerate(jobs):
            job_id, work = f"j_{number}", f"w_{number}"
            add_work(db, work, "Fourth Wing", "Rebecca Yarros")
            then = T0 - start.age
            put_job(db, start.state, then, job_id=job_id, work_id=work, restarts=start.restarts,
                    mode=start.mode, origin=start.origin, deadline_at=then + MINUTE)  # fmt: skip
            refs = "abc"[: start.candidates]
            ids = [put_candidate(db, ref, job_id=job_id) for ref in refs]
            if ids and start.state != "SEARCHING":
                db.run("UPDATE jobs SET candidate_id = ? WHERE id = ?", ids[0], job_id)
            if start.has_book:
                service._book(job_id).parent.mkdir(parents=True)
                service._book(job_id).write_bytes(b"PK\x03\x04book")
        await service.start()
        kill_at = sorted(loop.time() + k for k in kills)
        last_start = loop.time()

        while active := db.all(
            "SELECT * FROM jobs WHERE state IN ('QUEUED','SEARCHING','DOWNLOADING','CONVERTING')"
        ):
            for job in active:  # the watchdog is never later than one tick
                assert job["deadline_at"] >= loop.clock() - 17_000, dict(job)
            assert loop.time() - last_start <= LONGEST, [dict(job) for job in active]
            await asyncio.sleep(9)
            if kill_at and loop.time() >= kill_at[0]:
                kill_at.pop(0)
                await service.stop()
                service = build(db, loop)
                await service.start()
                last_start = loop.time()

        for number in range(len(jobs)):
            job = await service.get_job(USER, f"j_{number}")
            if job["state"] in ("FAILED", "NEEDS_PICK"):
                assert job["reason_code"] and job["reason"] and job["actions"], job
                assert job["state"] == "FAILED" or job["candidate_count"] > 0
            else:
                assert job["state"] == "READY_TO_SYNC" and job["library_item_id"], job
        # Late tasks of settled jobs must not change them.
        before = [tuple(row) for row in db.all("SELECT * FROM jobs ORDER BY id")]
        await asyncio.sleep(600)
        assert [tuple(row) for row in db.all("SELECT * FROM jobs ORDER BY id")] == before
        await service.stop()

    try:
        run_virtual(main)
    finally:
        shutil.rmtree(folder, ignore_errors=True)


# == Drop folder ===============================================================================


async def test_drop_folder(db, tmp_path):
    drop = tmp_path / "drop"
    drop.mkdir()
    artifacts = FakeArtifacts()

    async def check(path: Path):
        if b"bad" in path.read_bytes():
            raise ArtifactError("BAD_FILE", "CRC")
        return Info(title="Dropped Book", author="Someone")

    artifacts.info = check
    service = make_service(db, tmp_path / "data", artifacts=artifacts)
    watcher = DropFolder(service, drop)
    good = drop / "good.epub"
    good.write_bytes(b"PK\x03\x04half")
    (drop / "bad.epub").write_bytes(b"PK\x03\x04bad")
    (drop / "doc.pdf").write_bytes(b"%PDF-1.7")
    (drop / "copying.epub.part").write_bytes(b"PK")
    (drop / ".hidden.epub").write_bytes(b"PK\x03\x04")
    (drop / "link.epub").symlink_to("/etc/hostname")
    (drop / "folder").mkdir()

    def jobs() -> list[str]:
        return [row["title"] for row in db.all("SELECT title FROM jobs ORDER BY title")]

    await watcher.tick()
    assert jobs() == []  # one look is not enough
    good.write_bytes(b"PK\x03\x04half and the rest")
    await watcher.tick()
    assert jobs() == ["bad"]  # "good" changed between the two looks
    await watcher.tick()
    assert jobs() == ["bad", "good"]
    await watcher.tick()
    assert len(jobs()) == 2 and good.exists()  # the file moves only when the job is done
    for row in db.all("SELECT id FROM jobs"):
        await settle(service, row["id"])
    # A new watcher, as after a restart, finds the same jobs and imports nothing again.
    watcher = DropFolder(service, drop)
    await watcher.tick()
    await watcher.tick()
    assert (drop / ".done" / "good.epub").read_bytes().endswith(b"the rest")
    assert sorted(p.name for p in (drop / ".rejected").iterdir()) == [
        "bad.epub", "bad.epub.txt", "doc.pdf", "doc.pdf.txt",
    ]  # fmt: skip
    assert "PDF" in (drop / ".rejected" / "doc.pdf.txt").read_text()
    assert "damaged" in (drop / ".rejected" / "bad.epub.txt").read_text()
    left = sorted(p.name for p in drop.iterdir() if p.name not in (".done", ".rejected"))
    assert left == [".hidden.epub", "copying.epub.part", "folder", "link.epub"]
    assert db.one("SELECT count(*) FROM jobs")[0] == 2
    assert db.one("SELECT title FROM library_items")[0] == "Dropped Book"

    # The same name again does not overwrite the first file.
    good.write_bytes(b"PK\x03\x04other")
    for _ in range(3):
        await watcher.tick()
        for row in db.all("SELECT id FROM jobs"):
            await settle(service, row["id"])
    await watcher.tick()
    assert (drop / ".done" / "good (2).epub").exists()


# == Routes ====================================================================================


@pytest.fixture
async def api(db, tmp_path):
    service = make_service(db, tmp_path, FakeProvider(found=[candidate("a"), candidate("b")]))
    user = SimpleNamespace(id=USER)
    app = FastAPI()
    app.include_router(
        create_acquire_router(lambda: service, lambda: user, max_upload_bytes=100_000)
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test/api") as client:
        yield SimpleNamespace(client=client, service=service, user=user, db=db)


async def test_post_jobs_is_idempotent(api):
    first = await api.client.post("/jobs", json={"work_id": "w_fw", "mode": "auto"})
    second = await api.client.post("/jobs", json={"work_id": "w_fw"})
    assert (first.status_code, second.status_code) == (201, 200)
    job = first.json()
    assert job["id"] == second.json()["id"] and job["state"] == "QUEUED"
    assert set(job) == {
        "id", "origin", "work", "title", "state", "progress", "bytes_done", "bytes_total",
        "state_changed_at", "progress_at", "status_text", "reason_code", "reason", "actions",
        "candidate_count", "replaces_item_id", "library_item_id", "providers",
        "keep_looking_until", "created_at", "updated_at", "now",
    }  # fmt: skip
    assert job["work"]["authors"] == [{"id": "Rebecca Yarros", "name": "Rebecca Yarros"}]
    # At the same time, also only one job.
    answers = await asyncio.gather(
        *(api.client.post("/jobs", json={"work_id": "w_fw"}) for _ in range(5))
    )
    assert {a.status_code for a in answers} == {200}
    # And when the book is ready, a late repeat does not start again.
    await settle(api.service, job["id"])
    late = await api.client.post("/jobs", json={"work_id": "w_fw"})
    assert (late.status_code, late.json()["state"]) == (200, "READY_TO_SYNC")

    missing = await api.client.post("/jobs", json={"work_id": "nope"})
    assert missing.status_code == 404
    assert missing.json()["error"] == {
        "code": "NOT_FOUND", "message": "This book does not exist.", "retryable": False,
        "details": {},
    }  # fmt: skip
    invalid = await api.client.post("/jobs", json={"mode": "auto"})
    assert (invalid.status_code, invalid.json()["error"]["code"]) == (422, "INVALID_REQUEST")
    api.db.run("INSERT INTO work_aliases VALUES ('w_old', 'w_fw')")
    alias = await api.client.post("/jobs", json={"work_id": "w_old"})
    assert alias.json()["id"] == job["id"]


async def test_job_lists_and_ownership(api):
    for number in range(60):
        put_job(api.db, "CANCELLED", T0 + number, job_id=f"j_{number:03}")
    put_job(api.db, "FAILED", T0 + 100, job_id="j_failed")
    page = (await api.client.get("/jobs")).json()
    assert len(page["items"]) == 50 and page["now"].endswith("Z")
    rest = (await api.client.get("/jobs", params={"cursor": page["next_cursor"]})).json()
    assert len(rest["items"]) == 11 and rest["next_cursor"] is None
    assert not {j["id"] for j in page["items"]} & {j["id"] for j in rest["items"]}
    active = (await api.client.get("/jobs", params={"active": "true"})).json()
    assert [j["id"] for j in active["items"]] == ["j_failed"]
    assert (await api.client.get("/jobs", params={"cursor": "%%%"})).status_code == 400
    assert (await api.client.get("/jobs/j_failed")).json()["state"] == "FAILED"

    api.user.id = OTHER
    assert (await api.client.get("/jobs")).json()["items"] == []
    for method, path, body in (
        ("GET", "", None), ("GET", "/candidates", None), ("POST", "/pick", {"candidate_id": 1}),
        ("POST", "/retry", None), ("POST", "/use-anyway", None), ("POST", "/cancel", None),
        ("PUT", "/keep-looking", {"enabled": True}),
    ):  # fmt: skip
        answer = await api.client.request(method, f"/jobs/j_failed{path}", json=body)
        assert answer.status_code == 404, path


async def test_job_actions(api):
    job = (await api.client.post("/jobs", json={"work_id": "w_fw", "mode": "pick"})).json()
    path = f"/jobs/{job['id']}"
    await settle(api.service, job["id"])
    choices = (await api.client.get(f"{path}/candidates")).json()
    assert set(choices) == {"items", "hidden", "rejected_count"}
    first = choices["items"][0]
    assert set(first) == {
        "id", "provider", "source_label", "title", "author", "format", "size_bytes", "language",
        "score", "recommended", "warnings",
    }  # fmt: skip
    assert [c["recommended"] for c in choices["items"]] == [True, False]

    assert (await api.client.post(f"{path}/use-anyway")).status_code == 409
    assert (await api.client.post(f"{path}/pick", json={"candidate_id": 999})).status_code == 404
    api.db.run("UPDATE candidates SET rejected_reason = 'gone' WHERE id = ?", first["id"])
    gone = await api.client.post(f"{path}/pick", json={"candidate_id": first["id"]})
    assert (gone.status_code, gone.json()["error"]["code"]) == (409, "CANDIDATE_UNAVAILABLE")

    looking = await api.client.put(f"{path}/keep-looking", json={"enabled": True})
    assert looking.json()["keep_looking_until"] is not None
    looking = await api.client.put(f"{path}/keep-looking", json={"enabled": False})
    assert looking.json()["keep_looking_until"] is None

    retried = await api.client.post(f"{path}/retry")
    assert (retried.status_code, retried.json()["state"]) == (200, "QUEUED")
    assert (await api.client.post(f"{path}/retry")).status_code == 200  # safe to repeat
    await settle(api.service, job["id"])
    second = (await api.client.get(f"{path}/candidates")).json()["items"][1]
    picked = await api.client.post(f"{path}/pick", json={"candidate_id": second["id"]})
    assert picked.json()["state"] == "QUEUED"
    twice = await api.client.post(f"{path}/pick", json={"candidate_id": second["id"]})
    assert twice.status_code == 200
    assert (await settle(api.service, job["id"]))["state"] == "READY_TO_SYNC"
    for action in ("retry", "cancel", "use-anyway"):
        answer = await api.client.post(f"{path}/{action}")
        assert (answer.status_code, answer.json()["error"]["code"]) == (409, "WRONG_STATE")


async def test_activity(api):
    empty = (await api.client.get("/activity")).json()
    assert empty == {"now": "2026-02-02T02:40:00Z", "active": [], "events": []}
    job = (await api.client.post("/jobs", json={"work_id": "w_fw"})).json()
    await settle(api.service, job["id"])
    data = (await api.client.get("/activity")).json()
    assert data["now"] == "2026-02-02T02:40:00Z"
    assert [j["state"] for j in data["active"]] == ["READY_TO_SYNC"]
    assert data["events"][0] == {
        "at": "2026-02-02T02:40:00Z", "job_id": job["id"], "title": "Fourth Wing",
        "state": "READY_TO_SYNC", "message": "Ready. Tap Sync on your Kobo.",
    }  # fmt: skip
    api.db.run("UPDATE library_items SET on_kobo = 0")  # it no longer waits for the Kobo
    assert (await api.client.get("/activity")).json()["active"] == []
    api.service.clock.now += 31 * DAY
    assert (await api.client.get("/activity")).json()["events"] == []


async def test_a_failed_job_leaves_activity_when_a_newer_one_starts(api):
    put_job(api.db, "FAILED", T0 - MINUTE, job_id="j_old", keep_looking_until=T0 + DAY)
    created = await api.client.post("/jobs", json={"work_id": "w_fw"})
    assert created.status_code == 201
    active = (await api.client.get("/activity")).json()["active"]
    assert [j["id"] for j in active] == [created.json()["id"]]
    assert api.db.one("SELECT keep_looking_until FROM jobs WHERE id = 'j_old'")[0] is None
    # The old job cannot come back beside the new one.
    assert (await api.client.post("/jobs/j_old/retry")).status_code == 409


async def test_uploads(api):
    async def send(content: bytes, name: str = "Dune.epub", path: str = "/uploads", **data: str):
        return await api.client.post(path, files={"file": (name, content)}, data=data)

    good = b"PK\x03\x04" + b"x" * 1000
    answer = await send(good, "../../some_Dune.kepub.epub")
    job = answer.json()
    assert (answer.status_code, job["state"], job["origin"]) == (202, "CONVERTING", "upload")
    assert job["title"] == "some Dune" and job["actions"] == ["cancel"]
    assert (await settle(api.service, job["id"]))["state"] == "READY_TO_SYNC"

    for content, name, status, code in (
        (b"%PDF-1.7 x", "book.epub", 415, "PDF"),
        (b"PK\x03\x04", "book.pdf", 415, "PDF"),
        (b"<html>", "book.epub", 415, "NOT_EPUB"),
        (b"", "book.epub", 422, "EMPTY_FILE"),
        (b"PK\x03\x04" + b"x" * 100_000, "book.epub", 413, "TOO_LARGE"),
        (b"PK\x03\x04" + b"x" * 500_000, "book.epub", 413, "TOO_LARGE"),
    ):
        answer = await send(content, name)
        assert (answer.status_code, answer.json()["error"]["code"]) == (status, code)

    async def endless():
        yield b'--b\r\nContent-Disposition: form-data; name="file"; filename="a.epub"\r\n\r\nPK\x03\x04'
        for _ in range(10_000):
            yield b"x" * 10_000
        raise AssertionError("the server must stop reading")

    multipart = {"content-type": "multipart/form-data; boundary=b"}
    answer = await api.client.post("/uploads", content=endless(), headers=multipart)
    assert answer.status_code == 413
    assert (await api.client.post("/uploads", json={})).status_code == 415
    broken = await api.client.post("/uploads", content=b"--x", headers=multipart)
    assert broken.status_code in (400, 422)
    assert (await send(good, work_id="nope")).status_code == 404
    assert list(api.service.upload_dir.iterdir()) == []  # nothing is left behind


async def test_upload_for_a_work_checks_the_identity(api):
    api.service.artifacts.info = Info(title="Iron Flame")
    files = {"file": ("x.epub", b"PK\x03\x04")}
    job = (await api.client.post("/uploads", files=files, data={"work_id": "w_fw"})).json()
    assert job["work"]["id"] == "w_fw"
    job = await settle(api.service, job["id"])
    assert (job["reason_code"], job["actions"]) == ("WRONG_BOOK", ["use_anyway"])
    answer = await api.client.post(f"/jobs/{job['id']}/use-anyway")
    assert answer.json()["state"] == "CONVERTING"
    assert (await settle(api.service, job["id"]))["state"] == "READY_TO_SYNC"


async def test_replace_route(api):
    item_id = put_item(api.db)
    path = f"/library/{item_id}/replace"
    search = await api.client.post(path, json={"mode": "pick"})
    assert (search.status_code, search.json()["replaces_item_id"]) == (202, item_id)
    again = await api.client.post(path, json={"mode": "pick"})
    assert again.json()["id"] == search.json()["id"]
    await settle(api.service, search.json()["id"])

    answer = await api.client.post(path, files={"file": ("new.epub", b"PK\x03\x04new")})
    assert (answer.status_code, answer.json()["state"]) == (202, "CONVERTING")
    assert api.db.one("SELECT kobo_uuid FROM library_items")[0] == "uuid-old"
    await settle(api.service, answer.json()["id"])
    row = api.db.one("SELECT kobo_uuid, file_generation FROM library_items")
    assert tuple(row) == (f"uuid-{item_id}-2", 2)

    assert (await api.client.post(path, json={"mode": "x"})).status_code == 422
    assert (await api.client.post("/library/999/replace", json={})).status_code == 404
    api.user.id = OTHER
    assert (await api.client.post(path, json={})).status_code == 404


# == With the real database and artifact store =================================================


async def test_with_the_real_database_store_and_event_bus(tmp_path):
    store_module = pytest.importorskip("app.artifacts.store")
    from app.config import Settings
    from app.db import Database
    from app.events import EventBus

    tool = tmp_path / "kepubify"
    tool.write_text(
        '#!/bin/sh\n[ "$1" = --version ] && { echo "kepubify v5.1.0"; exit 0; }\n'
        'cp "$3" "$2" && printf "\\0" >> "$2"\n'
    )
    tool.chmod(0o755)
    config = Settings(_env_file=None, data_dir=tmp_path / "data", kepubify_path=str(tool),
                      shelfmark_url=SHELF, shelfmark_api_key="secret")  # fmt: skip
    real = Database(config.db_path)
    real.migrate()
    with real.write() as conn:
        shim = InlineDb.__new__(InlineDb)
        shim.conn = conn
        seed(shim)

    with respx.mock(assert_all_called=False) as router:
        fake = FakeShelfmark(router)
        router.get(CATALOG_URL).respond(503)
        async with httpx.AsyncClient() as client:
            store = store_module.ArtifactStore(config)
            service = create_service(config, real, client, store, EventBus(), limits=FAST)
            assert [p.name for p in service.providers if p.enabled] == ["gutenberg", "shelfmark"]
            await service.start()

            async def wait(job_id: str) -> dict[str, Any]:
                for _ in range(1000):
                    job = await service.get_job(USER, job_id)
                    if job["state"] not in ACTIVE:
                        return job
                    await asyncio.sleep(0.01)
                raise AssertionError(job)

            job, _ = await service.create_job(USER, "w_fw")
            fake.states = ["complete"]
            job = await wait(job["id"])
            assert job["state"] == "READY_TO_SYNC", job
            assert service.job_event(USER, job["id"])["state"] == "READY_TO_SYNC"

            def item() -> dict[str, Any]:
                with real.read() as conn:
                    row = conn.execute("SELECT * FROM library_items").fetchone()
                    return dict(row)

            old = item()
            assert old["original_sha"] == hashlib.sha256(fake.file).hexdigest()
            assert old["kobo_sha"] != old["original_sha"] and old["warning"] is None

            upload = service.upload_dir / "new.epub"
            upload.write_bytes(make_epub(chars=30_000))
            job = await service.add_upload(USER, upload, "new.epub", replaces_item_id=old["id"])
            assert (await wait(job["id"]))["state"] == "READY_TO_SYNC"
            new = item()
            assert new["file_generation"] == 2 and new["kobo_uuid"] != old["kobo_uuid"]

            upload.write_bytes(make_epub()[:-400])
            job = await service.add_upload(USER, upload, "cut.epub", replaces_item_id=old["id"])
            job = await wait(job["id"])
            assert (job["state"], job["reason_code"]) == ("FAILED", "BAD_FILE")
            assert item() == new  # the good file stays
            await service.stop()
    real.close()


# == Expanded title matching, multi-source Shelfmark fan-out, and format inference =============


def test_real_world_release_title_matching():
    curse = Wanted(
        work_id="w_curse",
        title="A Curse for True Love",
        author="Stephanie Garber",
        series_name="Once Upon a Broken Heart",
    )
    for title in (
        "A Curse for True Love, Once Upon a Broken Heart (03) by Stephanie Garber",
        "Once Upon a Broken Heart A Curse for True Love 1250851203; 9781250851208 b f 6677145",
        "REQ] Once Upon a Broken Heart Series 3. A Curse for True Love 1250324068; 9781250324061",
    ):
        sim = title_similarity(curse, title)
        assert sim >= 90, (title, sim)
        verdict = evaluate(
            Candidate(
                provider="shelfmark",
                provider_ref=f"libgen:{title[:12]}",
                title=title,
                author="Stephanie Garber",
                format="epub",
                size_bytes=3_000_000,
                language="en",
                source_label="LibGen",
                payload={},
            ),
            curse,
        )
        assert verdict.accepted and verdict.candidate.score >= AUTO_PICK, (title, verdict)

    # A similar-sounding different book must not falsely match.
    wrong = title_similarity(curse, "Curse of True Love 3 Falling for His Duchess b f 1937310")
    assert wrong < 70, wrong

    hosab = Wanted(
        work_id="w_hosab",
        title="House of Sky and Breath",
        author="Sarah J. Maas",
        series_name="Crescent City",
    )
    for title in (
        "[Crescent City 02] - House of Sky and Breath (retail)",
        "Crescent City #2 House of Sky and Breath: The Unmissable New Fantasy",
        "Crescent City House of Sky and Breath 9781408884430 b l 3300089",
    ):
        sim = title_similarity(hosab, title)
        assert sim >= 90, (title, sim)


async def test_shelfmark_fans_out_across_enabled_ebook_sources():
    wanted = Wanted(work_id="w_hosab", title="House of Sky and Breath", author="Sarah J. Maas")
    seen_sources: list[str | None] = []

    def handle_releases(request: httpx.Request) -> httpx.Response:
        src = request.url.params.get("source")
        seen_sources.append(src)
        if src == "libgen":
            return httpx.Response(
                200,
                json={
                    "releases": [
                        {
                            "source": "libgen",
                            "source_id": "lg-1",
                            "title": "Crescent City House of Sky and Breath 9781408884430",
                            "format": "epub",
                            "size": "1 MB",
                            "language": "en",
                            "extra": {"author": "Sarah J. Maas"},
                        }
                    ]
                },
            )
        if src == "irc":
            return httpx.Response(
                200,
                json={
                    "releases": [
                        {
                            "source": "irc",
                            "source_id": "irc-1",
                            "title": "[Crescent City 02] - House of Sky and Breath (retail)",
                            "format": "epub",
                            "size_bytes": 1_468_006,
                            "extra": {"author": "Sarah J Maas"},
                        }
                    ]
                },
            )
        if src == "prowlarr":
            return httpx.Response(
                200,
                json={
                    "releases": [
                        {
                            "source": "prowlarr",
                            "source_id": "pr-1",
                            "title": "House of Sky and Breath",
                            "format": "",
                            "size_bytes": 4_190_000,
                            "categories": [7020],
                        },
                        {
                            "source": "prowlarr",
                            "source_id": "pr-audio",
                            "title": "House of Sky and Breath",
                            "format": "",
                            "size_bytes": 500_000_000,
                            "categories": [3030],
                        },
                    ]
                },
            )
        return httpx.Response(404)

    with respx.mock:
        respx.get(f"{SHELF}/api/release-sources").respond(
            200,
            json=[
                {"name": "libgen", "enabled": True, "supported_content_types": ["ebook"]},
                {"name": "irc", "enabled": True, "supported_content_types": ["ebook", "audiobook"]},
                {"name": "prowlarr", "enabled": True, "supported_content_types": ["ebook"]},
                {"name": "audiobookbay", "enabled": True, "supported_content_types": ["audiobook"]},
                {"name": "jackett", "enabled": False, "supported_content_types": ["ebook"]},
            ],
        )
        respx.get(f"{SHELF}/api/releases").mock(side_effect=handle_releases)
        async with httpx.AsyncClient() as client:
            provider = ShelfmarkProvider(client, SHELF, "secret", sources=("auto",))
            found = await provider.search(wanted, asyncio.get_running_loop().time() + 30)

    assert sorted(seen_sources) == ["irc", "libgen", "prowlarr"]
    by_ref = {c.provider_ref: c for c in found}
    assert set(by_ref) == {"libgen:lg-1", "irc:irc-1", "prowlarr:pr-1", "prowlarr:pr-audio"}
    assert by_ref["libgen:lg-1"].source_label == "LibGen"
    assert by_ref["irc:irc-1"].source_label == "IRC #ebooks"
    # Ebook-sized Prowlarr release without explicit format word is inferred as epub;
    # huge audiobook stays unknown and gets rejected by the audiobook gate.
    assert by_ref["prowlarr:pr-1"].format == "epub"
    assert evaluate(by_ref["prowlarr:pr-1"], wanted).accepted
    assert by_ref["prowlarr:pr-audio"].format == "unknown"
    assert not evaluate(by_ref["prowlarr:pr-audio"], wanted).accepted

