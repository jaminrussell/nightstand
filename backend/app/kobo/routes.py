"""All `/kobo/{token}/*` routes (section 5.1)."""

from __future__ import annotations

import json
import logging
import re
import secrets
import sqlite3
import uuid
from typing import Annotated, Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse, Response

from app.artifacts.store import ArtifactStore, next_stamp
from app.auth import ApiError, User, get_auth
from app.config import Settings
from app.db import Database, iso, now_ms
from app.events import EventBus
from app.kobo import covers, resources
from app.kobo import state as reading
from app.kobo.download import Delivery, FileDamaged, FileDownload, Range, record_transfer
from app.kobo.store_proxy import KoboJSON, StoreProxy, read_body, to_response
from app.kobo.sync import ITEM_SQL, LibrarySync, book_metadata, touch_device

log = logging.getLogger(__name__)
router = APIRouter(prefix="/kobo/{token}", include_in_schema=False)

COVER_CDN = "https://cdn.kobo.com/book-images"
MAX_NAME = 200


class KoboService:
    """What the Kobo routes need. `routes_core.install_core` makes one."""

    def __init__(
        self,
        settings: Settings,
        db: Database,
        store: ArtifactStore,
        bus: EventBus,
        proxy: StoreProxy | None = None,
    ) -> None:
        self.settings, self.db, self.store, self.bus = settings, db, store, bus
        self.proxy = proxy or StoreProxy(settings)
        self.sync = LibrarySync(settings, db, store, self.proxy)

    def publish_delivery(self, user_id: int, delivery: Delivery | None) -> None:
        if delivery and delivery.item_id:
            self.bus.publish_library(user_id, delivery.item_id)
            for job_id in delivery.job_ids:
                self.bus.publish_job(user_id, job_id)


class Call:
    """One authenticated request from a Kobo."""

    def __init__(self, token: str, request: Request) -> None:
        self.user: User = get_auth(request).user_for_token("kobo", token, request)
        self.request = request
        self.kobo: KoboService = request.app.state.kobo
        self.db, self.settings = self.kobo.db, self.kobo.settings
        self.base_url = f"{self.settings.public_base_url}/kobo/{token}"

    async def touch(self) -> int:
        device_id = await self.db.run_write(touch_device, self.user.id, self.request.headers)
        assert device_id is not None
        return device_id

    async def json(self, body: bytes | None = None) -> dict[str, Any]:
        try:
            data = json.loads(await read_body(self.request) if body is None else body)
        except (ValueError, RecursionError):
            data = None
        if not isinstance(data, dict):
            raise ApiError(400, "BAD_REQUEST", "The body is not a JSON object.")
        return data


KoboCall = Annotated[Call, Depends()]


# -- Start and sign-in -------------------------------------------------------------------------


@router.get("/v1/initialization")
async def initialization(call: KoboCall) -> Response:
    await call.touch()
    result = await resources.initialize(
        call.settings,
        call.db,
        call.kobo.proxy,
        call.request.headers,
        call.base_url,
        call.request.url.query,
    )
    if result.expired is not None:
        return to_response(result.expired)
    return KoboJSON({"Resources": result.resources}, headers=resources.API_TOKEN_HEADER)


@router.post("/v1/auth/device")
@router.post("/v1/auth/refresh")
async def auth_device(call: KoboCall) -> Response:
    await call.touch()
    raw = await read_body(call.request)
    if call.kobo.proxy.enabled:
        path = "/v1/auth/" + call.request.url.path.rsplit("/", 1)[1]
        answer = await call.kobo.proxy.call("POST", path, call.request.headers, body=raw)
        if answer is not None and answer.status_code < 500:
            return to_response(answer)
    try:
        user_key = json.loads(raw).get("UserKey", "")
    except (ValueError, AttributeError, RecursionError):
        user_key = ""
    return KoboJSON(
        {
            "AccessToken": secrets.token_urlsafe(24),
            "RefreshToken": secrets.token_urlsafe(24),
            "TokenType": "Bearer",
            "TrackingId": str(uuid.uuid4()),
            "UserKey": user_key if isinstance(user_key, str) else "",
        }
    )


