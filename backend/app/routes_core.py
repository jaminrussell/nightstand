"""Health, sign-in, library, collections, Kobo, system, and events, plus the app wiring.

`main.py` needs only this:

    @asynccontextmanager
    async def lifespan(app):
        async with core_lifespan(app):        # migrations, setup code, nightly task
            ...                               # start the metadata and acquisition services
            yield

    app = FastAPI(lifespan=lifespan)
    install_core(app, get_settings())         # state, error shape, CSRF check, routers

`app.state` then holds `settings`, `db`, `bus`, `store`, `auth` and `kobo`. Optional hooks that
the acquisition module sets on `app.state`:

- `replace_book`: `async (request, user, item_id) -> dict` starts the job for
  `POST /api/library/{id}/replace` and returns the `Job`. `main.py` does not need it, because it
  adds the acquisition router first, and that router has the full version of this route.
- `provider_health`: `async (check_now: bool) -> list[dict]` for `/api/system`.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import re
import shutil
import sqlite3
import uuid
from collections import deque
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import Annotated, Any, Literal

import anyio.to_thread
from fastapi import APIRouter, Depends, FastAPI, File, Query, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field, ValidationError
from starlette.exceptions import HTTPException

from app import __version__, opds
from app.artifacts.convert import kepubify_version
from app.artifacts.store import DAMAGED_WARNING, ArtifactStore, get_store, next_stamp
from app.artifacts.validate import sanitize_html
from app.auth import (
    COOKIE,
    AdminUser,
    ApiError,
    Auth,
    CurrentUser,
    OriginCheckMiddleware,
    User,
    client_ip,
    error_handler,
    error_response,
    get_auth,
    get_settings,
    install_log_redaction,
    optional_user,
)
from app.config import Settings
from app.db import Database, get_db, get_setting, iso, list_backups, now_ms, set_setting
from app.events import EventBus, get_bus
from app.kobo import covers
from app.kobo import state as reading
from app.kobo.routes import KoboService, delete_collection
from app.kobo.routes import router as kobo_router
from app.kobo.store_proxy import StoreProxy
from app.kobo.sync import ITEM_SQL, format_position, newest_contents

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api")

PAGE = 60
MAX_COVER_BYTES = 20 * 1024 * 1024
STALLED_MS = 60_000
NIGHTLY_HOUR = 3

Db = Annotated[Database, Depends(get_db)]
Store = Annotated[ArtifactStore, Depends(get_store)]
Bus = Annotated[EventBus, Depends(get_bus)]
Config = Annotated[Settings, Depends(get_settings)]
AuthService = Annotated[Auth, Depends(get_auth)]


def not_found(what: str = "This book") -> ApiError:
    return ApiError(404, "NOT_FOUND", f"{what} is not here any more.")


# -- Views -------------------------------------------------------------------------------------


class LibraryView:
    """Builds `LibraryItem` objects for one user inside one read transaction."""

    def __init__(self, conn: sqlite3.Connection, user_id: int) -> None:
        self.conn, self.user_id = conn, user_id
        self._on_device = newest_contents(conn, user_id)
        self._deliveries = {
            (row["kobo_uuid"], row["sha256"]): row
            for row in conn.execute(
                "SELECT v.kobo_uuid, v.sha256, MAX(v.completed_at) AS completed_at,"
                " MAX(v.confirmed_at) AS confirmed_at FROM deliveries v"
                " JOIN devices d ON d.id = v.device_id WHERE d.user_id = ?"
                " GROUP BY v.kobo_uuid, v.sha256",
                (user_id,),
            )
        }

    def rows(self, where: str = "", args: Iterable[Any] = ()) -> list[sqlite3.Row]:
        return self.conn.execute(
            f"{ITEM_SQL} WHERE i.user_id = ? AND i.deleted_at IS NULL {where}"
            " ORDER BY i.created_at DESC, i.id DESC",
            (self.user_id, *args),
        ).fetchall()

    def _delivery(self, item: sqlite3.Row) -> tuple[int | None, int | None]:
        row = self._deliveries.get((item["kobo_uuid"], item["kobo_sha"]))
        return (row["completed_at"], row["confirmed_at"]) if row else (None, None)

    def status(self, item: sqlite3.Row) -> str:
        completed, confirmed = self._delivery(item)
        if not item["on_kobo"]:
            return "removing" if item["kobo_uuid"] in self._on_device else "off"
        return "confirmed" if confirmed else "sent" if completed else "waiting"

    def _reading(self, item: sqlite3.Row) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM reading_states WHERE user_id = ? AND kobo_uuid = ?",
            (self.user_id, item["kobo_uuid"]),
        ).fetchone()
        if row is None:
            return None
        target = reading.restore_target(self.conn, self.user_id, item["kobo_uuid"])
        return {
            "status": row["status"],
            "progress": row["progress"],  # percent, 0 to 100
            "minutes_left": row["minutes_left"],
            "updated_at": iso(min(row["device_modified_ms"], row["updated_at"])),
            "restore_to": target["progress"] if target else None,
        }

    def item(self, item: sqlite3.Row) -> dict[str, Any]:
        completed, confirmed = self._delivery(item)
        return {
            "id": item["id"],
            "work_id": item["work_id"],
            "title": item["title"],
            "author": item["author"],
            "cover_url": f"/api/library/{item['id']}/cover?v={item['cover_rev']}",
            "series_name": item["series_name"],
            "series_position": format_position(item["series_position"]),
            "format": item["format"],
            "size_bytes": item["size_bytes"],
            "on_kobo": bool(item["on_kobo"]),
            "kobo_status": self.status(item),
            "warning": DAMAGED_WARNING if item["damaged_at"] else item["warning"],
            "ready_at": iso(item["kobo_changed_at"]),
            "downloaded_by_kobo_at": iso(completed),
            "confirmed_at": iso(confirmed),
            "reading": self._reading(item),
            "collections": [
                row["collection_id"]
                for row in self.conn.execute(
                    "SELECT collection_id FROM collection_items WHERE item_id = ?"
                    " ORDER BY added_at, collection_id",
                    (item["id"],),
                )
            ],
            "added_at": iso(item["created_at"]),
        }


def library_item_json(
    conn: sqlite3.Connection, user_id: int, item_id: int
) -> dict[str, Any] | None:
    view = LibraryView(conn, user_id)
    rows = view.rows("AND i.id = ?", (item_id,))
    return view.item(rows[0]) if rows else None


def library_items_by_work(
    conn: sqlite3.Connection, user_id: int, work_ids: Iterable[str]
) -> dict[str, dict[str, Any]]:
    """`WorkCard.library` for many works at once."""
    wanted = set(work_ids)
    if not wanted:
        return {}
    view = LibraryView(conn, user_id)
    rows = view.rows("AND i.work_id IS NOT NULL")
    return {row["work_id"]: view.item(row) for row in rows if row["work_id"] in wanted}


def kobo_status_json(
    conn: sqlite3.Connection, settings: Settings, user_id: int
) -> dict[str, Any]:
    view = LibraryView(conn, user_id)
    token = conn.execute("SELECT kobo_token FROM users WHERE id = ?", (user_id,)).fetchone()[0]
    endpoint = f"{settings.public_base_url}/kobo/{token}"
    devices = conn.execute(
        "SELECT * FROM devices WHERE user_id = ? ORDER BY last_seen DESC, id", (user_id,)
    )
    return {
        "now": iso(now_ms()),
        "api_endpoint": endpoint,
        "conf_line": f"api_endpoint={endpoint}",
        "store_proxy": settings.kobo_store_proxy,
        "waiting_count": sum(view.status(row) == "waiting" for row in view.rows()),
        "devices": [
            {
                "id": row["id"],
                "model": row["model"],
                "firmware": row["firmware"],
                "last_contact_at": iso(row["last_contact_at"]),
                "last_sync_at": iso(row["last_sync_at"]),
                "last_sync_ok": None if row["last_sync_ok"] is None else bool(row["last_sync_ok"]),
            }
            for row in devices
        ],
    }


# -- Health and sign-in ------------------------------------------------------------------------


@router.get("/health")
def health(db: Db) -> Response:
    try:
        with db.read() as conn:
            stalled = conn.execute(
                "SELECT 1 FROM jobs WHERE state IN"
                " ('QUEUED','SEARCHING','DOWNLOADING','CONVERTING') AND deadline_at < ? LIMIT 1",
                (now_ms() - STALLED_MS,),
            ).fetchone()
    except sqlite3.Error:
        log.exception("the database does not answer")
        return JSONResponse({"status": "degraded"}, 503)
    return JSONResponse({"status": "degraded" if stalled else "ok"})


class SetupBody(BaseModel):
    setup_code: str = Field(max_length=100)
    name: str = Field(min_length=1, max_length=60)
    pin: str = Field(max_length=64)


class SignInBody(BaseModel):
    user_id: int
    pin: str = Field(max_length=64)


def _session(db: Database, settings: Settings, user: User | None) -> dict[str, Any]:
    with db.read() as conn:
        people = conn.execute("SELECT id, name FROM users ORDER BY id").fetchall()
    data: dict[str, Any] = {
        "user": {"id": user.id, "name": user.name, "is_admin": user.is_admin} if user else None,
        "auth_mode": settings.auth_mode,
        "needs_setup": not people,
    }
    if settings.auth_mode == "pin":
        data["people"] = [{"id": str(row["id"]), "name": row["name"]} for row in people]
    return data


@router.post("/setup")
def setup(
    body: SetupBody, request: Request, db: Db, settings: Config, auth: AuthService
) -> Response:
    user = auth.setup(
        body.setup_code,
        body.name.strip() or "Reader",
        body.pin,
        client_ip(request, settings),
        auth.proxy_identity(request),
    )
    response = JSONResponse(_session(db, settings, user), 201)
    auth.set_cookie(response, auth.create_session(user))
    return response


@router.get("/session")
def get_session(
    db: Db, settings: Config, user: Annotated[User | None, Depends(optional_user)]
) -> dict[str, Any]:
    return _session(db, settings, user)


@router.post("/session")
def sign_in(
    body: SignInBody, request: Request, db: Db, settings: Config, auth: AuthService
) -> Response:
    if settings.auth_mode != "pin":
        raise ApiError(409, "NO_PIN", "This server does not use PINs.")
    user = auth.verify_pin(body.user_id, body.pin, client_ip(request, settings))
    response = JSONResponse(_session(db, settings, user))
    auth.set_cookie(response, auth.create_session(user))
    return response


@router.delete("/session")
def sign_out(request: Request, auth: AuthService) -> Response:
    if token := request.cookies.get(COOKIE):
        auth.end_session(token)
    response = Response(status_code=204)
    auth.clear_cookie(response)
    return response


# -- Library -----------------------------------------------------------------------------------


def encode_cursor(offset: int, last_id: Any) -> str:
    return base64.urlsafe_b64encode(f"{offset}:{last_id}".encode()).decode().rstrip("=")


def page_of[T](
    items: list[T], cursor: str | None, ids: list[Any], size: int = PAGE
) -> tuple[list[T], str | None]:
    """A page that continues after the last item seen, also when books were added above it."""
    start = 0
    if cursor:
        try:
            text = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode()
            offset, _, last_id = text.partition(":")
            start = max(0, int(offset))
        except ValueError:
            raise ApiError(400, "BAD_CURSOR", "Load the list again.") from None
        names = [str(value) for value in ids]
        if last_id in names:
            start = names.index(last_id) + 1
    page = items[start : start + size]
    end = start + len(page)
    return page, encode_cursor(end, ids[end - 1]) if page and end < len(items) else None


def _sort_text(text: str | None) -> str:
    return re.sub(r"^(the|a|an) ", "", (text or "").casefold())


@router.get("/library")
def list_library(
    user: CurrentUser,
    db: Db,
    filter: Literal["all", "on_kobo", "reading", "finished"] = "all",
    q: Annotated[str, Query(max_length=200)] = "",
    sort: Literal["added", "title", "author", "series", "read"] = "added",
    cursor: Annotated[str | None, Query(max_length=200)] = None,
) -> dict[str, Any]:
    with db.read() as conn:
        view = LibraryView(conn, user.id)
        rows = view.rows()
        states = {
            row["kobo_uuid"]: row
            for row in conn.execute("SELECT * FROM reading_states WHERE user_id = ?", (user.id,))
        }
        words = q.casefold().split()

        def shown(row: sqlite3.Row) -> bool:
            status = states[row["kobo_uuid"]]["status"] if row["kobo_uuid"] in states else None
            text = f"{row['title']} {row['author']} {row['series_name'] or ''}".casefold()
            return all(word in text for word in words) and (
                filter == "all"
                or (filter == "on_kobo" and bool(row["on_kobo"]))
                or (filter == "reading" and status == "Reading")
                or (filter == "finished" and status == "Finished")
            )

        rows = [row for row in rows if shown(row)]
        if sort == "title":
            rows.sort(key=lambda r: (_sort_text(r["title"]), r["id"]))
        elif sort == "author":
            rows.sort(key=lambda r: (r["author"].casefold().split()[-1:], _sort_text(r["title"])))
        elif sort == "series":
            rows.sort(
                key=lambda r: (
                    r["series_name"] is None,
                    _sort_text(r["series_name"]),
                    r["series_position"] is None,
                    r["series_position"] or 0,
                    _sort_text(r["title"]),
                )
            )
        elif sort == "read":
            rows.sort(
                key=lambda r: (
                    states[r["kobo_uuid"]]["device_modified_ms"] if r["kobo_uuid"] in states else 0
                ),
                reverse=True,
            )
        page, following = page_of(rows, cursor, [row["id"] for row in rows])
        return {"items": [view.item(row) for row in page], "next_cursor": following}


def _own_item(conn: sqlite3.Connection, user_id: int, item_id: int) -> sqlite3.Row:
    row = conn.execute(
        f"{ITEM_SQL} WHERE i.user_id = ? AND i.id = ? AND i.deleted_at IS NULL", (user_id, item_id)
    ).fetchone()
    if row is None:
        raise not_found()
    return row


def _answer_item(db: Database, bus: EventBus, user: User, item_id: int) -> dict[str, Any]:
    """The item after a change. Other open pages get the same object."""
    with db.read() as conn:
        data = library_item_json(conn, user.id, item_id)
    if data is None:
        raise not_found()
    bus.publish("library", data, user.id)
    bus.publish_kobo(user.id)
    return data


@router.get("/library/{item_id}")
def get_item(item_id: int, user: CurrentUser, db: Db) -> dict[str, Any]:
    with db.read() as conn:
        data = library_item_json(conn, user.id, item_id)
    if data is None:
        raise not_found()
    return data


class ItemPatch(BaseModel):
    title: str | None = Field(None, min_length=1, max_length=500)
    author: str | None = Field(None, min_length=1, max_length=500)
    series_name: str | None = Field(None, max_length=300)
    series_position: str | None = Field(None, pattern=r"^\d{1,5}(\.\d{1,4})?$")
    description: str | None = Field(None, max_length=50_000)


@router.patch("/library/{item_id}")
def patch_item(
    item_id: int, body: ItemPatch, user: CurrentUser, db: Db, bus: Bus
) -> dict[str, Any]:
    changes: dict[str, Any] = body.model_dump(exclude_unset=True)
    for name in ("title", "author"):
        if name in changes:
            changes[name] = (changes[name] or "").strip()
            if not changes[name]:
                raise ApiError(422, "EMPTY_FIELD", f"The {name} cannot be empty.")
    if "series_name" in changes:
        changes["series_name"] = (changes["series_name"] or "").strip() or None
    if changes.get("series_position") is not None:
        changes["series_position"] = float(changes["series_position"])
    if "description" in changes:
        changes["description"] = sanitize_html(changes["description"])
    with db.write() as conn:
        item = _own_item(conn, user.id, item_id)
        changes = {name: value for name, value in changes.items() if item[name] != value}
        if changes:
            changes["metadata_updated_at"] = next_stamp(item["metadata_updated_at"])
            conn.execute(
                f"UPDATE library_items SET {', '.join(f'{name} = ?' for name in changes)}"
                " WHERE id = ?",
                (*changes.values(), item_id),
            )
    return _answer_item(db, bus, user, item_id)


class OnKoboBody(BaseModel):
    on_kobo: bool


@router.put("/library/{item_id}/kobo")
def set_on_kobo(
    item_id: int, body: OnKoboBody, user: CurrentUser, db: Db, bus: Bus
) -> dict[str, Any]:
    with db.write() as conn:
        item = _own_item(conn, user.id, item_id)
        if bool(item["on_kobo"]) != body.on_kobo:
            conn.execute(
                "UPDATE library_items SET on_kobo = ?, kobo_changed_at = ? WHERE id = ?",
                (int(body.on_kobo), next_stamp(item["kobo_changed_at"]), item_id),
            )
    return _answer_item(db, bus, user, item_id)


@router.post("/library/{item_id}/resend")
def resend(item_id: int, user: CurrentUser, db: Db, bus: Bus) -> dict[str, Any]:
    with db.write() as conn:
        item = _own_item(conn, user.id, item_id)
        if not item["on_kobo"]:
            raise ApiError(409, "NOT_ON_KOBO", "Send this book to the Kobo first.")
        conn.execute(
            "UPDATE library_items SET resend_seq = resend_seq + 1, kobo_changed_at = ?"
            " WHERE id = ?",
            (next_stamp(item["kobo_changed_at"]), item_id),
        )
        conn.execute(
            "UPDATE deliveries SET proven = NULL, ranges = '[]', partial = '[]',"
            " completed_at = NULL, confirmed_at = NULL WHERE kobo_uuid = ?",
            (item["kobo_uuid"],),
        )
    return _answer_item(db, bus, user, item_id)


@router.post("/library/{item_id}/restore-progress")
def restore_progress(item_id: int, user: CurrentUser, db: Db, bus: Bus) -> dict[str, Any]:
    with db.write() as conn:
        item = _own_item(conn, user.id, item_id)
        if not reading.restore(conn, user.id, item["kobo_uuid"]):
            raise ApiError(409, "NOTHING_TO_RESTORE", "There is no earlier place to go back to.")
    return _answer_item(db, bus, user, item_id)


@router.get("/library/{item_id}/cover")
def get_cover(
    item_id: int,
    user: CurrentUser,
    db: Db,
    store: Store,
    w: Literal["160", "320", "640", "1200"] = "640",
    v: str | None = None,
) -> Response:
    with db.read() as conn:
        item = _own_item(conn, user.id, item_id)
    data = covers.render(store, item, int(w), int(w) * 2, grey=False)
    current = v == str(item["cover_rev"])
    cache = "private, max-age=31536000, immutable" if current else "private, no-cache"
    return Response(data, media_type="image/jpeg", headers={"Cache-Control": cache})


@router.post("/library/{item_id}/cover")
def upload_cover(
    item_id: int,
    file: Annotated[UploadFile, File()],
    user: CurrentUser,
    db: Db,
    store: Store,
    bus: Bus,
) -> dict[str, Any]:
    with db.read() as conn:
        _own_item(conn, user.id, item_id)
    data = file.file.read(MAX_COVER_BYTES + 1)
    if len(data) > MAX_COVER_BYTES:
        raise ApiError(413, "TOO_LARGE", "That image is over 20 MB.")
    path = store.save_cover(data)
    if path is None:
        raise ApiError(422, "BAD_IMAGE", "That file is not an image that we can read.")
    with db.write() as conn:
        _own_item(conn, user.id, item_id)
        store.set_cover(conn, item_id, path)
    return _answer_item(db, bus, user, item_id)


@router.post("/library/{item_id}/replace", status_code=202)
async def replace_file(item_id: int, request: Request, user: CurrentUser, db: Db) -> Any:
    await db.run_read(_own_item, user.id, item_id)
    start = getattr(request.app.state, "replace_book", None)
    if start is None:
        raise ApiError(503, "UNAVAILABLE", "Book search is not running.", retryable=True)
    return await start(request, user, item_id)


@router.delete("/library/{item_id}", status_code=204)
def delete_item(item_id: int, user: CurrentUser, db: Db, store: Store, bus: Bus) -> None:
    with db.write() as conn:
        store.delete_item(conn, _own_item(conn, user.id, item_id))
    bus.publish_kobo(user.id)


@router.post("/library/{item_id}/undelete")
def undelete_item(
    item_id: int, user: CurrentUser, db: Db, store: Store, bus: Bus
) -> dict[str, Any]:
    try:
        with db.write() as conn:
            item = conn.execute(
                "SELECT * FROM library_items WHERE user_id = ? AND id = ?", (user.id, item_id)
            ).fetchone()
            if item is None:
                raise not_found()
            if item["deleted_at"] is not None:
                store.undelete_item(conn, item)
    except sqlite3.IntegrityError:
        raise ApiError(409, "ALREADY_ADDED", "This book is in your library again.") from None
    return _answer_item(db, bus, user, item_id)


@router.api_route("/library/{item_id}/download", methods=["GET", "HEAD"])
def download_item(
    item_id: int,
    request: Request,
    user: CurrentUser,
    db: Db,
    store: Store,
    format: Literal["kepub", "epub"] = "epub",
) -> Response:
    with db.read() as conn:
        item = _own_item(conn, user.id, item_id)
    return opds.stored_file(db, store, item, format, request)


# -- Collections -------------------------------------------------------------------------------


class CollectionBody(BaseModel):
    name: str = Field(min_length=1, max_length=200)


def _collection(conn: sqlite3.Connection, user_id: int, collection_id: str) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM collections WHERE id = ? AND user_id = ?", (collection_id, user_id)
    ).fetchone()
    if row is None:
        raise not_found("This collection")
    items = conn.execute(
        "SELECT c.item_id FROM collection_items c JOIN library_items i ON i.id = c.item_id"
        " WHERE c.collection_id = ? AND i.deleted_at IS NULL ORDER BY c.added_at, c.item_id",
        (collection_id,),
    )
    return {"id": row["id"], "name": row["name"], "item_ids": [item["item_id"] for item in items]}


def _clean_name(body: CollectionBody) -> str:
    if not (name := body.name.strip()):
        raise ApiError(422, "EMPTY_FIELD", "The name cannot be empty.")
    return name


NAME_TAKEN = ApiError(409, "NAME_TAKEN", "You already have a collection with that name.")


@router.get("/collections")
def list_collections(user: CurrentUser, db: Db) -> dict[str, Any]:
    with db.read() as conn:
        ids = conn.execute(
            "SELECT id FROM collections WHERE user_id = ? ORDER BY name COLLATE NOCASE", (user.id,)
        ).fetchall()
        items = [_collection(conn, user.id, row["id"]) for row in ids]
    return {"items": items, "next_cursor": None}


@router.post("/collections", status_code=201)
def create_collection(body: CollectionBody, user: CurrentUser, db: Db) -> dict[str, Any]:
    name, collection_id, now = _clean_name(body), str(uuid.uuid4()), now_ms()
    try:
        with db.write() as conn:
            conn.execute(
                "INSERT INTO collections VALUES (?, ?, ?, ?, ?)",
                (collection_id, user.id, name, now, now),
            )
            return _collection(conn, user.id, collection_id)
    except sqlite3.IntegrityError:
        raise NAME_TAKEN from None


def _touch_collection(conn: sqlite3.Connection, collection_id: str) -> None:
    conn.execute(
        "UPDATE collections SET updated_at = MAX(?, updated_at + 1000) WHERE id = ?",
        (now_ms(), collection_id),
    )


@router.patch("/collections/{collection_id}")
def rename_collection(
    collection_id: str, body: CollectionBody, user: CurrentUser, db: Db
) -> dict[str, Any]:
    name = _clean_name(body)
    try:
        with db.write() as conn:
            if _collection(conn, user.id, collection_id)["name"] != name:
                conn.execute(
                    "UPDATE collections SET name = ? WHERE id = ?", (name, collection_id)
                )
                _touch_collection(conn, collection_id)
            return _collection(conn, user.id, collection_id)
    except sqlite3.IntegrityError:
        raise NAME_TAKEN from None


@router.delete("/collections/{collection_id}", status_code=204)
def remove_collection(collection_id: str, user: CurrentUser, db: Db) -> None:
    with db.write() as conn:
        if not delete_collection(conn, user.id, collection_id):
            raise not_found("This collection")


@router.put("/collections/{collection_id}/items/{item_id}", status_code=204)
def add_to_collection(
    collection_id: str, item_id: int, user: CurrentUser, db: Db, bus: Bus
) -> None:
    with db.write() as conn:
        _collection(conn, user.id, collection_id)
        _own_item(conn, user.id, item_id)
        added = conn.execute(
            "INSERT INTO collection_items VALUES (?, ?, ?) ON CONFLICT DO NOTHING",
            (collection_id, item_id, now_ms()),
        ).rowcount
        if added:
            _touch_collection(conn, collection_id)
    bus.publish_library(user.id, item_id)


@router.delete("/collections/{collection_id}/items/{item_id}", status_code=204)
def remove_from_collection(
    collection_id: str, item_id: int, user: CurrentUser, db: Db, bus: Bus
) -> None:
    with db.write() as conn:
        _collection(conn, user.id, collection_id)
        removed = conn.execute(
            "DELETE FROM collection_items WHERE collection_id = ? AND item_id = ?",
            (collection_id, item_id),
        ).rowcount
        if removed:
            _touch_collection(conn, collection_id)
    bus.publish_library(user.id, item_id)


# -- Kobo --------------------------------------------------------------------------------------


@router.get("/kobo")
def kobo_status(user: CurrentUser, db: Db, settings: Config) -> dict[str, Any]:
    with db.read() as conn:
        return kobo_status_json(conn, settings, user.id)


@router.post("/kobo/rotate-token")
def rotate_kobo_token(
    user: CurrentUser, db: Db, settings: Config, auth: AuthService, bus: Bus
) -> dict[str, Any]:
    with db.write() as conn:
        auth.rotate_token(conn, user.id, "kobo")
        # The download address of each book that did not arrive yet has changed.
        conn.execute(
            "UPDATE library_items SET resend_seq = resend_seq + 1 WHERE user_id = ?1"
            " AND deleted_at IS NULL AND (NOT EXISTS (SELECT 1 FROM deliveries v"
            "   WHERE v.kobo_uuid = library_items.kobo_uuid AND v.completed_at IS NOT NULL)"
            " OR EXISTS (SELECT 1 FROM deliveries v"
            "   WHERE v.kobo_uuid = library_items.kobo_uuid AND v.completed_at IS NULL))",
            (user.id,),
        )
        data = kobo_status_json(conn, settings, user.id)
    bus.publish("kobo", data, user.id)
    return data


# -- System ------------------------------------------------------------------------------------


class RecentErrors(logging.Handler):
    """The last warnings and errors, for the admin page. Tokens are already redacted."""

    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.items: deque[dict[str, Any]] = deque(maxlen=50)

    def emit(self, record: logging.LogRecord) -> None:
        if "Setup code" in str(record.msg):
            return
        self.items.appendleft(
            {
                "at": iso(int(record.created * 1000)),
                "level": record.levelname.lower(),
                "source": record.name,
                "message": record.getMessage()[:500],
            }
        )


async def _system(request: Request, check_now: bool) -> dict[str, Any]:
    state = request.app.state
    settings: Settings = state.settings
    hook = getattr(state, "provider_health", None)
    providers = await hook(check_now) if hook else []

    def collect() -> dict[str, Any]:
        disk = shutil.disk_usage(settings.data_dir)
        backups = list_backups(settings.data_dir / "backups")
        last = backups[-1] if backups else None
        return {
            "now": iso(now_ms()),
            "version": __version__,
            "providers": providers,
            "kepubify": kepubify_version(settings.kepubify_path),
            "disk": {"total_bytes": disk.total, "free_bytes": disk.free},
            "last_backup": {
                "at": iso(int(last.stat().st_mtime * 1000)),
                "size_bytes": last.stat().st_size,
            }
            if last
            else None,
            "recent_errors": list(state.recent_errors.items),
            "settings": settings.public_view(),
        }

    return await anyio.to_thread.run_sync(collect)


@router.get("/system")
async def get_system(request: Request, _: AdminUser) -> dict[str, Any]:
    return await _system(request, check_now=False)


@router.post("/system/check")
async def check_system(request: Request, _: AdminUser) -> dict[str, Any]:
    return await _system(request, check_now=True)


@router.patch("/system/settings")
def patch_settings(
    changes: dict[str, Any], _: AdminUser, db: Db, settings: Config
) -> dict[str, Any]:
    try:
        settings.apply_overrides(db, changes)
    except ValidationError as error:
        # The message of pydantic can repeat the value, and the value can be a secret.
        names = sorted({str(part) for issue in error.errors() for part in issue["loc"][:1]})
        raise ApiError(
            422, "BAD_SETTING", f"Not valid: {', '.join(names)}.", details={"fields": names}
        ) from None
    except ValueError as error:
        raise ApiError(422, "BAD_SETTING", str(error)) from None
    return settings.public_view()


# -- Events ------------------------------------------------------------------------------------


@router.get("/events")
async def events(user: CurrentUser, bus: Bus) -> Response:
    return StreamingResponse(
        bus.stream(user.id),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"},
    )


# -- Nightly work ------------------------------------------------------------------------------


def run_nightly(settings: Settings, db: Database, store: ArtifactStore) -> dict[str, Any]:
    """Check every stored file, empty the old trash, and back up the database."""
    with db.read() as conn:
        artifacts = store.live_artifacts(conn)
    damaged = 0
    for row in artifacts:
        good = store.is_exact(row["path"], row["size_bytes"], row["sha256"])
        damaged += not good
        with db.write() as conn:
            store.record_check(conn, row["sha256"], good)
    with db.write() as conn:
        purged = store.purge(conn)
        conn.execute("DELETE FROM sessions WHERE expires_at < ?", (now_ms(),))
        set_setting(conn, "nightly.last_run", str(now_ms()))
    backup = db.backup(settings.data_dir / "backups")
    log.info("nightly: %s files, %s damaged, %s purged", len(artifacts), damaged, purged)
    return {"checked": len(artifacts), "damaged": damaged, "purged": purged, "backup": backup.name}


def nightly_is_due(last_run_ms: int, now: datetime) -> bool:
    slot = now.replace(hour=NIGHTLY_HOUR, minute=0, second=0, microsecond=0)
    if slot > now:
        slot -= timedelta(days=1)
    return last_run_ms < slot.timestamp() * 1000


async def _nightly_loop(settings: Settings, db: Database, store: ArtifactStore) -> None:
    while True:
        await asyncio.sleep(300)
        try:
            last = int(await db.run_read(get_setting, "nightly.last_run") or 0)
            if nightly_is_due(last, datetime.now().astimezone()):
                await anyio.to_thread.run_sync(run_nightly, settings, db, store)
        except Exception:
            log.exception("the nightly task failed")


# -- Wiring ------------------------------------------------------------------------------------


async def _http_error(_: Request, error: Exception) -> Response:
    assert isinstance(error, HTTPException)
    codes = {404: "NOT_FOUND", 405: "METHOD_NOT_ALLOWED"}
    code = codes.get(error.status_code, "HTTP_ERROR")
    return error_response(
        ApiError(error.status_code, code, str(error.detail), headers=dict(error.headers or {}))
    )


async def _invalid_request(_: Request, error: Exception) -> Response:
    assert isinstance(error, RequestValidationError)
    # Leave out `input`: it can hold a PIN.
    issues = [{"field": ".".join(map(str, e["loc"])), "problem": e["msg"]} for e in error.errors()]
    return error_response(
        ApiError(422, "BAD_REQUEST", "Some values are not valid.", details={"issues": issues})
    )


async def _server_error(_: Request, error: Exception) -> Response:
    return error_response(
        ApiError(500, "SERVER_ERROR", "Something went wrong on the server.", retryable=True)
    )


def install_core(app: FastAPI, settings: Settings, *, proxy: StoreProxy | None = None) -> None:
    """Make the shared services, and add the core, Kobo and OPDS routes."""
    settings.check_startup()
    install_log_redaction()
    state = app.state
    state.settings = settings
    state.db = db = Database(settings.db_path)
    state.bus = bus = EventBus()
    state.store = store = ArtifactStore(settings)
    state.auth = Auth(settings, db)
    state.kobo = KoboService(settings, db, store, bus, proxy)
    state.recent_errors = RecentErrors()

    def library_event(user_id: int, item_id: int) -> dict[str, Any] | None:
        with db.read() as conn:
            return library_item_json(conn, user_id, item_id)

    def kobo_event(user_id: int) -> dict[str, Any]:
        with db.read() as conn:
            return kobo_status_json(conn, settings, user_id)

    bus.register("library", library_event)
    bus.register("kobo", kobo_event)

    app.add_middleware(OriginCheckMiddleware, allowed=settings.allowed_origins)
    app.add_exception_handler(ApiError, error_handler)
    app.add_exception_handler(HTTPException, _http_error)
    app.add_exception_handler(RequestValidationError, _invalid_request)
    app.add_exception_handler(Exception, _server_error)
    app.include_router(router)
    app.include_router(kobo_router)
    app.include_router(opds.router)


@asynccontextmanager
async def core_lifespan(app: FastAPI) -> AsyncIterator[None]:
    state = app.state
    db: Database = state.db
    logging.getLogger().addHandler(state.recent_errors)
    db.migrate()
    state.settings.load_overrides(db)
    state.auth.startup()
    if kepubify_version(state.settings.kepubify_path) is None:
        log.warning("kepubify is missing: books go to the Kobo as standard EPUB files")
    nightly = asyncio.create_task(_nightly_loop(state.settings, db, state.store))
    try:
        yield
    finally:
        state.bus.close()
        nightly.cancel()
        await asyncio.wait({nightly}, timeout=5)
        await state.kobo.proxy.aclose()
        logging.getLogger().removeHandler(state.recent_errors)
        db.close()
