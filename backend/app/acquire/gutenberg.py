"""Project Gutenberg: a local index of the official catalog file.

The site's own search page is off limits (`robots.txt` disallows it) and Gutendex is too slow,
so all searches use the weekly catalog CSV in SQLite FTS5.
"""

from __future__ import annotations

import asyncio
import csv
import gzip
import io
import logging
import re
import sqlite3
import time
from collections.abc import Callable, Sequence
from pathlib import Path

import httpx

from .base import (
    Candidate,
    Database,
    Health,
    ProgressFn,
    ProviderUnavailable,
    SearchResults,
    Setting,
    Wanted,
    abandon,
    bounded,
    download,
    resolve,
)
from .scoring import language_code

log = logging.getLogger(__name__)

CATALOG_URL = "https://www.gutenberg.org/cache/epub/feeds/pg_catalog.csv.gz"
EPUB_URL = "https://www.gutenberg.org/ebooks/{gid}.epub3.images"
NOTICE = "Public domain in the US; check the rules in your country."
REFRESHED_KEY = "gutenberg_refreshed_at"
WEEK_MS = 7 * 24 * 3600 * 1000
RETRY_MS = 3600 * 1000
MAX_CATALOG_BYTES = 300 * 1024 * 1024
REFRESH_SECONDS = 180.0

Row = tuple[str, str, str, str]


def readable_authors(value: str) -> str:
    """ "Austen, Jane, 1775-1817; Smith, J. [Editor]" gives "Jane Austen"."""
    names = []
    for person in value.split(";"):
        if re.search(r"\[(?!Author)[^\]]*\]", person):
            continue  # an editor, illustrator, or translator
        person = re.sub(r"\[[^\]]*\]|\([^)]*\)", "", person)
        parts = [p.strip() for p in person.split(",") if p.strip()]
        parts = [p for p in parts if not re.search(r"\d{3,4}|\bB\.?C\b", p)]
        if parts:
            names.append(" ".join([*parts[1:2], parts[0]]))
    return " & ".join(names)


def parse_catalog(packed: bytes) -> list[Row]:
    """Rows of (id, title, authors, language) for text books. Raise ValueError for bad data."""
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(packed)) as file:
            raw = file.read(MAX_CATALOG_BYTES + 1)
    except (OSError, EOFError) as error:
        raise ValueError("the catalog is not a complete gzip file") from error
    if len(raw) > MAX_CATALOG_BYTES:
        raise ValueError("the catalog is too large")
    reader = csv.DictReader(io.StringIO(raw.decode("utf-8-sig", "replace"), newline=""))
    if not {"Text#", "Type", "Title", "Language", "Authors"} <= set(reader.fieldnames or ()):
        raise ValueError("the catalog has unexpected columns")
    rows: list[Row] = []
    for line in reader:
        gid, title = (line["Text#"] or "").strip(), " ".join((line["Title"] or "").split())
        if line["Type"] == "Text" and gid.isdigit() and title:
            rows.append(
                (gid, title, readable_authors(line["Authors"] or ""), line["Language"] or "")
            )
    return rows


def _replace_index(conn: sqlite3.Connection, rows: Sequence[Row], now: int) -> None:
    conn.execute("DELETE FROM gutenberg_fts")
    conn.executemany(
        "INSERT INTO gutenberg_fts (gid, title, authors, language) VALUES (?, ?, ?, ?)", rows
    )
    conn.execute(
        "INSERT INTO settings (key, value) VALUES (?, ?) "
        "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
        (REFRESHED_KEY, str(now)),
    )


def _index_time(conn: sqlite3.Connection) -> int | None:
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (REFRESHED_KEY,)).fetchone()
    return int(row[0]) if row else None


def _terms(text: str) -> str:
    """Quoted words only, so that no input can be read as FTS5 syntax."""
    return " AND ".join(f'"{word}"' for word in re.findall(r"[^\W_]+", text)[:12])


def _find(conn: sqlite3.Connection, title: str, author: str | None, limit: int) -> list[Row]:
    title_terms = _terms(title)
    if not title_terms:
        return []
    query = f"title : ({title_terms})"
    author_terms = _terms(author.split()[-1]) if author and author.split() else ""
    if author_terms:
        query += f" AND authors : ({author_terms})"
    # An exact short title comes before "Pride and Prejudice, a play". Low numbers are the
    # well-known editions.
    return [
        tuple(row)
        for row in conn.execute(
            "SELECT gid, title, authors, language FROM gutenberg_fts WHERE gutenberg_fts MATCH ? "
            "ORDER BY length(title), CAST(gid AS INTEGER) LIMIT ?",
            (query, limit),
        )
    ]