@router.api_route("/oauth/{path:path}", methods=["GET", "POST"])
def oauth(call: KoboCall, path: str) -> Response:
    if call.kobo.proxy.enabled:
        raise ApiError(404, "NOT_FOUND", "Not found.")
    base = f"{call.base_url}/oauth"
    if path == ".well-known/openid-configuration":
        return KoboJSON(
            {
                "issuer": base,
                "authorization_endpoint": f"{base}/connect/authorize",
                "token_endpoint": f"{base}/connect/token",
            }
        )
    return KoboJSON(
        {
            "access_token": secrets.token_urlsafe(24),
            "refresh_token": secrets.token_urlsafe(24),
            "token_type": "Bearer",
            "expires_in": 3600,
        }
    )


# -- Library sync ------------------------------------------------------------------------------


def _mark_failed(conn: sqlite3.Connection, device_id: int) -> None:
    conn.execute("UPDATE devices SET last_sync_ok = 0 WHERE id = ?", (device_id,))


@router.get("/v1/library/sync")
async def library_sync(call: KoboCall) -> Response:
    kobo, user_id = call.kobo, call.user.id
    device_id: int | None = None
    try:
        device_id = await call.touch()
        result = await kobo.sync.sync(
            user_id, device_id, call.base_url, call.request.headers, call.request.url.query
        )
    except Exception:
        # Never answer an error with an empty list: the device would treat it as the truth.
        log.exception("library sync failed")
        if device_id is not None:
            try:
                await call.db.run_write(_mark_failed, device_id)
            except sqlite3.Error:
                log.warning("could not record the failed sync")
        error = {"ResponseStatus": {"ErrorCode": "ServiceUnavailable", "Message": "Try again."}}
        return KoboJSON(error, 503, headers={"Retry-After": "30"})
    kobo.bus.publish_kobo(user_id)
    for item_id in result.changed_items:
        kobo.bus.publish_library(user_id, item_id)
    return KoboJSON(result.objects, headers=result.headers)


# -- Books -------------------------------------------------------------------------------------


def _live_item(conn: sqlite3.Connection, user_id: int, book_id: str) -> sqlite3.Row | None:
    return conn.execute(
        f"{ITEM_SQL} WHERE i.user_id = ? AND i.kobo_uuid = ? AND i.deleted_at IS NULL",
        (user_id, book_id),
    ).fetchone()


def _was_ours(conn: sqlite3.Connection, user_id: int, book_id: str) -> bool:
    """A deleted book, or the old ID of a replaced file. The Kobo Store does not know it."""
    return (
        conn.execute(
            "SELECT 1 FROM kobo_tombstones WHERE id = ?1 AND user_id = ?2 UNION ALL"
            " SELECT 1 FROM library_items WHERE kobo_uuid = ?1 AND user_id = ?2",
            (book_id, user_id),
        ).fetchone()
        is not None
    )


@router.get("/v1/library/{book_id}/metadata")
async def metadata(call: KoboCall, book_id: str) -> Response:
    item = await call.db.run_read(_live_item, call.user.id, book_id)
    if item is None:
        return await call.kobo.proxy.forward(call.request)
    return KoboJSON([book_metadata(item, call.base_url)])


@router.get("/v1/library/{book_id}/state")
async def get_state(call: KoboCall, book_id: str) -> Response:
    def load(conn: sqlite3.Connection) -> dict[str, Any] | None:
        item = _live_item(conn, call.user.id, book_id)
        if item is None:
            return None
        created = iso(item["created_at"]) or ""
        row = conn.execute(
            "SELECT * FROM reading_states WHERE user_id = ? AND kobo_uuid = ?",
            (call.user.id, book_id),
        ).fetchone()
        return (
            reading.state_payload(row, created) if row else reading.empty_state(book_id, created)
        )

    state = await call.db.run_read(load)
    if state is None:
        return await call.kobo.proxy.forward(call.request)
    return KoboJSON([state])


