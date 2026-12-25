"""The application: one process with the API, the Kobo routes, the job runner, and the web app.

    uvicorn app.main:app --workers 1

`app.state` holds the shared services: `settings`, `db`, `bus`, `store`, `auth` and `kobo` from
`install_core`, and `metadata_service` and `acquisition` from the lifespan.
"""

from __future__ import annotations

import asyncio
import logging
import mimetypes
import os
import sqlite3
from collections.abc import AsyncIterator, Sequence
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import Response
from starlette.exceptions import HTTPException
from starlette.routing import Match, Route, get_route_path
from starlette.staticfiles import StaticFiles
from starlette.types import Scope

from app import __version__, config
from app.acquire import AcquisitionService, DropFolder, create_service
from app.auth import ApiError, current_user
from app.config import Settings
from app.db import iso, now_ms
from app.kobo.store_proxy import CONNECT_SECONDS, TOTAL_SECONDS, StoreProxy
from app.metadata import MetadataService, discovery
from app.metadata.http_cache import USER_AGENT
from app.routes_acquire import create_acquire_router
from app.routes_core import core_lifespan, install_core, library_items_by_work
from app.routes_metadata import create_metadata_router

log = logging.getLogger(__name__)

HEALTH_CHECK_MS = 5 * 60 * 1000

# -- Services ----------------------------------------------------------------------------------


def _configure_logging() -> None:
    """Uvicorn sets up only its own loggers. Without this, the setup code reaches nobody."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


class SourceHealth:
    """The last check of every book source, so that a page view does not call them all again."""

    def __init__(self, service: AcquisitionService) -> None:
        self._service = service
        self._lock = asyncio.Lock()
        self._checked_ms = 0
        self._rows: list[dict[str, Any]] = []

    def _is_current(self) -> bool:
        enabled = {provider.name: provider.enabled for provider in self._service.providers}
        same = enabled == {row["name"]: row["enabled"] for row in self._rows}
        return same and now_ms() - self._checked_ms < HEALTH_CHECK_MS

    async def __call__(self, check_now: bool) -> list[dict[str, Any]]:
        async with self._lock:
            if check_now or not self._is_current():
                rows = await self._service.provider_health()
                self._checked_ms = now_ms()
                at = iso(self._checked_ms)
                self._rows = [{**row, "checked_at": at if row["enabled"] else None} for row in rows]
            return self._rows


@asynccontextmanager
async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Start the services in order. The stack stops them in reverse, also after an error."""
    _configure_logging()
    state = app.state
    settings: Settings = state.settings
    async with core_lifespan(app), AsyncExitStack() as stack:
        client = await stack.enter_async_context(
            httpx.AsyncClient(
                transport=state.transport,
                headers={"User-Agent": USER_AGENT},
                timeout=httpx.Timeout(30, connect=10),
            )
        )

        def overlay(
            conn: sqlite3.Connection, user_id: int, work_ids: Sequence[str]
        ) -> dict[str, dict[str, Any]]:
            """`library` and `job` on a card: the same objects as on their own pages."""
            extra: dict[str, dict[str, Any]] = {}
            for work_id, item in library_items_by_work(conn, user_id, work_ids).items():
                extra.setdefault(work_id, {})["library"] = item
            for work_id, job in acquisition.job_cards(conn, user_id, work_ids).items():
                extra.setdefault(work_id, {})["job"] = job
            return extra

        def work_card(
            conn: sqlite3.Connection, user_id: int, work_id: str
        ) -> dict[str, Any] | None:
            return discovery.cards(conn, user_id, [work_id], overlay=overlay).get(work_id)

        acquisition = create_service(
            settings, state.db, client, state.store, state.bus, work_card=work_card
        )
        metadata = MetadataService.from_settings(
            settings, state.db, client=client, overlay=overlay
        )
        state.acquisition, state.metadata_service = acquisition, metadata
        state.provider_health = SourceHealth(acquisition)

        stack.push_async_callback(metadata.aclose)
        await metadata.start()  # refreshes one shelf at a time, every 6 hours

        for provider in acquisition.providers:
            if close := getattr(provider, "close", None):
                stack.callback(close)
        stack.push_async_callback(acquisition.stop)
        await acquisition.start()  # job runner, watchdog, and Gutenberg catalog refresh

        try:
            settings.drop_dir.mkdir(parents=True, exist_ok=True)
        except OSError as error:
            log.warning("the drop folder is not available: %s", error.strerror)
        state.drop_folder = drop = DropFolder(acquisition, settings.drop_dir)
        stack.push_async_callback(drop.stop)
        drop.start()

        log.info("Nightstand %s is ready", __version__)
        yield


