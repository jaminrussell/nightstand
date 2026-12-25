"""The local catalogue (works, authors, series, shelves) and the shelf refresh scheduler.

`Catalog` functions are synchronous and take an open connection, so that one transaction can
hold a complete change. Pages read only from here; `Discovery` fills it in the background.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import sqlite3
import time
import zlib
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any

from defusedxml import ElementTree
from rapidfuzz import fuzz

from .apple import AppleBooks, cover_at
from .fusion import (
    COVER_ORDER,
    AuthorRef,
    Record,
    SeriesLink,
    Work,
    distinctive_tail,
    fuse,
    is_foreign,
    is_placeholder,
    title_key,
    words,
    work_id,
)
from .http_cache import (
    SHELF,
    CachedHttp,
    OptionsSource,
    ProviderUnavailable,
)
from .openlibrary import OpenLibrary
from .series import format_position, position_order, series_id, series_name_key

log = logging.getLogger(__name__)

Conn = sqlite3.Connection
Overlay = Callable[[Conn, int, Sequence[str]], dict[str, dict[str, Any]]]


def iso(ms: float | None) -> str | None:
    if ms is None:
        return None
    return datetime.fromtimestamp(ms / 1000, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def marks(values: Sequence[Any]) -> str:
    return ",".join("?" * len(values))


def _chunks(values: Sequence[str], size: int = 400) -> Iterable[Sequence[str]]:
    return (values[i : i + size] for i in range(0, len(values), size))


# --------------------------------------------------------------------------- catalogue: writes


def cover_source(url: str | None) -> str | None:
    if not url:
        return None
    if "mzstatic.com" in url:
        return "apple"
    names = {"openlibrary.org": "openlibrary", "google.com": "google", "hardcover.app": "hardcover"}
    return next((name for host, name in names.items() if host in url), None)


def _cover_place(url: str | None) -> int:
    source = cover_source(url)
    return COVER_ORDER.index(source) if source in COVER_ORDER else len(COVER_ORDER)


def resolve_work(conn: Conn, wid: str) -> str | None:
    """Follow an alias to the work that replaced it."""
    row = conn.execute(
        "SELECT id FROM works WHERE id=?1"
        " UNION ALL SELECT work_id FROM work_aliases WHERE alias_id=?1 LIMIT 1",
        (wid,),
    ).fetchone()
    return row[0] if row else None


def save_works(conn: Conn, works: Sequence[Work], now: float) -> list[str]:
    """Insert or update the works, and return their stored IDs in the same order."""
    taken: set[str] = set()
    out: list[str] = []
    for work in works:
        wid = _identify(conn, work, taken)
        _upsert_work(conn, wid, work, int(now * 1000))
        taken.add(wid)
        out.append(wid)
    return out


def _is_same_variant(row: sqlite3.Row, work: Work) -> bool:
    if row["kind"] != work.kind or (row["language"] or "en") != (work.language or "en"):
        return False
    mine, theirs = distinctive_tail(work.title), distinctive_tail(row["title"])
    return not (mine and theirs and fuzz.token_set_ratio(mine, theirs) < 60)


def _identify(conn: Conn, work: Work, taken: set[str]) -> str:
    found: dict[str, None] = {}
    isbns = work.isbn13
    for scheme, value in work.identifiers:
        if scheme != "isbn13":
            row = conn.execute(
                "SELECT work_id FROM work_identifiers WHERE scheme=? AND value=?", (scheme, value)
            ).fetchone()
            if row:
                found[row[0]] = None
    if isbns:
        for row in conn.execute(
            "SELECT DISTINCT w.* FROM work_identifiers i JOIN works w ON w.id=i.work_id"
            f" WHERE i.scheme='isbn13' AND i.value IN ({marks(isbns)})",
            isbns,
        ):
            close = fuzz.ratio(row["title_key"], work.title_key) >= 80
            if close and _is_same_variant(row, work):
                found[row["id"]] = None
    if work.author_key:
        for row in conn.execute(
            "SELECT * FROM works WHERE title_key=? AND author_key=?",
            (work.title_key, work.author_key),
        ):
            if _is_same_variant(row, work):
                found[row["id"]] = None

    ids = [i for i in found if i not in taken]
    if ids:
        keep = work.id if work.id in ids else ids[0]
        for other in ids:
            if other != keep:
                merge_works(conn, other, keep)
        return keep

    wid = resolve_work(conn, work.id) or work.id
    if wid in taken or conn.execute("SELECT 1 FROM works WHERE id=?", (wid,)).fetchone():
        # Same keys, but a different book, for example two "Mistborn: ..." titles.
        extra = distinctive_tail(work.title) or ":".join(
            (work.identifiers or [("", work.title)])[-1]
        )
        wid = work_id(work.title_key, work.author_key, work.kind, work.language or "en", extra)
        wid = resolve_work(conn, wid) or wid
    return wid


def merge_works(conn: Conn, old: str, new: str) -> bool:
    """Move everything from `old` to `new` and keep `old` as an alias.

    Return False, and change nothing, when a person has a live copy or an active job for both.
    """
    pair = (old, new)
    live = "SELECT 1 FROM library_items WHERE work_id IN (?,?) AND deleted_at IS NULL"
    active = (
        "SELECT 1 FROM jobs WHERE work_id IN (?,?)"
        " AND state IN ('QUEUED','SEARCHING','DOWNLOADING','CONVERTING','NEEDS_PICK')"
    )
    for query in (live, active):
        if conn.execute(f"{query} GROUP BY user_id HAVING COUNT(*)>1", pair).fetchone():
            return False
    for table in ("library_items", "jobs", "work_identifiers", "shelf_items", "work_aliases"):
        conn.execute(f"UPDATE {table} SET work_id=? WHERE work_id=?", (new, old))
    for table in ("work_authors", "work_series", "work_feedback"):
        conn.execute(f"UPDATE OR IGNORE {table} SET work_id=? WHERE work_id=?", (new, old))
        conn.execute(f"DELETE FROM {table} WHERE work_id=?", (old,))
    conn.execute("DELETE FROM works WHERE id=?", (old,))
    conn.execute("DELETE FROM work_aliases WHERE alias_id=?", (new,))
    conn.execute("INSERT OR REPLACE INTO work_aliases (alias_id, work_id) VALUES (?,?)", pair)
    return True


def _upsert_work(conn: Conn, wid: str, work: Work, now_ms: int) -> None:
    """A partial answer must not remove better data that a previous answer had."""
    old = conn.execute("SELECT * FROM works WHERE id=?", (wid,)).fetchone()
    providers = {r.provider for r in work.records}
    row: dict[str, Any] = {
        "title": work.title,
        "subtitle": work.subtitle,
        "title_key": work.title_key,
        "author_key": work.author_key,
        "description": work.description,
        "language": work.language,
        "first_published": work.first_published,
        "release_date": work.release_date,
        "cover_url": work.cover_url,
        "rating": work.rating,
        "rating_count": work.rating_count or None,
        "rating_source": work.rating_source,
        "popularity": work.popularity,
        "kind": work.kind,
        "genres": work.genres,
        "subjects": work.subjects,
        "refreshed_at": now_ms,
    }
    if old is not None:
        if "apple" not in providers:
            for name in ("title", "title_key", "author_key", "release_date", "description"):
                row[name] = old[name] or row[name]
            row["genres"] = json.loads(old["genres"]) or row["genres"]
        if "openlibrary" not in providers:
            row["first_published"] = old["first_published"] or row["first_published"]
        if _cover_place(old["cover_url"]) < _cover_place(row["cover_url"]):
            row["cover_url"] = old["cover_url"]
        if (old["rating_count"] or 0) > (row["rating_count"] or 0):
            for name in ("rating", "rating_count", "rating_source"):
                row[name] = old[name]
        subjects = dict.fromkeys([*row["subjects"], *json.loads(old["subjects"])])
        row["subjects"] = list(subjects)[:40]
        row["popularity"] = max(row["popularity"], old["popularity"])
        for name in ("subtitle", "description", "language", "release_date"):
            row[name] = row[name] or old[name]
        row["genres"] = row["genres"] or json.loads(old["genres"])
    row["genres"], row["subjects"] = json.dumps(row["genres"]), json.dumps(row["subjects"])

    names = list(row)
    conn.execute(
        f"INSERT INTO works (id, {', '.join(names)}) VALUES (?, {marks(names)})"
        f" ON CONFLICT (id) DO UPDATE SET {', '.join(f'{n}=excluded.{n}' for n in names)}",
        (wid, *row.values()),
    )
    conn.executemany(
        "INSERT INTO work_identifiers (scheme, value, work_id) VALUES (?,?,?)"
        " ON CONFLICT (scheme, value) DO UPDATE SET work_id=excluded.work_id"
        " WHERE excluded.scheme<>'isbn13'",
        [(scheme, value, wid) for scheme, value in work.identifiers],
    )

    has_authors = conn.execute("SELECT 1 FROM work_authors WHERE work_id=?", (wid,)).fetchone()
    author_ids = [upsert_author(conn, ref) for ref in work.authors]
    if author_ids and (not has_authors or "apple" in providers):
        conn.execute("DELETE FROM work_authors WHERE work_id=?", (wid,))
        conn.executemany(
            "INSERT OR IGNORE INTO work_authors (work_id, author_id, position) VALUES (?,?,?)",
            [(wid, author_id, i) for i, author_id in enumerate(author_ids)],
        )
    for link in work.series:
        _link_series(conn, wid, work.author_key, link)


def _plain_name(name: str) -> str:
    last, comma, first = name.partition(",")
    return words(f"{first} {last}" if comma else name)


def upsert_author(conn: Conn, ref: AuthorRef) -> str:
    aid = "a_" + hashlib.sha256(_plain_name(ref.name).encode()).hexdigest()[:16]
    row = conn.execute(
        "SELECT id FROM authors WHERE apple_id=? OR openlibrary_id=? OR id=?"
        " ORDER BY id=? DESC LIMIT 1",
        (ref.apple_id, ref.openlibrary_id, aid, aid),
    ).fetchone()
    if row is None:
        conn.execute("INSERT INTO authors (id, name) VALUES (?,?)", (aid, ref.name.strip()))
    else:
        aid = row["id"]
    # OR IGNORE: another row can already hold this provider ID.
    for column, value in (("apple_id", ref.apple_id), ("openlibrary_id", ref.openlibrary_id)):
        if value:
            conn.execute(
                f"UPDATE OR IGNORE authors SET {column}=? WHERE id=? AND {column} IS NULL",
                (value, aid),
            )
    return aid


def _link_series(conn: Conn, wid: str, author_key: str, link: SeriesLink) -> None:
    linked = conn.execute(
        "SELECT ws.*, s.name FROM work_series ws JOIN series s ON s.id=ws.series_id"
        " WHERE ws.work_id=?",
        (wid,),
    ).fetchall()
    key = series_name_key(link.name)
    names = {series_name_key(r["name"]) for r in linked}
    if link.confidence == "inferred" and names and key not in names:
        return  # a guess never competes with provider data

    sid = _find_series(conn, link, key, author_key)
    if sid is None:
        sid = series_id(link.key, link.name, author_key)
        conn.execute(
            "INSERT OR IGNORE INTO series (id, name, openlibrary_key) VALUES (?,?,?)",
            (sid, link.name, link.key),
        )
    elif link.key:
        conn.execute(
            "UPDATE OR IGNORE series SET openlibrary_key=?, name=?"
            " WHERE id=? AND openlibrary_key IS NULL",
            (link.key, link.name, sid),
        )
    position = position_order(link.position)
    value = float(position[1]) if position[0] == 0 else None
    conn.execute(
        "INSERT INTO work_series (work_id, series_id, position, confidence) VALUES (?1,?2,?3,?4)"
        " ON CONFLICT (work_id, series_id) DO UPDATE SET"
        "  position=CASE WHEN ?4='provider' THEN COALESCE(?3, position)"
        "                ELSE COALESCE(position, ?3) END,"
        "  confidence=CASE WHEN ?4='provider' AND ?3 IS NOT NULL THEN 'provider'"
        "                  ELSE confidence END",
        (wid, sid, value, link.confidence),
    )


def _find_series(conn: Conn, link: SeriesLink, key: str, author_key: str) -> str | None:
    if link.key:
        row = conn.execute("SELECT id FROM series WHERE openlibrary_key=?", (link.key,)).fetchone()
        if row:
            return row[0]
    rows = conn.execute(
        "SELECT DISTINCT s.id, s.name, s.openlibrary_key FROM series s"
        " JOIN work_series ws ON ws.series_id=s.id JOIN works w ON w.id=ws.work_id"
        " WHERE w.author_key=?",
        (author_key,),
    )
    for row in rows:
        same_key = not link.key or not row["openlibrary_key"]
        if same_key and series_name_key(row["name"]) == key:
            return row["id"]
    return None


def as_record(conn: Conn, wid: str) -> Record | None:
    """A stored work as a record, so that new provider answers can be fused with it."""
    row = conn.execute("SELECT * FROM works WHERE id=?", (wid,)).fetchone()
    if row is None:
        return None
    identifiers = conn.execute(
        "SELECT scheme, value FROM work_identifiers WHERE work_id=? ORDER BY scheme='isbn13',"
        " scheme='apple'",
        (wid,),
    ).fetchall()
    schemes = [i for i in identifiers if i["scheme"] != "isbn13"]
    provider, provider_id = schemes[0] if schemes else ("local", wid)
    authors = conn.execute(
        "SELECT a.* FROM work_authors wa JOIN authors a ON a.id=wa.author_id"
        " WHERE wa.work_id=? ORDER BY wa.position",
        (wid,),
    )
    record = Record(
        provider=provider,
        provider_id=provider_id,
        title=row["title"],
        subtitle=row["subtitle"],
        authors=[AuthorRef(a["name"], a["apple_id"], a["openlibrary_id"]) for a in authors],
        isbn13=[i["value"] for i in identifiers if i["scheme"] == "isbn13"],
        description=row["description"],
        language=row["language"],
        first_published=row["first_published"],
        release_date=row["release_date"],
        cover_url=row["cover_url"],
        rank=-1,
        known_popularity=row["popularity"],
    )
    record.kind = row["kind"]
    return record


def attach(conn: Conn, wid: str, answers: Sequence[Record], now: float) -> str:
    """Fuse `answers` with a stored work. Answers about other books are ignored."""
    stored = as_record(conn, wid)
    if stored is None:
        return wid
    for work in fuse([stored, *answers]):
        if any(r is stored for r in work.records):
            return save_works(conn, [work], now)[0] if len(work.records) > 1 else wid
    return wid


# --------------------------------------------------------------------------- catalogue: cards


def cover_path(wid: str, cover_url: str | None, revision: int = 0) -> str:
    """The version changes with the picture, so the browser can keep it forever."""
    seed = f"{cover_url or ''}|{revision}"
    return f"/api/covers/{wid}?v={hashlib.sha256(seed.encode()).hexdigest()[:10]}"


def cards(
    conn: Conn,
    user_id: int,
    ids: Sequence[str],
    *,
    overlay: Overlay | None = None,
    reasons: dict[str, str] | None = None,
) -> dict[str, dict[str, Any]]:
    """`WorkCard` objects by work ID. Unknown IDs are left out."""
    out: dict[str, dict[str, Any]] = {}
    for part in _chunks(list(dict.fromkeys(ids))):
        q = marks(part)
        authors: dict[str, list[dict[str, str]]] = {}
        for row in conn.execute(
            "SELECT wa.work_id, a.id, a.name FROM work_authors wa JOIN authors a"
            f" ON a.id=wa.author_id WHERE wa.work_id IN ({q}) ORDER BY wa.position",
            part,
        ):
            authors.setdefault(row["work_id"], []).append({"id": row["id"], "name": row["name"]})
        series = _series_refs(conn, part)
        instant = {
            row[0]
            for row in conn.execute(
                "SELECT work_id FROM work_identifiers"
                f" WHERE scheme='gutenberg' AND work_id IN ({q})",
                part,
            )
        }
        extra = overlay(conn, user_id, part) if overlay else {}
        for row in conn.execute(f"SELECT * FROM works WHERE id IN ({q})", part):
            wid = row["id"]
            released = row["release_date"]
            out[wid] = {
                "id": wid,
                "title": row["title"],
                "subtitle": row["subtitle"],
                "authors": authors.get(wid, []),
                "cover_url": cover_path(wid, row["cover_url"]),
                "year": row["first_published"] or (int(released[:4]) if released else None),
                "release_date": released,
                "series": series.get(wid),
                "genres": json.loads(row["genres"])[:4],
                "kind": row["kind"],
                "rating": {
                    "value": row["rating"],
                    "count": row["rating_count"],
                    "source": row["rating_source"],
                }
                if row["rating"] and row["rating_count"]
                else None,
                "instant": wid in instant,
                "library": None,
                "job": None,
                **extra.get(wid, {}),
                "reason": (reasons or {}).get(wid),
            }
    return out


def _series_refs(conn: Conn, ids: Sequence[str]) -> dict[str, dict[str, Any]]:
    rows = conn.execute(
        "SELECT ws.*, s.name, s.refreshed_at FROM work_series ws JOIN series s ON s.id=ws.series_id"
        f" WHERE ws.work_id IN ({marks(ids)})"
        " ORDER BY ws.confidence='inferred', ws.position IS NULL, s.openlibrary_key IS NULL, s.name",
        ids,
    ).fetchall()
    refs: dict[str, dict[str, Any]] = {}
    totals: dict[str, int | None] = {}
    for row in rows:
        if row["work_id"] in refs:
            continue
        sid = row["series_id"]
        if sid not in totals:
            totals[sid] = _series_total(conn, sid) if row["refreshed_at"] else None
        refs[row["work_id"]] = {
            "id": sid,
            "name": row["name"],
            "position": format_position(row["position"]),
            "total": totals[sid],
            "confidence": row["confidence"],
        }
    return refs


def _series_total(conn: Conn, sid: str) -> int | None:
    """Known only after we loaded the whole series, and only when it has no gaps."""
    numbers = {
        int(row[0])
        for row in conn.execute(
            "SELECT ws.position FROM work_series ws JOIN works w ON w.id=ws.work_id"
            " WHERE ws.series_id=? AND w.kind='book' AND ws.position>=1",
            (sid,),
        )
        if float(row[0]).is_integer()
    }
    return len(numbers) if numbers and max(numbers) == len(numbers) else None


# --------------------------------------------------------------------------- library overlay

_ACTIONS = {
    "NO_COPIES": ["retry", "upload"],
    "LOW_CONFIDENCE": ["pick"],
    "SOURCE_DOWN": ["retry", "upload"],
    "BAD_FILE": ["pick", "retry", "upload"],
    "DRM": ["pick", "upload"],
    "WRONG_BOOK": ["use_anyway", "pick"],
    "DOWNLOAD_STALLED": ["pick", "retry"],
}
_ACTIVE = ("QUEUED", "SEARCHING", "DOWNLOADING", "CONVERTING")


def library_overlay(conn: Conn, user_id: int, ids: Sequence[str]) -> dict[str, dict[str, Any]]:
    """`library` and `job` for each work, read from the tables of section 4.

    This is the default. Pass the serializers of the library and job modules to
    `MetadataService(overlay=...)` to have one source for these shapes.
    """
    out: dict[str, dict[str, Any]] = {}
    q = marks(ids)
    acknowledged: set[str] | None = None
    for row in conn.execute(
        "SELECT li.*, a.format, a.size_bytes, w.cover_url AS work_cover FROM library_items li"
        " JOIN artifacts a ON a.sha256=li.kobo_sha LEFT JOIN works w ON w.id=li.work_id"
        f" WHERE li.user_id=? AND li.deleted_at IS NULL AND li.work_id IN ({q})",
        (user_id, *ids),
    ):
        delivery = conn.execute(
            "SELECT MAX(d.completed_at) AS sent, MAX(d.confirmed_at) AS confirmed FROM deliveries d"
            " JOIN devices v ON v.id=d.device_id WHERE v.user_id=? AND d.kobo_uuid=?",
            (user_id, row["kobo_uuid"]),
        ).fetchone()
        if row["on_kobo"]:
            sent = "sent" if delivery["sent"] else "waiting"
            status = "confirmed" if delivery["confirmed"] else sent
        else:
            if acknowledged is None:
                acknowledged = _books_on_devices(conn, user_id)
            status = "removing" if row["kobo_uuid"] in acknowledged else "off"
        columns = row.keys()
        ready = row["kobo_changed_at"] if "kobo_changed_at" in columns else row["created_at"]
        item = {
            "id": row["id"],
            "work_id": row["work_id"],
            "title": row["title"],
            "author": row["author"],
            "cover_url": cover_path(row["work_id"], row["work_cover"], row["cover_rev"]),
            "series_name": row["series_name"],
            "series_position": format_position(row["series_position"]),
            "format": row["format"],
            "size_bytes": row["size_bytes"],
            "on_kobo": bool(row["on_kobo"]),
            "kobo_status": status,
            "warning": row["warning"],
            "ready_at": iso(ready),
            "downloaded_by_kobo_at": iso(delivery["sent"]),
            "confirmed_at": iso(delivery["confirmed"]),
            "reading": _reading(conn, user_id, row["kobo_uuid"]),
            "collections": [
                c[0]
                for c in conn.execute(
                    "SELECT collection_id FROM collection_items WHERE item_id=?", (row["id"],)
                )
            ],
            "added_at": iso(row["created_at"]),
        }
        out.setdefault(row["work_id"], {})["library"] = item

    for row in conn.execute(
        "SELECT j.*, w.title AS work_title,"
        " (SELECT COUNT(*) FROM candidates c WHERE c.job_id=j.id AND c.rejected_reason IS NULL)"
        " AS candidate_count FROM jobs j JOIN works w ON w.id=j.work_id"
        f" WHERE j.user_id=? AND j.work_id IN ({q}) ORDER BY j.created_at, j.rowid",
        (user_id, *ids),
    ):
        out.setdefault(row["work_id"], {})["job"] = _job(row)  # the newest one wins
    return out


def _job(row: sqlite3.Row) -> dict[str, Any]:
    actions: list[str] = []
    if row["state"] in _ACTIVE:
        actions = ["cancel"]
    elif row["state"] in ("NEEDS_PICK", "FAILED"):
        actions = _ACTIONS.get(row["reason_code"], ["retry"])
    columns = row.keys()
    times = ("state_changed_at", "progress_at", "keep_looking_until", "created_at", "updated_at")
    same = ("id", "origin", "state", "progress", "bytes_done", "bytes_total", "reason_code")
    same += ("reason", "candidate_count", "replaces_item_id", "library_item_id")
    return {
        **{name: row[name] for name in same},
        **{name: iso(row[name]) for name in times},
        "work": None,
        "title": row["work_title"],
        "status_text": row["status_text"] or "",
        "actions": actions,
        "providers": json.loads(row["providers"]) if "providers" in columns else [],
    }


def _reading(conn: Conn, user_id: int, uuid: str) -> dict[str, Any] | None:
    state = conn.execute(
        "SELECT * FROM reading_states WHERE user_id=? AND kobo_uuid=?", (user_id, uuid)
    ).fetchone()
    if state is None:
        return None
    reset = conn.execute(
        "SELECT id, suspected_reset FROM reading_history WHERE user_id=? AND kobo_uuid=?"
        " ORDER BY id DESC LIMIT 1",
        (user_id, uuid),
    ).fetchone()
    restore = None
    if reset and reset["suspected_reset"]:
        restore = conn.execute(
            "SELECT progress FROM reading_history WHERE user_id=? AND kobo_uuid=? AND id<?"
            " AND progress IS NOT NULL AND suspected_reset=0 ORDER BY id DESC LIMIT 1",
            (user_id, uuid, reset["id"]),
        ).fetchone()
    return {
        "status": state["status"],
        "progress": state["progress"],
        "minutes_left": state["minutes_left"],
        "updated_at": iso(state["updated_at"]),
        "restore_to": restore["progress"] if restore else None,
    }


def _books_on_devices(conn: Conn, user_id: int) -> set[str]:
    """Books in the newest acknowledged snapshot of each device."""
    books: set[str] = set()
    for row in conn.execute(
        "SELECT s.content, MAX(s.acked_at) FROM sync_snapshots s JOIN devices d ON d.id=s.device_id"
        " WHERE d.user_id=? AND s.acked_at IS NOT NULL GROUP BY s.device_id",
        (user_id,),
    ):
        try:
            books |= set(json.loads(zlib.decompress(row["content"]))["books"])
        except (zlib.error, ValueError, KeyError, TypeError):
            log.warning("could not read a sync snapshot")
    return books


# --------------------------------------------------------------------------- shelves


@dataclass(frozen=True)
class ShelfSpec:
    title: str
    charts: tuple[int, ...] = ()
    query: str | None = None
    sort: str = "trending"
    keep: Callable[[Work, date], bool] | None = None
    trending: bool = False
    subject: str | None = None  # Open Library subject page, used when `query` fails
    chip: tuple[str, str] | None = None  # (kind, label)


def _labels(work: Work) -> str:
    return " | ".join(words(label) for label in (*work.genres, *work.subjects))


def _romantasy(work: Work, _: date) -> bool:
    labels = _labels(work)
    direct = "romantasy" in labels or "fantasy romance" in labels or "romantic fantasy" in labels
    return direct or ("fantasy" in labels and "romance" in labels)


_DETECTIVE = re.compile(r"detective|police|sleuth|hard boiled|cozy|private investigator")
_GENRE = re.compile(
    r"fantasy|romance|myster|thriller|sci fi|science fiction|horror|detective|crime"
)


def _literary(work: Work, _: date) -> bool:
    return not _GENRE.search(" | ".join(words(g) for g in work.genres))


def _recent(work: Work, today: date) -> bool:
    if not work.release_date or not today - timedelta(days=90) <= _day(work.release_date) <= today:
        return False
    # A new edition of an old book is not a new release.
    return not work.first_published or work.first_published >= today.year - 1


def _day(value: str) -> date:
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return date.min


def _keys(*subjects: str) -> str:
    return f"subject_key:({' OR '.join(f'"{s}"' for s in subjects)})"


ROMANCE = (9003, 10057, 10059)
FANTASY = (10044, 11002)
MYSTERY = (9032,)
SCI_FI = (10063, 10064)
ALL_CHARTS = (9031, 10044, 10058, 11002, 9003, 10057, 10059, 9032, 10063, 10064)

SHELVES: dict[str, ShelfSpec] = {
    "trending": ShelfSpec("Trending now", charts=(9031,), trending=True),
    "romantasy": ShelfSpec(
        "Romantasy & fantasy",
        charts=(10044, 10058),
        query="subject:romantasy",
        subject="romantasy",
        keep=_romantasy,
        chip=("genre", "Romantasy"),
    ),
    "romance": ShelfSpec("Popular romance", charts=ROMANCE, chip=("genre", "Romance")),
    "mystery-thriller": ShelfSpec("Gripping thrillers", charts=MYSTERY),
    "sci-fi": ShelfSpec("Sci-fi", charts=SCI_FI, chip=("genre", "Sci-fi")),
    "new-releases": ShelfSpec("New releases", charts=ALL_CHARTS, keep=_recent),
    "fantasy": ShelfSpec("Fantasy", charts=FANTASY),
    "literary": ShelfSpec("Literary fiction", charts=(9031,), keep=_literary),
    "free-classics": ShelfSpec("Free classics"),
    # Chips. They open `/browse/{key}` and do not have a rail.
    "thrillers": ShelfSpec(
        "Thrillers",
        charts=MYSTERY,
        query=_keys("psychological_thriller", "suspense_fiction", "thriller"),
        sort="readinglog",
        keep=lambda work, _: not _DETECTIVE.search(_labels(work)),
        chip=("genre", "Thrillers"),
    ),
    "mystery": ShelfSpec(
        "Mystery",
        charts=(10054, 9032),
        query=_keys("detective_and_mystery_stories", "cozy_mystery"),
        keep=lambda work, _: bool(re.search(r"detective|police|myster(?:y|ies)\b", _labels(work))),
        chip=("genre", "Mystery"),
    ),
    "historical": ShelfSpec(
        "Historical fiction",
        charts=(10047,),
        query=_keys("historical_fiction"),
        sort="readinglog",
        chip=("genre", "Historical"),
    ),
    "slow-burn": ShelfSpec(
        "Slow burn",
        query=_keys("slow_burn", "slow_burn_romance"),
        sort="readinglog",
        chip=("mood", "Slow burn"),
    ),
    "enemies-to-lovers": ShelfSpec(
        "Enemies to lovers",
        query=_keys("enemies_to_lovers"),
        sort="readinglog",
        chip=("mood", "Enemies to lovers"),
    ),
    "cozy": ShelfSpec(
        "Cozy",
        query=_keys("cozy", "cozy_fantasy", "cozy_mystery"),
        sort="readinglog",
        chip=("mood", "Cozy"),
    ),
    "twisty": ShelfSpec(
        "Twisty",
        query=_keys("psychological_thriller", "domestic_thriller", "plot_twists"),
        sort="readinglog",
        chip=("mood", "Twisty"),
    ),
    "found-family": ShelfSpec(
        "Found family",
        query=_keys("found_family"),
        sort="readinglog",
        chip=("mood", "Found family"),
    ),
    "short-reads": ShelfSpec(
        "Short reads",
        query=_keys("novella", "novellas"),
        sort="readinglog",
        chip=("mood", "Short reads"),
    ),
}
LOCAL_SHELVES = {"next-in-series": "Next in your series", "for-you": "Picked for you"}
RAILS = (
    "trending", "romantasy", "romance", "next-in-series", "for-you", "mystery-thriller", "sci-fi",
    "new-releases", "fantasy", "literary", "free-classics",
)  # fmt: skip
CHIP_ORDER = (
    "romantasy", "romance", "thrillers", "sci-fi", "mystery", "historical", "slow-burn",
    "enemies-to-lovers", "cozy", "twisty", "found-family", "short-reads",
)  # fmt: skip
CHIP_MINIMUM = 12
SHELF_SIZE = 100

# Well-known Gutenberg books. The catalogue has no popularity data, so this list gives the order.
CLASSICS: tuple[tuple[int, str, str, int], ...] = (
    (1342, "Pride and Prejudice", "Jane Austen", 1813),
    (84, "Frankenstein", "Mary Wollstonecraft Shelley", 1818),
    (1260, "Jane Eyre", "Charlotte Brontë", 1847),
    (768, "Wuthering Heights", "Emily Brontë", 1847),
    (345, "Dracula", "Bram Stoker", 1897),
    (514, "Little Women", "Louisa May Alcott", 1868),
    (64317, "The Great Gatsby", "F. Scott Fitzgerald", 1925),
    (174, "The Picture of Dorian Gray", "Oscar Wilde", 1890),
    (1661, "The Adventures of Sherlock Holmes", "Arthur Conan Doyle", 1892),
    (11, "Alice's Adventures in Wonderland", "Lewis Carroll", 1865),
    (161, "Sense and Sensibility", "Jane Austen", 1811),
    (158, "Emma", "Jane Austen", 1815),
    (105, "Persuasion", "Jane Austen", 1817),
    (45, "Anne of Green Gables", "L. M. Montgomery", 1908),
    (113, "The Secret Garden", "Frances Hodgson Burnett", 1911),
    (1400, "Great Expectations", "Charles Dickens", 1861),
    (98, "A Tale of Two Cities", "Charles Dickens", 1859),
    (46, "A Christmas Carol", "Charles Dickens", 1843),
    (1184, "The Count of Monte Cristo", "Alexandre Dumas", 1844),
    (2554, "Crime and Punishment", "Fyodor Dostoyevsky", 1866),
    (1399, "Anna Karenina", "Leo Tolstoy", 1877),
    (2701, "Moby Dick", "Herman Melville", 1851),
    (145, "Middlemarch", "George Eliot", 1871),
    (4276, "North and South", "Elizabeth Cleghorn Gaskell", 1854),
    (43, "The Strange Case of Dr. Jekyll and Mr. Hyde", "Robert Louis Stevenson", 1886),
    (120, "Treasure Island", "Robert Louis Stevenson", 1883),
    (35, "The Time Machine", "H. G. Wells", 1895),
    (36, "The War of the Worlds", "H. G. Wells", 1898),
    (76, "Adventures of Huckleberry Finn", "Mark Twain", 1884),
    (74, "The Adventures of Tom Sawyer", "Mark Twain", 1876),
    (55, "The Wonderful Wizard of Oz", "L. Frank Baum", 1900),
    (16, "Peter Pan", "J. M. Barrie", 1911),
    (2852, "The Hound of the Baskervilles", "Arthur Conan Doyle", 1902),
    (244, "A Study in Scarlet", "Arthur Conan Doyle", 1887),
    (583, "The Woman in White", "Wilkie Collins", 1860),
    (155, "The Moonstone", "Wilkie Collins", 1868),
    (121, "Northanger Abbey", "Jane Austen", 1817),
    (141, "Mansfield Park", "Jane Austen", 1814),
    (541, "The Age of Innocence", "Edith Wharton", 1920),
    (209, "The Turn of the Screw", "Henry James", 1898),
    (215, "The Call of the Wild", "Jack London", 1903),
    (103, "Around the World in Eighty Days", "Jules Verne", 1872),
    (164, "Twenty Thousand Leagues under the Sea", "Jules Verne", 1870),
    (1257, "The Three Musketeers", "Alexandre Dumas", 1844),
    (135, "Les Misérables", "Victor Hugo", 1862),
    (2413, "Madame Bovary", "Gustave Flaubert", 1856),
    (996, "Don Quixote", "Miguel de Cervantes Saavedra", 1605),
    (219, "Heart of Darkness", "Joseph Conrad", 1899),
    (2814, "Dubliners", "James Joyce", 1914),
    (1727, "The Odyssey", "Homer", -700),
)
STANDARD_EBOOKS_FEED = "https://standardebooks.org/feeds/atom/new-releases"
_EROTICA = re.compile(r"\berotic|\bgang ?bang|\bsmut\b")


def is_erotica(work: Work) -> bool:
    """Apple's own genres decide. Open Library tags are used only when there are none."""
    labels = [words(g) for g in work.genres] or [words(s) for s in work.subjects]
    return bool(_EROTICA.search(" | ".join([*labels, words(work.title)])))