@router.put("/v1/library/{book_id}/state")
async def put_state(call: KoboCall, book_id: str) -> Response:
    raw = await read_body(call.request)

    def save(conn: sqlite3.Connection) -> tuple[bool, Delivery | None]:
        device_id = touch_device(conn, call.user.id, call.request.headers)
        assert device_id is not None
        return reading.put_state(conn, call.user.id, device_id, book_id, states[0])

    try:
        if not await call.db.run_read(_was_ours, call.user.id, book_id):
            return await call.kobo.proxy.forward(call.request, body=raw)
        states = (await call.json(raw)).get("ReadingStates")
        if not isinstance(states, list) or not states or not isinstance(states[0], dict):
            raise ApiError(400, "BAD_REQUEST", "ReadingStates is missing.")
        _, delivery = await call.db.run_write(save)
        item = await call.db.run_read(_live_item, call.user.id, book_id)
    except sqlite3.Error:
        log.exception("could not save a reading state")
        # Not "Success": the device keeps its state and tries again.
        return KoboJSON({"RequestResult": "Failure", "UpdateResults": []}, 500)
    call.kobo.publish_delivery(call.user.id, delivery)
    if item and not delivery:
        call.kobo.bus.publish_library(call.user.id, item["id"])
    success = {"Result": "Success"}
    result = {
        "EntitlementId": book_id,
        "CurrentBookmarkResult": success,
        "StatisticsResult": success,
        "StatusInfoResult": success,
    }
    return KoboJSON({"RequestResult": "Success", "UpdateResults": [result]})


@router.delete("/v1/library/{book_id}")
async def remove_book(call: KoboCall, book_id: str) -> Response:
    """The reader removed the book on the device. The server keeps the file."""

    def remove(conn: sqlite3.Connection) -> int | None:
        device_id = touch_device(conn, call.user.id, call.request.headers)
        item = _live_item(conn, call.user.id, book_id)
        if item is None:
            return None
        # The device no longer has the book, although its token says so. The new `resend_seq`
        # makes sure that the book goes out again if the reader selects it later.
        conn.execute(
            "UPDATE library_items SET on_kobo = 0, resend_seq = resend_seq + 1,"
            " kobo_changed_at = ? WHERE id = ?",
            (next_stamp(item["kobo_changed_at"]), item["id"]),
        )
        conn.execute(
            "UPDATE deliveries SET proven = NULL, ranges = '[]', partial = '[]',"
            " completed_at = NULL, confirmed_at = NULL WHERE device_id = ? AND kobo_uuid = ?",
            (device_id, book_id),
        )
        return item["id"]

    if not await call.db.run_read(_was_ours, call.user.id, book_id):
        return await call.kobo.proxy.forward(call.request)
    item_id = await call.db.run_write(remove)
    if item_id is not None:
        call.kobo.bus.publish_library(call.user.id, item_id)
    return Response(status_code=204)


@router.api_route("/v1/books/{book_id}/download/{format}", methods=["GET", "HEAD"])
async def download(call: KoboCall, book_id: str, format: str) -> Response:
    """The stored bytes. `format` is only a hint; each book has one file for the Kobo."""
    kobo, user_id = call.kobo, call.user.id
    item = await call.db.run_read(_live_item, user_id, book_id)
    if item is None:
        if await call.db.run_read(_was_ours, user_id, book_id):
            raise ApiError(404, "NOT_FOUND", "This book is not in the library.")
        return await kobo.proxy.forward(call.request)
    device_id = await call.touch()

    async def on_sent(sent: Range, finished: bool) -> None:
        delivery = await call.db.run_write(
            record_transfer, device_id, book_id, item["kobo_sha"], item["size_bytes"], sent, finished
        )
        kobo.publish_delivery(user_id, delivery)

    try:
        return FileDownload(
            kobo.store.path(item["path"]),
            item["size_bytes"],
            item["kobo_sha"],
            item["title"],
            call.request,
            on_sent,
        )
    except FileDamaged:
        log.error("refused to send the damaged file of book %s", item["id"])
        await call.db.run_write(kobo.store.mark_damaged, item["kobo_sha"])
        kobo.bus.publish_library(user_id, item["id"])
        raise ApiError(503, "FILE_DAMAGED", "The stored file is damaged.") from None