class GutenbergProvider:
    name = "gutenberg"
    label = "Project Gutenberg"

    def __init__(
        self,
        client: httpx.AsyncClient,
        db: Database,
        *,
        languages: Setting[Sequence[str]] = ("en",),
        enabled: Setting[bool] = True,
        clock: Callable[[], int] = lambda: time.time_ns() // 1_000_000,
        min_rows: int = 10_000,
    ) -> None:
        self._client, self._db, self._clock = client, db, clock
        self._languages, self._enabled = languages, enabled
        self._min_rows = min_rows  # a short catalog must not replace a good index
        self._refreshing: asyncio.Task[None] | None = None
        self._last_try: int | None = None

    @property
    def enabled(self) -> bool:
        return resolve(self._enabled)

    async def health(self) -> Health:
        built = await self._db.run_read(_index_time)
        if built is None:
            return Health(False, "The catalog is not downloaded yet.")
        days = (self._clock() - built) // (24 * 3600 * 1000)
        return Health(days < 30, f"Catalog is {days} days old.")

    async def maintain(self) -> None:
        """Called about once an hour. Refresh a catalog that is a week old."""
        now, built = self._clock(), await self._db.run_read(_index_time)
        if built is not None and now - built < WEEK_MS:
            return
        if self._last_try is not None and now - self._last_try < RETRY_MS:
            return
        await self.refresh()

    async def refresh(self) -> None:
        """Share one refresh between all callers. A caller that gives up does not stop it."""
        if self._refreshing is None or self._refreshing.done():
            self._last_try = self._clock()
            self._refreshing = asyncio.create_task(self._refresh())
            self._refreshing.add_done_callback(lambda t: t.cancelled() or t.exception())
        await asyncio.shield(self._refreshing)

    def close(self) -> None:
        if self._refreshing and not self._refreshing.done():
            abandon(self._refreshing)

    async def _refresh(self) -> None:
        loop = asyncio.get_running_loop()
        try:
            packed = await bounded(self._download_catalog(), loop.time() + REFRESH_SECONDS)
            rows = await asyncio.to_thread(parse_catalog, packed)
        except (httpx.HTTPError, TimeoutError) as error:
            log.warning("Gutenberg catalog: %s", type(error).__name__)
            raise ProviderUnavailable("Project Gutenberg did not respond.") from None
        except ValueError as error:
            log.warning("Gutenberg catalog: %s", error)
            raise ProviderUnavailable("The Project Gutenberg catalog was damaged.") from None
        if len(rows) < self._min_rows:
            log.warning("Gutenberg catalog: only %d rows, not used", len(rows))
            raise ProviderUnavailable("The Project Gutenberg catalog was incomplete.")
        await self._db.run_write(_replace_index, rows, self._clock())
        log.info("Gutenberg catalog: %d books", len(rows))

    async def _download_catalog(self) -> bytes:
        response = await self._client.get(CATALOG_URL, timeout=60.0, follow_redirects=True)
        if response.status_code != 200:
            raise ProviderUnavailable("Project Gutenberg did not respond.")
        return response.content

    async def search(self, wanted: Wanted, deadline: float) -> list[Candidate]:
        if await self._db.run_read(_index_time) is None:
            try:
                await bounded(self.refresh(), deadline)
            except TimeoutError:
                raise ProviderUnavailable(
                    "The Project Gutenberg catalog is still downloading."
                ) from None
        # Search on the short title. The catalog often has another subtitle, or none.
        title = re.split(r"[:;]", wanted.search_title, maxsplit=1)[0]
        rows = await self._db.run_read(_find, title, wanted.query_author, 25)
        allowed = {language_code(item) for item in resolve(self._languages)}
        results = SearchResults()
        for gid, found, authors, language in rows:
            codes = [c for c in (language_code(p) for p in language.split(";")) if c]
            results.append(
                Candidate(
                    provider=self.name,
                    provider_ref=gid,
                    title=found,
                    author=authors or None,
                    format="epub",
                    size_bytes=None,
                    language=next((c for c in codes if c in allowed), codes[0] if codes else None),
                    source_label=self.label,
                    payload={"gid": gid, "notice": NOTICE},
                )
            )
        return results

    async def fetch(self, c: Candidate, dest: Path, progress: ProgressFn) -> Path:
        return await download(
            self._client,
            EPUB_URL.format(gid=int(c.payload["gid"])),
            dest,
            progress,
            label=self.label,
            allowed_hosts=("gutenberg.org",),
        )
