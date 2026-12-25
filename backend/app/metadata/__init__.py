"""Metadata: search, works, series, authors, covers, shelves, and recommendations.

`MetadataService` is the only class that the rest of the app needs:

    service = MetadataService.from_settings(settings, db)
    app.state.metadata_service = service
    await service.start()      # starts the shelf scheduler
    await service.aclose()

Import rule: the modules in this package import each other, but never this file.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import sqlite3
import time
from collections.abc import Awaitable, Callable, Collection, Coroutine, Sequence
from pathlib import Path
from typing import Any

import httpx
from rapidfuzz import fuzz, process

from . import discovery, recommend
from .apple import AppleBooks
from .covers import Cover, CoverService
from .discovery import SHELVES, Discovery, Overlay, iso, library_overlay, marks
from .fusion import (
    SEARCH_BUDGET,
    Record,
    Work,
    fuse,
    gather_within,
    is_foreign,
    is_placeholder,
    normalize_query,
    rank_works,
    sanitize_description,
    title_key,
    to_isbn13,
    words,
    work_match,
)
from .googlebooks import GoogleBooks
from .hardcover import Hardcover
from .http_cache import (
    DAY,
    DETAIL,
    USER_AGENT,
    CachedHttp,
    Options,
    ProviderLimits,
    ProviderUnavailable,
    TaskGroup,
    TokenBucket,
    open_database,
)
from .openlibrary import OpenLibrary
from .series import format_position, position_order, series_name_key

__all__ = ["SCOPES", "MetadataService", "Options", "ProviderUnavailable", "SearchUnavailable"]

log = logging.getLogger(__name__)

Conn = sqlite3.Connection
Card = dict[str, Any]
SCOPES = ("all", "title", "author", "series")
PAGE = 20
RAIL = 20
RETRY_SECONDS = 600.0


class SearchUnavailable(Exception):
    """Every source failed and the local catalogue has no match. This is not "no results"."""


class MetadataService:
    def __init__(
        self,
        db: Any,
        *,
        cover_dir: str | Path,
        options: Options | Callable[[], Options] | None = None,
        client: httpx.AsyncClient | None = None,
        overlay: Overlay | None = library_overlay,
        clock: Callable[[], float] = time.time,
        search_budget: float = SEARCH_BUDGET,
        detail_budget: float = 2.0,
        page_budget: float = 4.0,
        cover_redirect_hosts: Collection[str] = (),
        limits: dict[str, ProviderLimits] | None = None,
    ):
        """`db` is an `app.db.Database`, a path, or a function that opens a new connection.

        `overlay` adds `library` and `job` to the cards. `options` can be a function, so that
        settings changed at run time apply at once.
        """
        self.db = open_database(db)
        fixed = options if isinstance(options, Options) else Options()
        self.options: Callable[[], Options] = options if callable(options) else lambda: fixed
        self.clock, self._overlay = clock, overlay
        self._search_budget, self._detail_budget = search_budget, detail_budget
        self._page_budget = page_budget
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(headers={"User-Agent": USER_AGENT})
        self.tasks = TaskGroup()
        self.http = CachedHttp(
            self.db,
            self._client,
            limits or default_limits(self.options().contact_email),
            clock=clock,
            tasks=self.tasks,
        )
        self.apple = AppleBooks(self.http, self.options)
        self.openlibrary = OpenLibrary(self.http, self.options)
        self.google = GoogleBooks(self.http, self.options)
        self.hardcover = Hardcover(self.http, self.options)
        self.covers = CoverService(cover_dir, self._client, redirect_hosts=cover_redirect_hosts)
        self.discovery = Discovery(
            self.db,
            self.http,
            self.apple,
            self.openlibrary,
            self.options,
            clock=clock,
            idle_jobs=[self._refresh_reader_series, self._purge],
        )
        self._scheduler: asyncio.Task[None] | None = None
        self._refreshing: dict[str, asyncio.Task[bool]] = {}
        self._next_refresh: dict[str, float] = {}
        self._purge_at = 0.0

    @classmethod
    def from_settings(cls, settings: Any, db: Any, **kwargs: Any) -> MetadataService:
        """Use `app.config.Settings`. Admin changes apply without a restart."""

        def options() -> Options:
            return Options(
                country=settings.store_country,
                languages=tuple(settings.languages),
                contact_email=settings.contact_email,
                google_books_key=settings.secret("google_books_key"),
                hardcover_token=settings.secret("hardcover_token"),
            )

        kwargs.setdefault("cover_dir", Path(settings.data_dir) / "covers" / "works")
        kwargs.setdefault("cover_redirect_hosts", ("archive.org", ".archive.org"))
        return cls(db, options=options, **kwargs)

    async def start(self) -> None:
        if self._scheduler is None:
            self._scheduler = asyncio.create_task(self.discovery.run(), name="shelf-scheduler")

    async def aclose(self) -> None:
        if self._scheduler is not None:
            self._scheduler.cancel()
            await asyncio.gather(self._scheduler, return_exceptions=True)
            self._scheduler = None
        await self.tasks.close()
        if self._owns_client:
            await self._client.aclose()

    async def join(self) -> None:
        """Wait for background work. Used by tests and by a clean shutdown."""
        await self.tasks.join()

    def health(self) -> list[dict[str, Any]]:
        """The state of each metadata source, for the system page."""
        enabled = {"google": self.google.enabled, "hardcover": self.hardcover.enabled}
        out = []
        for name, limits in self.http.limits.items():
            state = "paused" if limits.breaker.is_open else "ok"
            out.append(
                {
                    "name": name,
                    "state": state if enabled.get(name, True) else "off",
                    "failures": limits.breaker.failures,
                }
            )
        return out

    # ----------------------------------------------------------------------- cards

    def _cards(
        self, conn: Conn, user_id: int, ids: Sequence[str], reasons: dict[str, str] | None = None
    ) -> dict[str, Card]:
        return discovery.cards(conn, user_id, ids, overlay=self._overlay, reasons=reasons)

    def _card_list(
        self, conn: Conn, user_id: int, ids: Sequence[str], reasons: dict[str, str] | None = None
    ) -> list[Card]:
        found = self._cards(conn, user_id, ids, reasons)
        return [found[i] for i in dict.fromkeys(ids) if i in found]

    async def cards(self, user_id: int, work_ids: Sequence[str]) -> dict[str, Card]:
        """`WorkCard` objects for other modules, by work ID."""
        return await self.db.run_read(self._cards, user_id, work_ids)

    # ----------------------------------------------------------------------- discover

    async def home(self, user_id: int) -> dict[str, Any]:
        """Read only from SQLite, so this never waits for a provider."""
        return await self.db.run_read(self._home, user_id, self.clock(), self.options().languages)

    def _home(
        self, conn: Conn, user_id: int, now: float, languages: Sequence[str]
    ) -> dict[str, Any]:
        rails: list[tuple[str, list[str], int, dict[str, str]]] = []
        for key in discovery.RAILS:
            ids, updated, reasons = self._shelf(conn, key, user_id, now, languages)
            if ids:
                rails.append((key, ids, updated, reasons))

        shown: set[str] = set()
        shelves = []
        for place, (key, ids, updated, reasons) in enumerate(rails):
            if place < 3:  # one book appears once in the first three rails
                ids = [i for i in ids if i not in shown]
                shown.update(ids[:RAIL])
            items = self._card_list(conn, user_id, ids[:RAIL], reasons)
            if items:
                title = _shelf_title(key)
                shelves.append(
                    {"key": key, "title": title, "items": items, "updated_at": iso(updated)}
                )
        return {
            "shelves": shelves,
            "hero": self._hero(conn, user_id, now, languages),
            "chips": discovery.chips(conn, now),
        }

    def _hero(
        self, conn: Conn, user_id: int, now: float, languages: Sequence[str]
    ) -> dict[str, Any] | None:
        chosen = recommend.hero(conn, user_id, now, languages)
        if chosen is None:
            return None
        suggestion, kind, heading = chosen
        wid = suggestion.work_id
        card = self._cards(conn, user_id, [wid], {wid: suggestion.reason})[wid]
        text = conn.execute("SELECT description FROM works WHERE id=?", (wid,)).fetchone()[0]
        return {"kind": kind, "title": heading, "work": card, "blurb": recommend.blurb(text)}

    def _shelf(
        self, conn: Conn, key: str, user_id: int, now: float, languages: Sequence[str]
    ) -> tuple[list[str], int, dict[str, str]]:
        now_ms = int(now * 1000)
        if key in discovery.LOCAL_SHELVES:
            make = recommend.next_in_series if key == "next-in-series" else recommend.for_you
            found = make(conn, user_id, now, languages)
            return [s.work_id for s in found], now_ms, recommend.reasons(found)
        ids, updated = discovery.shelf_ids(conn, key, now)
        return ids, updated or now_ms, {}

    async def shelf(self, user_id: int, key: str, offset: int = 0) -> dict[str, Any] | None:
        """One page of a shelf, or None when there is no shelf with this key."""
        if key not in SHELVES and key not in discovery.LOCAL_SHELVES:
            return None

        def read(conn: Conn) -> dict[str, Any]:
            now, languages = self.clock(), self.options().languages
            ids, updated, reasons = self._shelf(conn, key, user_id, now, languages)
            if key == "for-you" and not ids:  # no history yet
                ids, updated, _ = self._shelf(conn, "trending", user_id, now, languages)
            more = len(ids) > offset + PAGE
            return {
                "key": key,
                "title": _shelf_title(key),
                "items": self._card_list(conn, user_id, ids[offset : offset + PAGE], reasons),
                "updated_at": iso(updated),
                "next_cursor": offset + PAGE if more else None,
            }

        return await self.db.run_read(read)

    # ----------------------------------------------------------------------- search

    async def search(
        self, user_id: int, query: str, scope: str = "all", offset: int = 0, *, exact: bool = False
    ) -> dict[str, Any]:
        """`exact` turns off the spelling correction ("Search for ... instead")."""
        text = normalize_query(query)
        if len(words(text)) < 2:
            return _search_page([], [], [], None, False, None)
        isbn = to_isbn13(text) if re.fullmatch(r"[\dXx‐-―\s-]{10,20}", text) else None
        if isbn:
            pairs, partial, failed = await self._find_isbn(isbn)
        else:
            pairs, partial, failed = await self._find(text, scope)

        corrected = None
        if not isbn and not exact:
            corrected = await self._correct(text, scope, [work for _, work in pairs])
            if corrected:
                if not _has_match(corrected, scope, pairs):
                    more, late, _ = await self._find(corrected, scope)
                    pairs, partial = more or pairs, partial or late
                pairs = self._rank(pairs, corrected, scope)
        if not pairs and failed and not partial:
            raise SearchUnavailable(", ".join(sorted(failed)))

        ids = [wid for wid, _ in pairs]

        def read(conn: Conn) -> dict[str, Any]:
            authors: list[dict[str, Any]] = []
            series: list[dict[str, Any]] = []
            if offset == 0 and not isbn:
                authors, series = _people_and_series(conn, corrected or text, scope, ids)
            items = self._card_list(conn, user_id, ids[offset : offset + PAGE])
            more = offset + PAGE if len(ids) > offset + PAGE else None
            return _search_page(items, authors, series, corrected, partial, more)

        return await self.db.run_read(read)

    def _providers(self) -> list[Any]:
        return [self.apple, self.openlibrary, *(p for p in self._optional() if p.enabled)]

    def _optional(self) -> list[Any]:
        return [self.google, self.hardcover]

    async def _find(self, query: str, scope: str) -> tuple[list[tuple[str, Work]], bool, set[str]]:
        calls = {p.name: p.search(query, scope=scope) for p in self._providers()}
        answers, late, failed = await gather_within(calls, self._search_budget, self.tasks)
        records = [r for found in answers.values() for r in found]
        if late or failed:  # the local catalogue covers for a source that did not answer
            records += await self.db.run_read(_local_matches, query)
        pairs = await self._save(records)
        if late:
            self.tasks.spawn(self._finish(answers, late), name="search:finish")
        return self._rank(pairs, query, scope), bool(late), failed

    async def _find_isbn(self, isbn: str) -> tuple[list[tuple[str, Work]], bool, set[str]]:
        calls = {p.name: p.by_isbn(isbn) for p in self._providers()}
        answers, late, failed = await gather_within(calls, self._search_budget, self.tasks)
        records = [r for found in answers.values() for r in found]
        if late or failed:
            records += await self.db.run_read(_local_isbn, isbn)
        pairs = await self._save(records)
        if late:
            self.tasks.spawn(self._finish(answers, late), name="search:finish")
        return pairs, bool(late), failed

    async def _finish(
        self, answers: dict[str, list[Record]], late: dict[str, asyncio.Task[list[Record]]]
    ) -> None:
        """Save the complete result when the late providers answer."""
        results = await asyncio.gather(*late.values(), return_exceptions=True)
        found = [r for result in results if isinstance(result, list) for r in result]
        if found:
            await self._save([r for part in answers.values() for r in part] + found)

    async def _save(self, records: list[Record]) -> list[tuple[str, Work]]:
        if not records:
            return []
        works = await asyncio.to_thread(fuse, records)
        ids = await self.db.run_write(discovery.save_works, works, self.clock())
        return list(zip(ids, works, strict=True))

    def _rank(
        self, pairs: list[tuple[str, Work]], query: str, scope: str
    ) -> list[tuple[str, Work]]:
        by_work = {id(work): wid for wid, work in pairs}
        ranked = rank_works([w for _, w in pairs], query, self.options().languages, scope)
        return [(by_work[id(work)], work) for work in ranked]

    async def _correct(self, query: str, scope: str, works: list[Work]) -> str | None:
        """A close author, title, or series name when nothing matches what she typed."""
        typed = words(query)
        if len(typed) < 5 or max((work_match(query, w, scope) for w in works), default=0) >= 0.95:
            return None
        names = [a.name for w in works[:20] for a in w.authors] + [w.title for w in works[:20]]
        names += await self.db.run_read(_known_names)
        choices = {n: words(n) for n in dict.fromkeys(names)}
        best = process.extractOne(typed, choices, scorer=fuzz.ratio, score_cutoff=80)
        if best is None:
            return None
        key = title_key(best[0])
        unfinished = best[0].startswith(typed) or key.startswith(typed)
        if best[1] == 100 or unfinished or set(typed.split()) <= set(best[0].split()):
            return None
        return best[2]

    # ----------------------------------------------------------------------- work

    async def work(self, user_id: int, work_id: str) -> dict[str, Any] | None:
        wid = await self.db.run_read(discovery.resolve_work, work_id)
        if wid is None:
            return None
        await self._refresh_soon(f"work:{wid}", lambda: self._enrich(wid), self._detail_budget)
        return await self.db.run_read(self._detail, user_id, wid)

    def _detail(self, conn: Conn, user_id: int, wid: str) -> dict[str, Any] | None:
        wid = discovery.resolve_work(conn, wid) or wid  # enrichment can merge two works
        card = self._cards(conn, user_id, [wid]).get(wid)
        if card is None:
            return None
        row = conn.execute("SELECT * FROM works WHERE id=?", (wid,)).fetchone()
        languages = self.options().languages
        in_series: list[Card] = []
        if card["series"]:
            books = _series_book_ids(conn, card["series"]["id"])
            in_series = self._books(self._card_list(conn, user_id, books), conn, languages)
        exclude = {wid, *(c["id"] for c in in_series)}
        author_ids = [a["id"] for a in card["authors"]]
        by_author = [
            r[0]
            for r in conn.execute(
                "SELECT DISTINCT w.id, w.popularity FROM works w JOIN work_authors wa"
                f" ON wa.work_id=w.id WHERE wa.author_id IN ({marks(author_ids)})"
                " AND w.kind='book' ORDER BY w.popularity DESC LIMIT 60",
                author_ids,
            )
            if r[0] not in exclude
        ]
        more = self._books(self._card_list(conn, user_id, by_author), conn, languages)[:RAIL]
        feedback = conn.execute(
            "SELECT value FROM work_feedback WHERE user_id=? AND work_id=?", (user_id, wid)
        ).fetchone()
        isbns = conn.execute(
            "SELECT value FROM work_identifiers WHERE work_id=? AND scheme='isbn13'", (wid,)
        )
        return {
            **card,
            "description_html": sanitize_description(row["description"]),
            "subjects": json.loads(row["subjects"])[:20],
            "language": row["language"],
            "isbn13": [r[0] for r in isbns],
            "series_books": in_series,
            "more_by_author": more,
            "feedback": feedback[0] if feedback else None,
        }

    @staticmethod
    def _books(cards: list[Card], conn: Conn, languages: Sequence[str]) -> list[Card]:
        """Only real books that she can read: no box sets, placeholders, or translations."""
        ids = [c["id"] for c in cards]
        spoken = dict(
            conn.execute(
                f"SELECT id, language FROM works WHERE id IN ({marks(ids)})", ids
            ).fetchall()
        )
        return [
            c
            for c in cards
            if c["kind"] == "book"
            and not is_placeholder(c["title"])
            and not is_foreign(spoken.get(c["id"]), languages)
        ]

    async def similar(self, user_id: int, work_id: str) -> dict[str, Any] | None:
        def read(conn: Conn) -> dict[str, Any] | None:
            wid = discovery.resolve_work(conn, work_id)
            if wid is None:
                return None
            ids = recommend.similar(conn, wid, self.options().languages)
            return {"items": self._card_list(conn, user_id, ids)}

        return await self.db.run_read(read)

    async def set_feedback(self, user_id: int, work_id: str, value: str | None) -> bool:
        def write(conn: Conn) -> bool:
            wid = discovery.resolve_work(conn, work_id)
            if wid is None:
                return False
            recommend.set_feedback(conn, user_id, wid, value, self.clock())
            return True

        return await self.db.run_write(write)

    # ----------------------------------------------------------------------- series and authors

    async def series(self, user_id: int, series_id: str) -> dict[str, Any] | None:
        if not await self._exists("series", series_id):
            return None
        await self._refresh_soon(
            f"series:{series_id}", lambda: self._refresh_series(series_id), self._page_budget
        )
        return await self.db.run_read(self._series_page, user_id, series_id)

    def _series_page(self, conn: Conn, user_id: int, sid: str) -> dict[str, Any]:
        name = conn.execute("SELECT name FROM series WHERE id=?", (sid,)).fetchone()[0]
        books = _series_book_ids(conn, sid)
        items = self._books(self._card_list(conn, user_id, books), conn, self.options().languages)
        _use_series(conn, items, sid)
        items.sort(key=_reading_order)
        done = {s.work_id for s in recommend.reading_seeds(conn, user_id) if s.finished}
        today = iso(self.clock() * 1000) or ""
        numbered = [i for i in items if i["series"]["position"] is not None]
        last = max((n for n, i in enumerate(numbered) if i["id"] in done), default=-1)
        unread = (
            i["id"]
            for i in numbered[last + 1 :]
            if not (i["release_date"] and i["release_date"][:10] > today[:10])
        )
        return {
            "id": sid,
            "name": name,
            "items": items,
            "owned": sum(i["library"] is not None for i in items),
            "next_unread_id": next(unread, None),
        }

    async def author(self, user_id: int, author_id: str) -> dict[str, Any] | None:
        if not await self._exists("authors", author_id):
            return None
        await self._refresh_soon(
            f"author:{author_id}", lambda: self._refresh_author(author_id), self._page_budget
        )
        return await self.db.run_read(self._author_page, user_id, author_id)

    def _author_page(self, conn: Conn, user_id: int, aid: str) -> dict[str, Any]:
        row = conn.execute("SELECT * FROM authors WHERE id=?", (aid,)).fetchone()
        ids = [
            r[0]
            for r in conn.execute(
                "SELECT w.id FROM works w JOIN work_authors wa ON wa.work_id=w.id"
                " WHERE wa.author_id=? AND w.kind<>'companion'",
                (aid,),
            )
        ]
        cards = [c for c in self._card_list(conn, user_id, ids) if not is_placeholder(c["title"])]
        named = {series_name_key(c["series"]["name"]) for c in cards if c["series"]}
        cards = [c for c in cards if not _is_numbered_stub(c, named)]
        cards.sort(key=lambda c: (-(c["year"] or 0), c["title"]))
        books = self._books(cards, conn, self.options().languages)
        book_ids = {c["id"] for c in books}
        groups: dict[str, dict[str, Any]] = {}
        for card in (c for c in books if c["series"]):
            ref = {"id": card["series"]["id"], "name": card["series"]["name"]}
            groups.setdefault(ref["id"], {"series": ref, "items": []})["items"].append(card)
        for group in groups.values():  # dicts keep the newest series first
            group["items"].sort(key=_reading_order)
        # Only a photo that we already have, so that the page never shows a broken picture.
        has_photo = row["photo_url"] and self.covers.has(row["photo_url"])
        photo = discovery.cover_path(aid, row["photo_url"]) if has_photo else None
        return {
            "id": aid,
            "name": row["name"],
            "bio": row["bio"],
            "photo_url": photo,
            "series": list(groups.values()),
            "standalone": [c for c in books if not c["series"]],
            "collections": [c for c in cards if c["id"] not in book_ids],
        }

    async def _exists(self, table: str, row_id: str) -> bool:
        query = f"SELECT 1 FROM {table} WHERE id=?"
        return await self.db.run_read(lambda c: c.execute(query, (row_id,)).fetchone()) is not None

    # ----------------------------------------------------------------------- covers

    async def cover(self, work_id: str, width: int) -> Cover | None:
        """None for an unknown work. An author ID gives the photo, or None when there is none."""

        def read(conn: Conn) -> tuple[str | None, str, str] | None:
            if work_id.startswith("a_"):
                row = conn.execute(
                    "SELECT photo_url FROM authors WHERE id=?", (work_id,)
                ).fetchone()
                return (row[0], "", "") if row and row[0] else None
            wid = discovery.resolve_work(conn, work_id)
            if wid is None:
                return None
            row = conn.execute("SELECT title, cover_url FROM works WHERE id=?", (wid,)).fetchone()
            authors = conn.execute(
                "SELECT a.name FROM authors a JOIN work_authors wa ON wa.author_id=a.id"
                " WHERE wa.work_id=? ORDER BY wa.position LIMIT 2",
                (wid,),
            )
            return row["cover_url"], row["title"], " and ".join(a[0] for a in authors)

        found = await self.db.run_read(read)
        if found is None:
            return None
        cover = await self.covers.get(found[0], width, found[1], found[2])
        return None if cover.generated and work_id.startswith("a_") else cover

    # ----------------------------------------------------------------------- refresh

    async def _refresh_soon(
        self, key: str, make: Callable[[], Coroutine[Any, Any, bool]], budget: float
    ) -> None:
        """Run a refresh once, and wait for it for at most `budget`. It continues after that.

        `make()` returns True when every source answered. If not, the next view tries again
        after some minutes.
        """
        task = self._refreshing.get(key)
        if task is None:
            if self._next_refresh.get(key, 0.0) > self.clock():
                return
            if len(self._next_refresh) > 20_000:
                self._next_refresh.clear()

            async def run() -> bool:
                complete = False
                try:
                    complete = await make()
                finally:
                    wait = DETAIL.fresh if complete else RETRY_SECONDS
                    self._next_refresh[key] = self.clock() + wait
                    self._refreshing.pop(key, None)
                return complete

            task = self._refreshing[key] = self.tasks.spawn(run(), name=f"refresh:{key}")
        await asyncio.wait({task}, timeout=budget)

    async def _gather(self, *calls: Awaitable[Any]) -> tuple[list[Any], bool]:
        """Results of the calls that worked, with None for the others, and "all worked"."""
        results = await asyncio.gather(*calls, return_exceptions=True)
        for result in results:
            if isinstance(result, BaseException) and not isinstance(result, ProviderUnavailable):
                raise result
        failed = [isinstance(r, BaseException) for r in results]
        return [None if bad else r for r, bad in zip(results, failed, strict=True)], not any(failed)

    async def _enrich(self, wid: str) -> bool:
        """Fill in what one search does not give: blurb, cover, first year, and series."""

        def read(conn: Conn) -> tuple[Record | None, dict[str, list[str]], str | None]:
            ids: dict[str, list[str]] = {}
            for scheme, value in conn.execute(
                "SELECT scheme, value FROM work_identifiers WHERE work_id=?", (wid,)
            ):
                ids.setdefault(scheme, []).append(value)
            row = conn.execute("SELECT description FROM works WHERE id=?", (wid,)).fetchone()
            return discovery.as_record(conn, wid), ids, row["description"] if row else None

        record, ids, description = await self.db.run_read(read)
        if record is None:
            return True
        term = " ".join([record.title, *(a.name for a in record.authors[:1])])
        calls: list[Awaitable[list[Record]]] = []
        if ids.get("apple"):
            calls.append(self.apple.by_ids(ids["apple"][:1]))
        elif ids.get("isbn13"):
            calls.append(self.apple.by_isbns(ids["isbn13"][:8]))
        else:
            calls.append(self.apple.search(term, limit=10))
        if not ids.get("openlibrary"):
            calls.append(self.openlibrary.search(term, limit=10))
        calls += [p.search(term, limit=10) for p in self._optional() if p.enabled]
        answers, complete = await self._gather(*calls)
        found = [r for answer in answers if answer for r in answer]
        wid = await self.db.run_write(discovery.attach, wid, found, self.clock())

        if description is None and ids.get("openlibrary"):
            texts, ok = await self._gather(self.openlibrary.description(ids["openlibrary"][0]))
            complete = complete and ok
            text = sanitize_description(texts[0])
            if text:
                await self.db.run_write(
                    lambda c: c.execute(
                        "UPDATE works SET description=? WHERE id=? AND description IS NULL",
                        (text, wid),
                    )
                )
        stale = int((self.clock() - DETAIL.fresh) * 1000)
        rows = await self.db.run_read(
            lambda c: c.execute(
                "SELECT s.id FROM work_series ws JOIN series s ON s.id=ws.series_id"
                " WHERE ws.work_id=? AND COALESCE(s.refreshed_at, 0)<?",
                (wid, stale),
            ).fetchall()
        )
        for row in rows:
            complete = await self._refresh_series(row["id"]) and complete
        return complete

    async def _refresh_series(self, sid: str) -> bool:
        """Load all books of a series, with positions from Open Library and covers from Apple."""

        def read(conn: Conn) -> tuple[Any, str | None]:
            row = conn.execute("SELECT * FROM series WHERE id=?", (sid,)).fetchone()
            author = conn.execute(
                "SELECT wa.author_id, COUNT(*) AS n FROM work_series ws JOIN work_authors wa"
                " ON wa.work_id=ws.work_id WHERE ws.series_id=? AND wa.position=0"
                " GROUP BY wa.author_id ORDER BY n DESC LIMIT 1",
                (sid,),
            ).fetchone()
            return row, author[0] if author else None

        row, author_id = await self.db.run_read(read)
        if row is None:
            return True
        key, name = row["openlibrary_key"], series_name_key(row["name"])
        listing = (
            self.openlibrary.by_series(key)
            if key
            else self.openlibrary.search(row["name"], scope="series")
        )
        catalogue = self._catalogue(author_id) if author_id else _nothing()
        (books, others), complete = await self._gather(listing, catalogue)
        if books is None:
            return False
        members = {
            id(r)
            for r in books
            if any((key and s.key == key) or series_name_key(s.name) == name for s in r.series)
        }
        if not key and author_id:  # another author can have a series with the same name
            author = await self._author_row(author_id)
            wanted = words(author["name"])
            members = {
                id(r)
                for r in books
                if id(r) in members and any(words(a.name) == wanted for a in r.authors)
            }
        works = await asyncio.to_thread(fuse, [*books, *(others or [])])
        works = [w for w in works if any(id(r) in members for r in w.records)]
        now = self.clock()

        def save(conn: Conn) -> None:
            discovery.save_works(conn, works, now)
            if works and complete:
                conn.execute("UPDATE series SET refreshed_at=? WHERE id=?", (int(now * 1000), sid))

        await self.db.run_write(save)
        return complete

    async def _author_row(self, aid: str) -> Any:
        return await self.db.run_read(
            lambda c: c.execute("SELECT * FROM authors WHERE id=?", (aid,)).fetchone()
        )

    async def _catalogue(self, aid: str) -> list[Record]:
        """Everything that Apple sells by this author. It is a clean list with covers."""
        author = await self._author_row(aid)
        apple_id = author["apple_id"]
        if not apple_id:
            found = await self.apple.search(author["name"], scope="author", limit=25)
            wanted = words(author["name"])
            same = (a for r in found for a in r.authors if words(a.name) == wanted)
            apple_id = next((a.apple_id for a in same if a.apple_id), None)
        return await self.apple.by_artist(apple_id) if apple_id else []

    async def _refresh_author(self, aid: str) -> bool:
        author = await self._author_row(aid)
        name, olid = words(author["name"]), author["openlibrary_id"]
        listing = (
            self.openlibrary.by_author(olid)
            if olid
            else self.openlibrary.search(author["name"], scope="author")
        )
        (catalogue, books), complete = await self._gather(self._catalogue(aid), listing)
        records = [
            r
            for r in [*(catalogue or []), *(books or [])]
            if any(words(a.name) == name for a in r.authors)
        ]
        await self._save(records)
        olid = olid or next(
            (
                a.openlibrary_id
                for r in books or []
                for a in r.authors
                if a.openlibrary_id and words(a.name) == name
            ),
            None,
        )
        info = None
        if olid:
            (info,), ok = await self._gather(self.openlibrary.author(olid))
            complete = complete and ok
            if info and info.photo_url:
                self.tasks.spawn(self.covers.get(info.photo_url, 320, "", ""), name="photo")
        now = int(self.clock() * 1000)
        await self.db.run_write(
            lambda c: c.execute(
                "UPDATE authors SET bio=COALESCE(?, bio), photo_url=COALESCE(?, photo_url),"
                " refreshed_at=CASE WHEN ? THEN ? ELSE refreshed_at END WHERE id=?",
                (
                    info.bio if info else None,
                    info.photo_url if info else None,
                    complete,
                    now,
                    aid,
                ),
            )
        )
        return complete

    async def _refresh_reader_series(self) -> None:
        """Keep the series of her own books complete, so that the next book is known."""
        stale = int((self.clock() - DETAIL.fresh) * 1000)
        rows = await self.db.run_read(
            lambda c: c.execute(
                "SELECT DISTINCT s.id FROM library_items li JOIN work_series ws"
                " ON ws.work_id=li.work_id JOIN series s ON s.id=ws.series_id"
                " WHERE COALESCE(s.refreshed_at, 0)<?",
                (stale,),
            ).fetchall()
        )
        due = [
            r["id"] for r in rows if self._next_refresh.get(f"series:{r['id']}", 0) < self.clock()
        ]
        for sid in due[:5]:
            await self._refresh_soon(
                f"series:{sid}", lambda sid=sid: self._refresh_series(sid), budget=60
            )

    async def _purge(self) -> None:
        if self._purge_at <= self.clock():
            self._purge_at = self.clock() + DAY
            await self.http.purge()


# --------------------------------------------------------------------------- helpers


def default_limits(contact_email: str | None = None) -> dict[str, ProviderLimits]:
    """Apple: at most 20 calls in a minute. Open Library: 1 per second, or 3 with a contact."""
    per_second = 3 if contact_email else 1
    return {
        "apple": ProviderLimits(TokenBucket(15 / 60, 5, reserve=3)),
        "openlibrary": ProviderLimits(TokenBucket(per_second, per_second)),
        "google": ProviderLimits(TokenBucket(1, 5)),
        "hardcover": ProviderLimits(TokenBucket(1, 5)),
        "standardebooks": ProviderLimits(TokenBucket(1 / 60, 1)),
    }


async def _nothing() -> list[Record]:
    return []


def _shelf_title(key: str) -> str:
    return SHELVES[key].title if key in SHELVES else discovery.LOCAL_SHELVES[key]


def _search_page(
    items: list[Card],
    authors: list[dict[str, Any]],
    series: list[dict[str, Any]],
    corrected: str | None,
    partial: bool,
    next_cursor: int | None,
) -> dict[str, Any]:
    return {
        "items": items,
        "authors": authors,
        "series": series,
        "corrected_query": corrected,
        "partial": partial,
        "next_cursor": next_cursor,
    }


def _has_match(query: str, scope: str, pairs: list[tuple[str, Work]]) -> bool:
    return any(work_match(query, work, scope) >= 0.95 for _, work in pairs)


def _series_book_ids(conn: Conn, sid: str) -> list[str]:
    rows = conn.execute(
        "SELECT ws.work_id FROM work_series ws JOIN works w ON w.id=ws.work_id"
        " WHERE ws.series_id=? ORDER BY ws.position IS NULL, ws.position, w.first_published",
        (sid,),
    )
    return [r[0] for r in rows]


def _use_series(conn: Conn, items: list[Card], sid: str) -> None:
    """A book can be in two series. On a series page, show its place in that one."""
    places = {
        r["work_id"]: r for r in conn.execute("SELECT * FROM work_series WHERE series_id=?", (sid,))
    }
    name = conn.execute("SELECT name FROM series WHERE id=?", (sid,)).fetchone()[0]
    for item in items:
        if item["series"] is None or item["series"]["id"] != sid:
            place = places[item["id"]]
            item["series"] = {
                "id": sid,
                "name": name,
                "position": format_position(place["position"]),
                "total": None,
                "confidence": place["confidence"],
            }


def _is_numbered_stub(card: Card, series_names: Collection[str]) -> bool:
    """Open Library lists announced books as "The Empyrean 5"."""
    stub = re.fullmatch(r"(.+?)(?: book)? \d+", title_key(card["title"]))
    return card["series"] is None and stub is not None and stub.group(1) in series_names


def _reading_order(card: Card) -> tuple[Any, ...]:
    return (*position_order(card["series"]["position"]), card["year"] or 9999, card["title"])


def _local_matches(conn: Conn, query: str) -> list[Record]:
    """Works where each typed word is in the title or in an author's name."""
    typed = title_key(query).split()[:8]
    each = (
        "(w.title_key LIKE ? OR EXISTS (SELECT 1 FROM authors a JOIN work_authors wa"
        " ON wa.author_id=a.id WHERE wa.work_id=w.id AND a.name LIKE ?))"
    )
    rows = conn.execute(
        f"SELECT w.id FROM works w WHERE {' AND '.join([each] * len(typed))}"
        " ORDER BY w.popularity DESC LIMIT 40",
        [f"%{word}%" for word in typed for _ in range(2)],
    ).fetchall()
    return _stored(conn, [r[0] for r in rows])