# -- Covers ------------------------------------------------------------------------------------


@router.api_route("/images/{image_id}/{w:int}/{h:int}/{grey}/image.jpg", methods=["GET", "HEAD"])
@router.api_route(
    "/images/{image_id}/{w:int}/{h:int}/{quality}/{grey}/image.jpg", methods=["GET", "HEAD"]
)
@router.api_route("/{image_id}/{w:int}/{h:int}/{grey}/image.jpg", methods=["GET", "HEAD"])
@router.api_route(
    "/{image_id}/{w:int}/{h:int}/{quality}/{grey}/image.jpg", methods=["GET", "HEAD"]
)
def cover(call: KoboCall, image_id: str, w: int, h: int, grey: str) -> Response:
    with call.db.read() as conn:
        item = covers.find_item(conn, call.user.id, image_id)
    if item is None:
        if not call.kobo.proxy.enabled:
            raise ApiError(404, "NOT_FOUND", "Not found.")
        return RedirectResponse(f"{COVER_CDN}/{quote(image_id, safe='')}/{w}/{h}/false/image.jpg")
    data = covers.render(call.kobo.store, item, w, h, grey.lower() == "true")
    headers = {"Cache-Control": "private, max-age=31536000"}
    if call.request.method == "HEAD":
        return Response(
            media_type="image/jpeg", headers={**headers, "Content-Length": str(len(data))}
        )
    return Response(data, media_type="image/jpeg", headers=headers)


# -- Collections -------------------------------------------------------------------------------


def _tag_name(data: dict[str, Any]) -> str:
    name = data.get("Name")
    if not isinstance(name, str) or not name.strip():
        raise ApiError(400, "BAD_REQUEST", "Name is missing.")
    return name.strip()[:MAX_NAME]


def _free_name(conn: sqlite3.Connection, user_id: int, name: str, tag_id: str) -> str:
    taken = {
        row["name"]
        for row in conn.execute(
            "SELECT name FROM collections WHERE user_id = ? AND id != ?", (user_id, tag_id)
        )
    }
    candidate, number = name, 1
    while candidate in taken:
        number += 1
        candidate = f"{name} ({number})"
    return candidate


def _tag_items(conn: sqlite3.Connection, user_id: int, data: dict[str, Any]) -> list[int]:
    """Our items in a request. Store books have no row here, so they are ignored."""
    entries = data.get("Items")
    found: list[int] = []
    for entry in entries if isinstance(entries, list) else []:
        book_id = entry.get("RevisionId") if isinstance(entry, dict) else None
        row = isinstance(book_id, str) and _live_item(conn, user_id, book_id)
        if row:
            found.append(row["id"])
    return found


def _add_items(conn: sqlite3.Connection, tag_id: str, item_ids: list[int]) -> None:
    now = now_ms()
    conn.executemany(
        "INSERT INTO collection_items VALUES (?, ?, ?) ON CONFLICT DO NOTHING",
        [(tag_id, item_id, now) for item_id in item_ids],
    )


def _touch_tag(conn: sqlite3.Connection, tag_id: str) -> None:
    conn.execute(
        "UPDATE collections SET updated_at = MAX(?, updated_at + 1000) WHERE id = ?",
        (now_ms(), tag_id),
    )


def _own_tag(conn: sqlite3.Connection, user_id: int, tag_id: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM collections WHERE id = ? AND user_id = ?", (tag_id, user_id)
    ).fetchone()
    return row is not None


