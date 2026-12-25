"""Acquisition: find, download, check, and convert one book at a time.

Wiring, in the lifespan of the app:

    acquire = create_service(settings, db, http_client, artifact_store, bus)
    drop = DropFolder(acquire, settings.drop_dir)
    await acquire.start()
    drop.start()
    ...
    await drop.stop()
    await acquire.stop()
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import httpx

from .base import (
    AcquireError,
    AcquisitionProvider,
    ArtifactError,
    ArtifactPipeline,
    BookInfo,
    Candidate,
    Database,
    EventPublisher,
    FetchFailed,
    Health,
    Imported,
    ProviderResult,
    ProviderUnavailable,
    StoredArtifact,
    Wanted,
)
from .dropfolder import DropFolder
from .gutenberg import GutenbergProvider
from .jobs import AcquisitionService, Limits
from .prowlarr import ProwlarrProvider
from .shelfmark import ShelfmarkProvider
from .standardebooks import StandardEbooksProvider

if TYPE_CHECKING:
    import sqlite3

    from app.artifacts.store import ArtifactStore
    from app.config import Settings
    from app.events import EventBus

__all__ = [
    "AcquireError",
    "AcquisitionProvider",
    "AcquisitionService",
    "ArtifactError",
    "ArtifactPipeline",
    "BookInfo",
    "Candidate",
    "Database",
    "DropFolder",
    "EventPublisher",
    "FetchFailed",
    "GutenbergProvider",
    "Health",
    "Imported",
    "Limits",
    "ProviderResult",
    "ProviderUnavailable",
    "ProwlarrProvider",
    "ShelfmarkProvider",
    "StandardEbooksProvider",
    "StoreArtifacts",
    "StoredArtifact",
    "Wanted",
    "build_providers",
    "create_service",
]


def build_providers(
    settings: Settings, db: Database, client: httpx.AsyncClient
) -> list[AcquisitionProvider]:
    """All providers. Each one reads its settings on every call, so an admin change works at once."""

    def secret(name: str):
        return lambda: settings.secret(name)

    def languages() -> list[str]:
        return settings.languages

    return [
        GutenbergProvider(client, db, languages=languages),
        StandardEbooksProvider(client, secret("standard_ebooks_email")),
        ShelfmarkProvider(
            client,
            lambda: settings.shelfmark_url,
            secret("shelfmark_api_key"),
            languages=languages,
            sources=lambda: settings.shelfmark_sources,
        ),
        ProwlarrProvider(
            client,
            lambda: settings.prowlarr_url,
            secret("prowlarr_api_key"),
            secret("torbox_api_key"),
        ),
    ]


class StoreArtifacts:
    """The `ArtifactPipeline` that uses `app.artifacts`. Its blocking work runs in threads.

    `asyncio.to_thread` can be abandoned by the job runner. The `anyio` version waits for the
    thread, so a stuck conversion would hold the job.
    """

    def __init__(self, store: ArtifactStore) -> None:
        self._store = store

    async def validate(self, path: Path) -> BookInfo:
        from app.artifacts.validate import validate_epub

        return await asyncio.to_thread(validate_epub, path)

    async def put(
        self,
        path: Path,
        format: Literal["epub", "kepub"],
        *,
        fixed_layout: bool = False,
        converter: str | None = None,
    ) -> StoredArtifact:
        return await asyncio.to_thread(
            self._store.put, path, format, fixed_layout=fixed_layout, converter=converter
        )

    async def convert(self, source: Path, dest: Path) -> str:
        from app.artifacts.convert import convert_to_kepub

        return await asyncio.to_thread(
            convert_to_kepub, source, dest, self._store.settings.kepubify_path
        )

    async def save_cover(self, info: Any) -> str | None:
        return await asyncio.to_thread(self._store.save_cover, info.cover) if info.cover else None

    def commit(
        self, conn: sqlite3.Connection, user_id: int, imported: Imported, **details: Any
    ) -> int:
        return self._store.commit_import(conn, user_id, imported, **details)  # type: ignore[arg-type]


def create_service(
    settings: Settings,
    db: Database,
    client: httpx.AsyncClient,
    store: ArtifactStore,
    bus: EventBus | None = None,
    **options: Any,
) -> AcquisitionService:
    """The production service. `options` go to `AcquisitionService`, for example `work_card`."""
    service = AcquisitionService(
        db,
        build_providers(settings, db, client),
        StoreArtifacts(store),
        bus,
        data_dir=settings.data_dir,
        languages=lambda: settings.languages,
        **options,
    )
    if bus is not None:
        bus.register("job", service.job_event)
    return service