def is_disguised(work: Work) -> bool:
    """Fake books copy a known author with look-alike letters: "R\u0435b\u0435cca Y\u0430rros"."""
    text = " ".join([work.title, *(a.name for a in work.authors)])
    return any(re.search(r"[a-zA-Z]", w) and re.search(r"[\u0370-\u052f]", w) for w in text.split())


def interleave(sources: Sequence[Sequence[Record]]) -> list[Record]:
    """The first of each source, then the second of each source, and so on."""
    records = []
    for place, source in enumerate(sources):
        for index, record in enumerate(source):
            record.rank = index * len(sources) + place
            records.append(record)
    return records


def shelf_ids(conn: Conn, key: str, now: float) -> tuple[list[str], int | None]:
    """The works of a shelf in order, and when it was refreshed. Too old means empty."""
    oldest = int((now - SHELF.stale) * 1000)
    rows = conn.execute(
        "SELECT work_id, refreshed_at FROM shelf_items WHERE shelf=? AND refreshed_at>=?"
        " ORDER BY rank",
        (key, oldest),
    ).fetchall()
    return list(dict.fromkeys(r["work_id"] for r in rows)), rows[0][
        "refreshed_at"
    ] if rows else None


def chips(conn: Conn, now: float) -> list[dict[str, Any]]:
    """Genres and moods that have at least 12 books, so that a chip never opens an empty page."""
    oldest = int((now - SHELF.stale) * 1000)
    counts = dict(
        conn.execute(
            "SELECT shelf, COUNT(DISTINCT work_id) FROM shelf_items WHERE refreshed_at>=?"
            " GROUP BY shelf",
            (oldest,),
        ).fetchall()
    )
    out = []
    for key in CHIP_ORDER:
        kind, label = SHELVES[key].chip or ("genre", SHELVES[key].title)
        if counts.get(key, 0) >= CHIP_MINIMUM:
            out.append({"key": key, "title": label, "kind": kind, "count": counts[key]})
    return out