def delete_collection(conn: sqlite3.Connection, user_id: int, tag_id: str) -> bool:
    row = conn.execute(
        "DELETE FROM collections WHERE id = ? AND user_id = ? RETURNING name", (tag_id, user_id)
    ).fetchone()
    if row:
        conn.execute(
            "INSERT INTO kobo_tombstones VALUES (?, ?, 'tag', ?, ?) ON CONFLICT (id) DO NOTHING",
            (tag_id, user_id, row["name"], now_ms()),
        )
    return row is not None


@router.post("/v1/library/tags")
async def create_tag(call: KoboCall) -> Response:
    data = await call.json()
    name = _tag_name(data)

    def create(conn: sqlite3.Connection) -> str:
        row = conn.execute(
            "SELECT id FROM collections WHERE user_id = ? AND name = ?", (call.user.id, name)
        ).fetchone()
        tag_id = row["id"] if row else str(uuid.uuid4())
        if row is None:
            now = now_ms()
            conn.execute(
                "INSERT INTO collections VALUES (?, ?, ?, ?, ?)",
                (tag_id, call.user.id, name, now, now),
            )
        _add_items(conn, tag_id, _tag_items(conn, call.user.id, data))
        return tag_id

    return KoboJSON(await call.db.run_write(create), 201)


# An unknown collection gets 200 below. After a 404, the device asks again at every sync.


@router.put("/v1/library/tags/{tag_id}")
async def rename_tag(call: KoboCall, tag_id: str) -> Response:
    name = _tag_name(await call.json())

    def rename(conn: sqlite3.Connection) -> None:
        if _own_tag(conn, call.user.id, tag_id):
            free = _free_name(conn, call.user.id, name, tag_id)
            conn.execute("UPDATE collections SET name = ? WHERE id = ?", (free, tag_id))
            _touch_tag(conn, tag_id)

    await call.db.run_write(rename)
    return KoboJSON({})


@router.delete("/v1/library/tags/{tag_id}")
async def delete_tag(call: KoboCall, tag_id: str) -> Response:
    await call.db.run_write(delete_collection, call.user.id, tag_id)
    return KoboJSON({})


@router.post("/v1/library/tags/{tag_id}/items")
async def add_tag_items(call: KoboCall, tag_id: str) -> Response:
    data = await call.json()

    def add(conn: sqlite3.Connection) -> bool:
        if not _own_tag(conn, call.user.id, tag_id):
            return False
        _add_items(conn, tag_id, _tag_items(conn, call.user.id, data))
        _touch_tag(conn, tag_id)
        return True

    return KoboJSON({}, 201 if await call.db.run_write(add) else 200)


@router.post("/v1/library/tags/{tag_id}/items/delete")
async def remove_tag_items(call: KoboCall, tag_id: str) -> Response:
    data = await call.json()

    def remove(conn: sqlite3.Connection) -> None:
        if _own_tag(conn, call.user.id, tag_id):
            conn.executemany(
                "DELETE FROM collection_items WHERE collection_id = ? AND item_id = ?",
                [(tag_id, item_id) for item_id in _tag_items(conn, call.user.id, data)],
            )
            _touch_tag(conn, tag_id)

    await call.db.run_write(remove)
    return KoboJSON({})


# -- Everything else ---------------------------------------------------------------------------

_BENEFITS = re.compile(r"v1/user/loyalty/benefits/?")
_TESTS = re.compile(r"v1/analytics/gettests/?")


@router.api_route("/{path:path}", methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"])
async def other(call: KoboCall, path: str) -> Response:
    if not call.kobo.proxy.enabled:
        if _BENEFITS.fullmatch(path):
            return KoboJSON({"Benefits": {}})
        if _TESTS.fullmatch(path):
            return KoboJSON({"Result": "Success", "TestKey": "", "Tests": {}})
    return await call.kobo.proxy.forward(call.request)