def _local_isbn(conn: Conn, isbn: str) -> list[Record]:
    row = conn.execute(
        "SELECT work_id FROM work_identifiers WHERE scheme='isbn13' AND value=?", (isbn,)
    ).fetchone()
    return _stored(conn, [row[0]]) if row else []


def _stored(conn: Conn, ids: Sequence[str]) -> list[Record]:
    records = [r for r in (discovery.as_record(conn, i) for i in ids) if r]
    for rank, record in enumerate(records):
        record.rank = rank
    return records


def _known_names(conn: Conn) -> list[str]:
    rows = conn.execute(
        "SELECT name FROM authors UNION SELECT name FROM series UNION SELECT title FROM"
        " (SELECT title FROM works WHERE kind='book' ORDER BY popularity DESC LIMIT 3000)"
    )
    return [r[0] for r in rows]


def _people_and_series(
    conn: Conn, query: str, scope: str, ids: Sequence[str]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Strong author and series matches among the results, with their number of books."""
    limit = 3 if scope == "all" else 10
    part = list(ids[:60])

    def best(sql: str, key: Callable[[str], str]) -> list[dict[str, Any]]:
        scored, typed = [], key(query)
        for row in conn.execute(sql.format(marks(part)), part):
            name = key(row["name"])
            score = fuzz.token_sort_ratio(typed, name)
            if typed in name.split() or (len(typed) > 3 and name.startswith(typed)):
                score = max(score, 90)
            if score >= 85:
                found = {"id": row["id"], "name": row["name"], "book_count": row["n"]}
                scored.append((score, row["n"], found))
        scored.sort(key=lambda s: (-s[0], -s[1]))
        return [found for _, _, found in scored[:limit]]

    count = "(SELECT COUNT(*) FROM {0} x JOIN works w ON w.id=x.work_id WHERE x.{1}=t.id AND w.kind='book')"
    authors = best(
        "SELECT DISTINCT t.id, t.name, " + count.format("work_authors", "author_id") + " AS n"
        " FROM authors t JOIN work_authors l ON l.author_id=t.id WHERE l.work_id IN ({})",
        words,
    )
    series = best(
        "SELECT DISTINCT t.id, t.name, " + count.format("work_series", "series_id") + " AS n"
        " FROM series t JOIN work_series l ON l.series_id=t.id WHERE l.work_id IN ({})",
        series_name_key,
    )
    return authors, series