def _acquisition(request: Request) -> AcquisitionService:
    return request.app.state.acquisition


# -- Web app -----------------------------------------------------------------------------------

# Python 3.13 does not know this one, and the slim image has no /etc/mime.types.
mimetypes.add_type("font/woff2", ".woff2")

RESERVED = frozenset({"api", "kobo", "opds", "assets"})  # never answered with `index.html`
REVALIDATE = frozenset({"index.html", "manifest.webmanifest", "sw.js"})


class _Files(StaticFiles):
    """Static files with a cache rule. A file under `assets/` has its hash in its name."""

    def __init__(self, directory: Path, cache: str | None = None) -> None:
        super().__init__(directory=directory, check_dir=False)
        self._cache = cache

    def file_response(
        self,
        full_path: str | os.PathLike[str],
        stat_result: os.stat_result,
        scope: Scope,
        status_code: int = 200,
    ) -> Response:
        response = super().file_response(full_path, stat_result, scope, status_code)
        revalidate = Path(full_path).name in REVALIDATE
        response.headers["Cache-Control"] = self._cache or (
            "no-cache" if revalidate else "public, max-age=86400"
        )
        return response


class _PageRoute(Route):
    """Every address of the web app. A reserved address stays a real 404 or 405."""

    def matches(self, scope: Scope) -> tuple[Match, Scope]:
        if scope["type"] == "http":
            first = get_route_path(scope).lstrip("/").partition("/")[0]
            if first in RESERVED:
                return Match.NONE, {}
        return super().matches(scope)


def _install_web_app(app: FastAPI, folder: Path) -> None:
    files = _Files(folder)

    async def page(request: Request) -> Response:
        path = request.path_params["path"]
        try:
            return await files.get_response(path or "index.html", request.scope)
        except HTTPException as error:
            # A missing file, for example an old `workbox-*.js`, must not look like a page.
            if error.status_code != 404 or "." in path.rsplit("/", 1)[-1]:
                raise
        try:
            return await files.get_response("index.html", request.scope)
        except HTTPException:
            raise ApiError(503, "NO_WEB_APP", "The web app is not built on this server.") from None

    immutable = _Files(folder / "assets", "public, max-age=31536000, immutable")
    app.mount("/assets", immutable, name="assets")
    app.router.routes.append(_PageRoute("/{path:path}", page, methods=["GET", "HEAD"]))


# -- Application -------------------------------------------------------------------------------


def create_app(
    settings: Settings | None = None, *, transport: httpx.AsyncBaseTransport | None = None
) -> FastAPI:
    """`transport` replaces the network for every call that the server makes. Tests use it."""
    settings = settings or config.get_settings()
    # No public API pages: this server is open to the internet.
    app = FastAPI(
        title="Nightstand",
        version=__version__,
        lifespan=_lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.transport = transport
    # First, because this router has the full version of `POST /api/library/{id}/replace`.
    app.include_router(create_acquire_router(_acquisition, current_user))
    app.include_router(create_metadata_router(get_current_user=current_user))
    store_client = transport and httpx.AsyncClient(
        transport=transport,
        timeout=httpx.Timeout(TOTAL_SECONDS, connect=CONNECT_SECONDS),
        follow_redirects=False,
    )
    # Shared state, error shape, origin check, and the core, Kobo, and OPDS routes.
    install_core(app, settings, proxy=StoreProxy(settings, store_client))
    _install_web_app(app, settings.static_dir)
    return app


def __getattr__(name: str) -> Any:
    """`app` is made on first use (uvicorn asks for it), so an import opens no database."""
    if name == "app":
        globals()["app"] = app = create_app()
        return app
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