# --------------------------------------------------------------------------- refresh


@dataclass
class Discovery:
    db: Any
    http: CachedHttp
    apple: AppleBooks
    openlibrary: OpenLibrary
    options: OptionsSource
    clock: Callable[[], float] = time.time
    # Extra background work after the shelves are fresh, for example series of her own books.
    idle_jobs: list[Callable[[], Awaitable[None]]] = field(default_factory=list)
    interval: float = SHELF.fresh
    retry_after: float = 900.0
    _retry_at: dict[str, float] = field(default_factory=dict)
    _tried_covers: set[str] = field(default_factory=set)

    async def run(self) -> None:
        """Refresh one shelf at a time, forever."""
        while True:
            key = await self._next_due()
            if key is not None:
                try:
                    count = await self.refresh(key)
                    log.info("shelf %s has %d books", key, count)
                except asyncio.CancelledError:
                    raise
                except Exception as error:
                    self._retry_at[key] = self.clock() + self.retry_after
                    expected = isinstance(error, ProviderUnavailable)
                    log.warning("could not refresh shelf %s: %s", key, error, exc_info=not expected)
                await asyncio.sleep(1)
                continue
            for job in (self.fill_covers, *self.idle_jobs):
                try:
                    await job()
                except ProviderUnavailable as error:
                    log.info("background job stopped: %s", error)
                except Exception:
                    log.exception("background job failed")
            await asyncio.sleep(60)

    async def _next_due(self) -> str | None:
        now = self.clock()
        rows = await self.db.run_read(
            lambda c: c.execute(
                "SELECT shelf, MIN(refreshed_at) FROM shelf_items GROUP BY shelf"
            ).fetchall()
        )
        ages = {row[0]: now - row[1] / 1000 for row in rows}
        order = [k for k in SHELVES if self._retry_at.get(k, 0) <= now]
        missing = next((k for k in order if k not in ages), None)
        if missing:
            return missing
        oldest = max(order, key=lambda k: ages[k], default=None)
        return oldest if oldest and ages[oldest] >= self.interval else None

    async def refresh(self, key: str) -> int:
        """Load one shelf and replace its rows. Keep the old rows when the sources fail."""
        spec = SHELVES[key]
        records, complete = await self._load(key, spec)
        today = datetime.fromtimestamp(self.clock(), UTC).date()
        languages = self.options().languages

        def worthy(work: Work) -> bool:
            return (
                work.kind == "book"
                and bool(work.authors)
                and not is_foreign(work.language, languages)
                and not is_placeholder(work.title)
                and not is_erotica(work)
                and not is_disguised(work)
                and not (work.release_date and _day(work.release_date) > today)
                and (spec.keep is None or spec.keep(work, today))
            )

        # Fusing hundreds of records takes long enough to delay other requests.
        works = await asyncio.to_thread(fuse, records)
        works = [w for w in works if worthy(w)][:SHELF_SIZE]
        now = self.clock()

        def save(conn: Conn) -> int:
            old = conn.execute("SELECT COUNT(*) FROM shelf_items WHERE shelf=?", (key,)).fetchone()
            if not works or (not complete and len(works) < old[0] / 2):
                return -1
            ids = list(dict.fromkeys(save_works(conn, works, now)))
            conn.execute("DELETE FROM shelf_items WHERE shelf=?", (key,))
            conn.executemany(
                "INSERT INTO shelf_items (shelf, rank, work_id, refreshed_at) VALUES (?,?,?,?)",
                [(key, rank, wid, int(now * 1000)) for rank, wid in enumerate(ids)],
            )
            return len(ids)

        count = await self.db.run_write(save)
        if count < 0 or not complete:
            self._retry_at[key] = now + self.retry_after
        return max(count, 0)

    async def _load(self, key: str, spec: ShelfSpec) -> tuple[list[Record], bool]:
        if key == "free-classics":
            return await self._classics()
        calls: list[Awaitable[list[Record]]] = []
        if spec.trending:
            calls.append(self.openlibrary.trending())
        if spec.query:
            calls.append(self._subject(spec))
        calls += [self._chart(genre) for genre in spec.charts]
        answers = await asyncio.gather(*calls, return_exceptions=True)
        sources = [a for a in answers if isinstance(a, list)]
        errors = [a for a in answers if isinstance(a, BaseException)]
        for error in errors:
            if not isinstance(error, ProviderUnavailable):
                raise error
        if not sources:
            raise errors[0] if errors else ProviderUnavailable(key, "no sources")
        return interleave(sources), not errors

    async def _subject(self, spec: ShelfSpec) -> list[Record]:
        try:
            return await self.openlibrary.by_subject(spec.query or "", sort=spec.sort)
        except ProviderUnavailable:
            if spec.subject is None:
                raise
            return await self.openlibrary.subject_page(spec.subject)

    async def _chart(self, genre: int) -> list[Record]:
        """A chart, with the full genres, rating, and description of each book."""
        try:
            entries = await self.apple.chart(genre)
        except ProviderUnavailable:
            if genre != 9031:
                raise
            entries = await self.apple.top_paid()
        try:
            details = await self.apple.by_ids(
                [e.provider_id for e in entries], policy=SHELF, background=True
            )
        except ProviderUnavailable:
            return entries
        full = {d.provider_id: d for d in details}
        out = []
        for entry in entries:
            record = full.get(entry.provider_id, entry)
            record.subtitle = record.subtitle or entry.subtitle
            record.genres = list(dict.fromkeys([*record.genres, *entry.genres]))
            out.append(record)
        return out

    async def _classics(self) -> tuple[list[Record], bool]:
        found = await self.db.run_read(_known_classics)
        classics = [
            Record("gutenberg", str(gid), title, authors=[AuthorRef(author)], language="en",
                   first_published=year, genres=["Classics"])
            for gid, title, author, year in CLASSICS
            if found is None or gid in found
        ]  # fmt: skip
        try:
            response = await self.http.get(
                "standardebooks", STANDARD_EBOOKS_FEED, policy=SHELF, kind="xml", background=True
            )
            recent = parse_standard_ebooks(response.body)
        except (ProviderUnavailable, ElementTree.ParseError) as error:
            log.info("no Standard Ebooks feed: %s", error)
            recent = []
        # The classics lead; a new Standard Ebooks title comes after every three of them.
        for index, record in enumerate(classics):
            record.rank = index + index // 3
        for index, record in enumerate(recent):
            record.rank = index * 4 + 3
        return [*classics, *recent], True

    async def fill_covers(self, limit: int = 40) -> None:
        """Give shelf books from other sources their Apple cover, blurb, and rating."""

        def missing(conn: Conn) -> list[tuple[str, list[str]]]:
            rows = conn.execute(
                "SELECT s.work_id, MIN(s.rank) AS best FROM shelf_items s WHERE NOT EXISTS"
                " (SELECT 1 FROM work_identifiers i WHERE i.work_id=s.work_id AND i.scheme='apple')"
                " GROUP BY s.work_id ORDER BY best"
            ).fetchall()
            wanted = [r["work_id"] for r in rows if r["work_id"] not in self._tried_covers][:limit]
            return [
                (
                    wid,
                    [
                        r[0]
                        for r in conn.execute(
                            "SELECT value FROM work_identifiers"
                            " WHERE work_id=? AND scheme='isbn13' LIMIT 8",
                            (wid,),
                        )
                    ],
                )
                for wid in wanted
            ]

        works = await self.db.run_read(missing)
        with_isbn = [(wid, isbns) for wid, isbns in works if isbns]
        for start in range(0, len(with_isbn), 20):
            part = with_isbn[start : start + 20]
            records = await self.apple.by_isbns([i for _, isbns in part for i in isbns])
            await self.db.run_write(_attach_all, [wid for wid, _ in part], records, self.clock())
            self._tried_covers.update(wid for wid, _ in part)
        for wid in [wid for wid, isbns in works if not isbns][:5]:
            record = await self.db.run_read(as_record, wid)
            if record is not None and record.authors:
                term = f"{record.title} {record.authors[0].name}"
                records = await self.apple.search(term, limit=10, background=True)
                await self.db.run_write(attach, wid, records, self.clock())
            self._tried_covers.add(wid)


