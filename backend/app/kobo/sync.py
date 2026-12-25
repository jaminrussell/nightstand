"""Library sync by snapshot comparison (section 5.3).

A snapshot is what one device has after it applies one response. A sync compares the snapshot
that the device names in its token with what the device should have, sends the difference, and
saves the result as a new snapshot. The answer never depends on the clock, so a repeated request
gets the same difference again.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import re
import secrets
import sqlite3
import uuid
import zlib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

from app.artifacts.store import ArtifactStore
from app.artifacts.validate import split_authors
from app.config import Settings
from app.db import Database, ensure_setting, iso, now_ms
from app.kobo import state as reading
from app.kobo.store_proxy import StoreProxy

log = logging.getLogger(__name__)

MAX_OBJECTS = 100
MAX_LEGACY_TOKEN = 64 * 1024
OLD_SNAPSHOTS_KEPT = 20
CATEGORY = "00000000-0000-0000-0000-000000000001"

# -- Tokens ------------------------------------------------------------------------------------


@dataclass(frozen=True)
class SyncToken:
    """`legacy` is a token of the earlier Calibre-Web NextGen server."""

    kind: Literal["missing", "ours", "damaged", "store", "legacy"]
    snapshot_id: str | None = None
    store_token: str | None = None


def make_token(snapshot_id: str) -> str:
    raw = json.dumps({"v": 1, "app": "kobo", "s": snapshot_id}, separators=(",", ":"))
    return base64.b64encode(raw.encode()).decode()


def _b64decode(text: str) -> bytes:
    text = text.strip().replace("-", "+").replace("_", "/").rstrip("=")
    return base64.b64decode(text + "=" * (-len(text) % 4), validate=True)


def _inflate(data: bytes) -> bytes:
    """Decompress zlib, gzip, or raw deflate data, with a hard size limit."""
    for window in (zlib.MAX_WBITS | 32, -zlib.MAX_WBITS):
        engine = zlib.decompressobj(window)
        try:
            out = engine.decompress(data, MAX_LEGACY_TOKEN + 1)
        except zlib.error:
            continue
        if len(out) > MAX_LEGACY_TOKEN:
            raise ValueError("the token is too large")
        return out
    raise ValueError("the token is not compressed data")


def _store_token_in(value: Any) -> str | None:
    if isinstance(value, dict):
        found = value.get("raw_kobo_store_token")
        if isinstance(found, str) and found:
            return found
        return next((t for v in value.values() if (t := _store_token_in(v))), None)
    return None


def parse_token(header: str | None) -> SyncToken:
    text = (header or "").strip()
    if not text:
        return SyncToken("missing")
    if text.startswith("z1:"):
        try:
            data = json.loads(_inflate(_b64decode(text[3:])))
        except (ValueError, RecursionError):
            log.warning("could not read an old sync token")
            data = None
        return SyncToken("legacy", store_token=_store_token_in(data))
    if "." in text:
        return SyncToken("store", store_token=text)
    try:
        raw = _b64decode(text)
        data = json.loads(raw) if len(raw) <= MAX_LEGACY_TOKEN else None
    except (ValueError, RecursionError):
        data = None
    if isinstance(data, dict):
        if data.get("app") == "kobo" and isinstance(data.get("s"), str):
            return SyncToken("ours", snapshot_id=data["s"])
        if "app" not in data and ("data" in data or "raw_kobo_store_token" in data):
            return SyncToken("legacy", store_token=_store_token_in(data))
    return SyncToken("damaged")


# -- Devices -----------------------------------------------------------------------------------


def touch_device(
    conn: sqlite3.Connection, user_id: int, headers: Mapping[str, str], *, create: bool = True
) -> int | None:
    """Register the calling device. Only a keyed hash of its ID is stored.

    Some requests, such as downloads, can come without the ID. They belong to the device that
    synced last.
    """
    device_id = headers.get("x-kobo-deviceid", "").strip()
    now = now_ms()
    if not device_id:
        row = conn.execute(
            "SELECT id FROM devices WHERE user_id = ? ORDER BY last_sync_at DESC, last_seen DESC",
            (user_id,),
        ).fetchone()
        if row:
            conn.execute("UPDATE devices SET last_seen = ? WHERE id = ?", (now, row["id"]))
            return row["id"]
        if not create:
            return None
        device_id = "unknown"
    key = ensure_setting(conn, "kobo.device_key", lambda: secrets.token_hex(32))
    device_hash = hmac.new(bytes.fromhex(key), device_id.encode(), hashlib.sha256).hexdigest()
    return conn.execute(
        "INSERT INTO devices (user_id, device_hash, model, firmware, first_seen, last_seen)"
        " VALUES (?1, ?2, ?3, ?4, ?5, ?5) ON CONFLICT (user_id, device_hash) DO UPDATE SET"
        " last_seen = excluded.last_seen, model = COALESCE(excluded.model, model),"
        " firmware = COALESCE(excluded.firmware, firmware) RETURNING id",
        (
            user_id,
            device_hash,
            headers.get("x-kobo-devicemodel", "")[:100] or None,
            headers.get("x-kobo-appversion", "")[:100] or None,
            now,
        ),
    ).fetchone()["id"]


# -- Payloads ----------------------------------------------------------------------------------

ITEM_SQL = (
    "SELECT i.*, a.format, a.fixed_layout, a.size_bytes, a.path"
    " FROM library_items i JOIN artifacts a ON a.sha256 = i.kobo_sha"
)


def format_position(position: float | None) -> str | None:
    """1.0 is "1", and 1.5 is "1.5"."""
    return None if position is None else f"{position:.4f}".rstrip("0").rstrip(".")


def _publication_date(published: str | None, created: str) -> str:
    match = re.match(r"(\d{4})(?:-(\d\d))?(?:-(\d\d))?", published or "")
    return f"{match[1]}-{match[2] or '01'}-{match[3] or '01'}T00:00:00Z" if match else created


def book_metadata(item: sqlite3.Row, base_url: str) -> dict[str, Any]:
    """`BookMetadata`. `base_url` is `PUBLIC_BASE_URL/kobo/{token}`."""
    book_id = item["kobo_uuid"]
    if item["format"] == "kepub":
        formats = ["KEPUB"]
    elif item["fixed_layout"]:
        formats = ["EPUB3FL"]
    else:
        formats = ["EPUB3", "EPUB"]
    url = f"{base_url}/v1/books/{book_id}/download/{formats[0].lower()}"
    authors = split_authors(item["author"])
    series: dict[str, Any] = {}
    if item["series_name"]:
        series = {
            "Name": item["series_name"],
            "Number": format_position(item["series_position"]) or "",
            "NumberFloat": item["series_position"] or 0.0,
            "Id": str(uuid.uuid3(uuid.NAMESPACE_DNS, item["series_name"])),
        }
    return {
        "Categories": [CATEGORY],
        "Genre": CATEGORY,
        "ContributorRoles": [{"Name": name} for name in authors],
        "Contributors": authors,
        "CoverImageId": f"{book_id}-{item['cover_rev']}",
        "CrossRevisionId": book_id,
        "EntitlementId": book_id,
        "RevisionId": book_id,
        "WorkId": book_id,
        "CurrentDisplayPrice": {"CurrencyCode": "USD", "TotalAmount": 0},
        "CurrentLoveDisplayPrice": {"TotalAmount": 0},
        "Description": item["description"] or "",
        "DownloadUrls": [
            {
                "Format": name,
                "Size": item["size_bytes"],
                "Platform": "Generic",
                "DrmType": "None",
                "Url": url,
            }
            for name in formats
        ],
        "ExternalIds": [],
        "IsEligibleForKoboLove": False,
        "IsInternetArchive": False,
        "IsPreOrder": False,
        "IsSocialEnabled": True,
        "Language": item["language"].split("-")[0],
        "PhoneticPronunciations": {},
        "PublicationDate": _publication_date(item["published"], iso(item["created_at"]) or ""),
        "Publisher": {"Imprint": "", "Name": item["publisher"] or ""},
        "Title": item["title"],
        "Subtitle": "",
        "Series": series,
    }


def _entitlement(
    book_id: str, created: str, modified: str, *, removed: bool = False, hidden: bool = False
) -> dict[str, Any]:
    return {
        "Accessibility": "Full",
        "ActivePeriod": {"From": created},
        "Created": created,
        "LastModified": modified,
        "CrossRevisionId": book_id,
        "Id": book_id,
        "RevisionId": book_id,
        "IsRemoved": removed,
        "IsHiddenFromArchive": hidden,
        "IsLocked": False,
        "OriginCategory": "Imported",
        "Status": "Active",
    }


def _digest(value: Any) -> str:
    text = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode()).hexdigest()


def _active_book(item: sqlite3.Row, base_url: str) -> tuple[str, dict[str, Any]]:
    """The fingerprint and the payload of a book that belongs on the device."""
    created = iso(item["created_at"]) or ""
    metadata = book_metadata(item, base_url)
    # The fingerprint uses only the metadata time. If a book is taken off and put back between
    # two syncs, nothing changed for the device, so nothing may be sent.
    entitlement = _entitlement(item["kobo_uuid"], created, iso(item["metadata_updated_at"]) or "")
    urls = [{k: v for k, v in url.items() if k != "Url"} for url in metadata["DownloadUrls"]]
    fingerprint = _digest([entitlement, {**metadata, "DownloadUrls": urls}, item["resend_seq"]])
    modified = max(item["metadata_updated_at"], item["kobo_changed_at"])
    return fingerprint, {
        "BookEntitlement": {**entitlement, "LastModified": iso(modified)},
        "BookMetadata": metadata,
    }


def _removed_book(
    conn: sqlite3.Connection, user_id: int, book_id: str, base_url: str, fallback_ms: int
) -> dict[str, Any]:
    item = conn.execute(
        f"{ITEM_SQL} WHERE i.user_id = ? AND i.kobo_uuid = ?", (user_id, book_id)
    ).fetchone()
    if item:
        created = iso(item["created_at"]) or ""
        modified = max(
            item["metadata_updated_at"], item["kobo_changed_at"], item["deleted_at"] or 0
        )
        gone = item["deleted_at"] is not None
        metadata = book_metadata(item, base_url)
    else:
        buried = conn.execute(
            "SELECT * FROM kobo_tombstones WHERE id = ? AND user_id = ?", (book_id, user_id)
        ).fetchone()
        modified, gone = (buried["at"] if buried else fallback_ms), True
        created = iso(modified) or ""
        metadata = {
            "CoverImageId": book_id,
            "CrossRevisionId": book_id,
            "EntitlementId": book_id,
            "RevisionId": book_id,
            "WorkId": book_id,
            "Title": buried["title"] if buried else book_id,
            "Language": "en",
        }
    if gone:
        metadata["DownloadUrls"] = []
    return {
        "BookEntitlement": _entitlement(
            book_id, created, iso(modified) or "", removed=True, hidden=gone
        ),
        "BookMetadata": metadata,
    }


# -- Snapshots ---------------------------------------------------------------------------------


@dataclass
class Snapshot:
    id: str = ""
    created_at: int = 0
    acked_at: int | None = None
    store_token: str | None = None
    books: dict[str, str] = field(default_factory=dict)
    states: dict[str, int] = field(default_factory=dict)
    tags: dict[str, str] = field(default_factory=dict)
    unsure: set[str] = field(default_factory=set)
    unsure_tags: set[str] = field(default_factory=set)
    # The device started with nothing, and some books of that first sync are still to come.
    # Those books also need their reading positions.
    filling: bool = False

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Snapshot:
        data = json.loads(zlib.decompress(row["content"]))
        return cls(
            id=row["id"],
            created_at=row["created_at"],
            acked_at=row["acked_at"],
            store_token=row["store_token"],
            books=data["books"],
            states=data["states"],
            tags=data["tags"],
            unsure=set(data["unsure"]),
            unsure_tags=set(data["unsure_tags"]),
            filling=data["filling"],
        )

    def content(self) -> bytes:
        data = {
            "books": self.books,
            "states": self.states,
            "tags": self.tags,
            "unsure": sorted(self.unsure),
            "unsure_tags": sorted(self.unsure_tags),
            "filling": self.filling,
        }
        return zlib.compress(json.dumps(data, separators=(",", ":")).encode())

    def copy(self) -> Snapshot:
        return Snapshot(
            store_token=self.store_token,
            books=dict(self.books),
            states=dict(self.states),
            tags=dict(self.tags),
            unsure=set(self.unsure),
            unsure_tags=set(self.unsure_tags),
            filling=self.filling,
        )

    def same_as(self, other: Snapshot) -> bool:
        """Compare without `states`: noting a state that we did not send needs no new token."""
        return (
            self.books == other.books
            and self.tags == other.tags
            and self.unsure == other.unsure
            and self.unsure_tags == other.unsure_tags
            and self.filling == other.filling
            and self.store_token == other.store_token
        )


def _changed_keys(a: Mapping[str, Any], b: Mapping[str, Any]) -> set[str]:
    return {key for key in a.keys() | b.keys() if a.get(key) != b.get(key)}


def newest_contents(conn: sqlite3.Connection, user_id: int) -> set[str]:
    """Book IDs that a device can still have, after the newest answer to each device."""
    rows = conn.execute(
        "SELECT s.* FROM sync_snapshots s JOIN devices d ON d.id = s.device_id"
        " WHERE d.user_id = ? AND s.created_at ="
        " (SELECT MAX(created_at) FROM sync_snapshots WHERE device_id = d.id)",
        (user_id,),
    )
    found: set[str] = set()
    for row in rows:
        snapshot = Snapshot.from_row(row)
        found |= snapshot.books.keys() | snapshot.unsure
    return found


# -- The difference ----------------------------------------------------------------------------


@dataclass
class Plan:
    """The answer to one sync request, before it is saved."""

    base: Snapshot | None
    next: Snapshot
    objects: list[dict[str, Any]] = field(default_factory=list)
    # Deliveries to update: (uuid, sha256, fingerprint, the device certainly does not have it)
    sent: list[tuple[str, str, str, bool]] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    confirmed_items: list[int] = field(default_factory=list)


class _Planner:
    def __init__(
        self,
        conn: sqlite3.Connection,
        store: ArtifactStore,
        user_id: int,
        device_id: int,
        token: SyncToken,
        base_url: str,
        limit: int,
    ) -> None:
        self.conn, self.store = conn, store
        self.user_id, self.device_id = user_id, device_id
        self.token, self.base_url, self.limit = token, base_url, limit

    def plan(self) -> Plan:
        base, unsure, unsure_tags = self._baseline()
        start = base.copy() if base else Snapshot(store_token=self.token.store_token)
        start.unsure, start.unsure_tags = unsure, unsure_tags
        start.filling = base is None or base.filling
        self.result = Plan(base, start)
        if base and self.token.kind == "ours":
            self._acknowledge(base)

        wanted, damaged = self._wanted()
        if self.token.kind in ("ours", "damaged"):
            self._trust_downloads(wanted)
        self._emit_books(wanted, damaged)
        waiting = wanted.keys() - self.result.next.books.keys()
        self.result.next.filling = start.filling and bool(waiting)
        self._emit_states(wanted)
        self._emit_tags()
        return self.result

    @property
    def _full(self) -> bool:
        return len(self.result.objects) >= self.limit

    # -- Step 1: what the device has --

    def _baseline(self) -> tuple[Snapshot | None, set[str], set[str]]:
        rows = self.conn.execute(
            "SELECT * FROM sync_snapshots WHERE device_id = ? ORDER BY created_at",
            (self.device_id,),
        ).fetchall()
        history = [Snapshot.from_row(row) for row in rows]
        acked = next((s for s in reversed(history) if s.acked_at is not None), None)
        base = None
        if self.token.kind == "ours":
            base = next((s for s in history if s.id == self.token.snapshot_id), None)
        if base is None and self.token.kind in ("ours", "damaged"):
            log.warning("device %s sent an unknown sync token", self.device_id)
            self.token = SyncToken("damaged")
            base = acked

        # The device can apply a page and then lose the new token. We cannot know, so every ID
        # that a later page touched is unsure, and gets sent again or removed again.
        unsure = set(base.unsure) if base else set()
        unsure_tags = set(base.unsure_tags) if base else set()
        if base:
            later = [s for s in history if s.created_at > base.created_at]
        else:
            later = [s for s in history if acked is None or s.created_at >= acked.created_at]
        for snapshot in later:
            unsure |= _changed_keys(base.books if base else {}, snapshot.books) | snapshot.unsure
            unsure_tags |= _changed_keys(base.tags if base else {}, snapshot.tags)
            unsure_tags |= snapshot.unsure_tags
        return base, unsure, unsure_tags

    def _acknowledge(self, base: Snapshot) -> None:
        now = now_ms()
        self.conn.execute(
            "UPDATE sync_snapshots SET acked_at = ? WHERE id = ? AND acked_at IS NULL",
            (now, base.id),
        )
        rows = self.conn.execute(
            "SELECT v.kobo_uuid, i.id FROM deliveries v"
            " LEFT JOIN library_items i ON i.kobo_uuid = v.kobo_uuid"
            " WHERE v.device_id = ? AND v.completed_at IS NOT NULL AND v.confirmed_at IS NULL",
            (self.device_id,),
        ).fetchall()
        for row in rows:
            if row["kobo_uuid"] in base.books:
                self.conn.execute(
                    "UPDATE deliveries SET confirmed_at = ? WHERE device_id = ? AND kobo_uuid = ?"
                    " AND completed_at IS NOT NULL",
                    (now, self.device_id, row["kobo_uuid"]),
                )
                if row["id"]:
                    self.result.confirmed_items.append(row["id"])

    # -- Step 2: what the device should have --

    def _wanted(self) -> tuple[dict[str, tuple[sqlite3.Row, str, dict[str, Any]]], set[str]]:
        """Books to have, and damaged books. Damaged ones are not sent and not removed."""
        rows = self.conn.execute(
            f"{ITEM_SQL} WHERE i.user_id = ? AND i.on_kobo = 1 AND i.deleted_at IS NULL"
            " ORDER BY i.created_at, i.id",
            (self.user_id,),
        ).fetchall()
        wanted, damaged = {}, set()
        for item in rows:
            intact = self.store.is_intact(item["path"], item["size_bytes"])
            if intact and item["damaged_at"] is not None:
                intact = self.store.recheck(self.conn, item["kobo_sha"])
            if not intact:
                self.store.mark_damaged(self.conn, item["kobo_sha"])
                log.error("the file of book %s is damaged; not sending it", item["id"])
                damaged.add(item["kobo_uuid"])
                continue
            wanted[item["kobo_uuid"]] = (item, *_active_book(item, self.base_url))
        return wanted, damaged

    def _trust_downloads(
        self, wanted: Mapping[str, tuple[sqlite3.Row, str, dict[str, Any]]]
    ) -> None:
        """A finished download proves that the device has the book, whatever its token says."""
        rows = self.conn.execute(
            "SELECT kobo_uuid, sha256, proven FROM deliveries"
            " WHERE device_id = ? AND proven IS NOT NULL",
            (self.device_id,),
        )
        for row in rows:
            book = wanted.get(row["kobo_uuid"])
            if book and row["proven"] == book[1] and row["sha256"] == book[0]["kobo_sha"]:
                self.result.next.books[row["kobo_uuid"]] = book[1]
                self.result.next.unsure.discard(row["kobo_uuid"])

    # -- Step 3: the difference --

    def _emit_books(
        self,
        wanted: Mapping[str, tuple[sqlite3.Row, str, dict[str, Any]]],
        damaged: set[str],
    ) -> None:
        after, objects = self.result.next, self.result.objects
        fallback = self.result.base.created_at if self.result.base else 0
        for book_id in sorted((after.books.keys() | after.unsure) - wanted.keys() - damaged):
            if self._full:
                return
            payload = _removed_book(self.conn, self.user_id, book_id, self.base_url, fallback)
            objects.append({"ChangedEntitlement": payload})
            after.books.pop(book_id, None)
            after.states.pop(book_id, None)
            after.unsure.discard(book_id)
            self.result.removed.append(book_id)

        new = [book_id for book_id in wanted if book_id not in after.books]
        changed = [
            book_id
            for book_id, (_, fingerprint, _) in wanted.items()
            if book_id in after.books
            and (after.books[book_id] != fingerprint or book_id in after.unsure)
        ]
        for book_id in new + changed:
            if self._full:
                return
            item, fingerprint, payload = wanted[book_id]
            kind = "ChangedEntitlement" if book_id in after.books else "NewEntitlement"
            absent = kind == "NewEntitlement" and book_id not in after.unsure
            if kind == "NewEntitlement" and (row := self._state(book_id)):
                mine = row["origin_device_id"] == self.device_id
                needed = absent or after.filling or not mine
                if needed and reading.is_sendable(row):
                    created = iso(item["created_at"]) or ""
                    payload = {**payload, "ReadingState": reading.state_payload(row, created)}
                    after.states[book_id] = row["rev"]
            objects.append({kind: payload})
            after.books[book_id] = fingerprint
            after.unsure.discard(book_id)
            self.result.sent.append((book_id, item["kobo_sha"], fingerprint, absent))

    def _state(self, book_id: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM reading_states WHERE user_id = ? AND kobo_uuid = ?",
            (self.user_id, book_id),
        ).fetchone()

    def _emit_states(
        self, wanted: Mapping[str, tuple[sqlite3.Row, str, dict[str, Any]]]
    ) -> None:
        after = self.result.next
        rows = self.conn.execute(
            "SELECT * FROM reading_states WHERE user_id = ? ORDER BY kobo_uuid", (self.user_id,)
        ).fetchall()
        for row in rows:
            book_id = row["kobo_uuid"]
            if (
                book_id not in wanted
                or book_id not in after.books
                or after.states.get(book_id) == row["rev"]
            ):
                continue
            if row["origin_device_id"] != self.device_id and reading.is_sendable(row):
                if self._full:
                    return
                created = iso(wanted[book_id][0]["created_at"]) or ""
                payload = {"ReadingState": reading.state_payload(row, created)}
                self.result.objects.append({"ChangedReadingState": payload})
            after.states[book_id] = row["rev"]

    def _emit_tags(self) -> None:
        after, objects = self.result.next, self.result.objects
        tags: dict[str, dict[str, Any]] = {}
        for row in self.conn.execute(
            "SELECT * FROM collections WHERE user_id = ? ORDER BY created_at, id", (self.user_id,)
        ).fetchall():
            members = [
                m
                for m in self.conn.execute(
                    "SELECT i.kobo_uuid, c.added_at FROM collection_items c"
                    " JOIN library_items i ON i.id = c.item_id"
                    " WHERE c.collection_id = ? ORDER BY c.added_at, i.id",
                    (row["id"],),
                )
                if m["kobo_uuid"] in after.books
            ]
            tags[row["id"]] = {
                "Id": row["id"],
                "Name": row["name"],
                "Type": "UserTag",
                "Created": iso(row["created_at"]),
                "LastModified": iso(max([row["updated_at"], *(m["added_at"] for m in members)])),
                "Items": [
                    {"RevisionId": m["kobo_uuid"], "Type": "ProductRevisionTagItem"}
                    for m in members
                ],
            }
        for tag_id, tag in tags.items():
            fingerprint = _digest(tag)
            if after.tags.get(tag_id) == fingerprint and tag_id not in after.unsure_tags:
                continue
            if self._full:
                return
            objects.append({"ChangedTag" if tag_id in after.tags else "NewTag": {"Tag": tag}})
            after.tags[tag_id] = fingerprint
            after.unsure_tags.discard(tag_id)
        for tag_id in sorted((after.tags.keys() | after.unsure_tags) - tags.keys()):
            if self._full:
                return
            buried = self.conn.execute(
                "SELECT at FROM kobo_tombstones WHERE id = ? AND user_id = ?",
                (tag_id, self.user_id),
            ).fetchone()
            at = buried["at"] if buried else 0
            objects.append({"DeletedTag": {"Tag": {"Id": tag_id, "LastModified": iso(at)}}})
            after.tags.pop(tag_id, None)
            after.unsure_tags.discard(tag_id)


# -- Step 4: save ------------------------------------------------------------------------------


def _save_plan(conn: sqlite3.Connection, device_id: int, plan: Plan) -> str:
    """Save the new snapshot, and return the token for the device."""
    now = now_ms()
    if plan.base is None:  # maybe a factory reset: a download from before proves nothing now
        conn.execute(
            "UPDATE deliveries SET proven = NULL, ranges = '[]', partial = '[]'"
            " WHERE device_id = ?",
            (device_id,),
        )
    for book_id in plan.removed:
        conn.execute(
            "UPDATE deliveries SET fingerprint = NULL, proven = NULL, ranges = '[]', partial = '[]',"
            " completed_at = NULL, confirmed_at = NULL WHERE device_id = ? AND kobo_uuid = ?",
            (device_id, book_id),
        )
    for book_id, sha, fingerprint, absent in plan.sent:
        if absent:  # a new start: nothing from before is still true
            conn.execute(
                "DELETE FROM deliveries WHERE device_id = ? AND kobo_uuid = ?",
                (device_id, book_id),
            )
        # `fingerprint` is what a finished download will prove. After a second, different one was
        # sent, nobody knows which one the device applied, so it becomes NULL.
        conn.execute(
            "INSERT INTO deliveries (device_id, kobo_uuid, sha256, fingerprint)"
            " VALUES (?, ?, ?, ?) ON CONFLICT (device_id, kobo_uuid, sha256) DO UPDATE SET"
            " fingerprint = CASE WHEN fingerprint = excluded.fingerprint THEN fingerprint END,"
            " proven = CASE WHEN proven = excluded.fingerprint THEN proven END",
            (device_id, book_id, sha, fingerprint),
        )
    conn.execute(
        "UPDATE devices SET last_sync_at = ?, last_sync_ok = 1 WHERE id = ?", (now, device_id)
    )
    if plan.base and not plan.objects and plan.next.same_as(plan.base):
        return make_token(plan.base.id)

    newest = conn.execute(
        "SELECT MAX(created_at) AS at FROM sync_snapshots WHERE device_id = ?", (device_id,)
    ).fetchone()["at"]
    snapshot_id = secrets.token_hex(12)
    conn.execute(
        "INSERT INTO sync_snapshots (id, device_id, parent_id, content, store_token, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (
            snapshot_id,
            device_id,
            plan.base.id if plan.base else None,
            plan.next.content(),
            plan.next.store_token,
            max(now, (newest or 0) + 1),  # strictly increasing: the order matters
        ),
    )
    conn.execute(
        "DELETE FROM sync_snapshots WHERE device_id = ?1 AND created_at <"
        " (SELECT created_at FROM sync_snapshots WHERE device_id = ?1 AND created_at <"
        "   (SELECT MAX(created_at) FROM sync_snapshots"
        "    WHERE device_id = ?1 AND acked_at IS NOT NULL)"
        "  ORDER BY created_at DESC LIMIT 1 OFFSET ?2)",
        (device_id, OLD_SNAPSHOTS_KEPT - 1),
    )
    return make_token(snapshot_id)


@dataclass
class SyncResult:
    objects: list[dict[str, Any]]
    headers: dict[str, str]
    changed_items: list[int]


class LibrarySync:
    def __init__(
        self,
        settings: Settings,
        db: Database,
        store: ArtifactStore,
        proxy: StoreProxy,
        page_size: int = MAX_OBJECTS,
    ) -> None:
        self.settings, self.db, self.store, self.proxy = settings, db, store, proxy
        self.page_size = page_size
        self._locks: dict[int, asyncio.Lock] = {}

    async def sync(
        self,
        user_id: int,
        device_id: int,
        base_url: str,
        headers: Mapping[str, str],
        query: str = "",
    ) -> SyncResult:
        """Answer one `GET /v1/library/sync`. Any error leaves the device as it is."""
        # One sync at a time for each device, so that two requests cannot fork its history.
        async with self._locks.setdefault(device_id, asyncio.Lock()):
            token = parse_token(headers.get("x-kobo-synctoken"))
            plan = await self.db.run_write(
                self._plan, user_id, device_id, token, base_url, self.page_size
            )
            out: dict[str, str] = {}
            if self.settings.kobo_store_proxy and len(plan.objects) < self.page_size:
                out = await self._merge_store(plan, headers, query)
            out["x-kobo-synctoken"] = await self.db.run_write(_save_plan, device_id, plan)
        changed = await self.db.run_read(_item_ids, [*plan.removed, *(s[0] for s in plan.sent)])
        return SyncResult(plan.objects, out, sorted({*changed, *plan.confirmed_items}))

    def _plan(
        self,
        conn: sqlite3.Connection,
        user_id: int,
        device_id: int,
        token: SyncToken,
        base_url: str,
        limit: int,
    ) -> Plan:
        return _Planner(conn, self.store, user_id, device_id, token, base_url, limit).plan()

    async def _merge_store(
        self, plan: Plan, headers: Mapping[str, str], query: str
    ) -> dict[str, str]:
        """Add the results of the Kobo Store. When it fails, keep its old token for next time."""
        answer = await self.proxy.library_sync(headers, query, plan.next.store_token)
        if answer is None:
            return {}
        if plan.objects and len(plan.objects) + len(answer.objects) > self.page_size:
            return {}  # does not fit; the store sends the same results again next time
        plan.objects.extend(answer.objects)
        plan.next.store_token = answer.token or plan.next.store_token
        return answer.headers


def _item_ids(conn: sqlite3.Connection, book_ids: Iterable[str]) -> list[int]:
    found = []
    for book_id in book_ids:
        found += conn.execute(
            "SELECT id FROM library_items WHERE kobo_uuid = ? AND deleted_at IS NULL", (book_id,)
        ).fetchall()
    return [row["id"] for row in found]