def _attach_all(conn: Conn, ids: Sequence[str], records: Sequence[Record], now: float) -> None:
    for wid in ids:
        key = conn.execute("SELECT title_key FROM works WHERE id=?", (wid,)).fetchone()
        if key:
            near = [r for r in records if fuzz.ratio(r.title_key, key[0]) >= 80]
            if near:
                attach(conn, wid, near, now)


def _known_classics(conn: Conn) -> set[int] | None:
    """Classics that the Gutenberg index confirms. None when the index is not built yet."""
    try:
        if conn.execute("SELECT 1 FROM gutenberg_fts LIMIT 1").fetchone() is None:
            return None
        ids = [str(c[0]) for c in CLASSICS]
        rows = conn.execute(
            f"SELECT gid, title FROM gutenberg_fts WHERE CAST(gid AS TEXT) IN ({marks(ids)})", ids
        ).fetchall()
    except sqlite3.OperationalError:
        return None
    titles = {int(row["gid"]): row["title"] for row in rows}
    return {
        gid
        for gid, title, *_ in CLASSICS
        if gid in titles and fuzz.token_set_ratio(title_key(title), words(titles[gid])) >= 70
    }


def parse_standard_ebooks(body: bytes) -> list[Record]:
    ns = {"a": "http://www.w3.org/2005/Atom"}
    records = []
    for rank, entry in enumerate(ElementTree.fromstring(body).findall("a:entry", ns)):
        title = entry.findtext("a:title", "", ns).strip()
        names = [n.text.strip() for n in entry.findall("a:author/a:name", ns) if n.text]
        page = entry.findtext("a:id", "", ns).strip()
        if not title or not names or not page:
            continue
        subjects = [
            c.get("term", "")
            for c in entry.findall("a:category", ns)
            if c.get("scheme", "").startswith("https://standardebooks.org")
        ]
        records.append(
            Record(
                "standardebooks",
                page,
                title,
                authors=[AuthorRef(n) for n in names],
                description=entry.findtext("a:summary", None, ns),
                language="en",
                genres=[s for s in subjects if s != "Fiction"],
                rank=rank,
            )
        )
    return records


def kobo_cover_url(conn: Conn, wid: str) -> str | None:
    """The largest upstream cover, for the copy that the Kobo gets."""
    row = conn.execute("SELECT cover_url FROM works WHERE id=?", (resolve_work(conn, wid),))
    found = row.fetchone()
    return cover_at(found[0], 3000) if found else None
