"""Content-addressed files and the library rows that point to them.

A file is stored once under its SHA-256, with mode 0444, and is never changed. `artifacts.path`
always holds the path below `files/`. A deleted book's file waits in `trash/` for 30 days; any
later use moves it back.

A job does this:

    imported = await store.import_book_async(path, Expected(title, authors))   # slow, no database
    with db.write() as conn:
        item_id = store.commit_import(conn, user_id, imported, work_id=...)
        conn.execute("UPDATE jobs SET state = 'READY_TO_SYNC', library_item_id = ? ...")

`import_book` raises `InvalidBook` (`BAD_FILE`, `DRM`, `WRONG_BOOK`), or `OSError` when the disk
is full.
"""

from __future__ import annotations

import hashlib
import io
import logging
import os
import shutil
import sqlite3
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import anyio.to_thread
from fastapi import Request
from PIL import Image, ImageOps

from app.artifacts.convert import ConversionError, convert_to_kepub
from app.artifacts.validate import BookInfo, Expected, InvalidBook, validate_epub
from app.config import Settings
from app.db import ensure_setting, now_ms

log = logging.getLogger(__name__)

Format = Literal["epub", "kepub"]
EXTENSION: dict[str, str] = {"epub": ".epub", "kepub": ".kepub.epub"}
TRASH_SECONDS = 30 * 24 * 3600
ORPHAN_SECONDS = 24 * 3600
MAX_COVER_PX = 2400
NO_KEPUB_WARNING = "Sent as a standard EPUB, because the Kobo version could not be made"
DAMAGED_WARNING = "The stored file is damaged. Choose a different file."


@dataclass(frozen=True)
class StoredFile:
    sha256: str
    format: Format
    fixed_layout: bool
    size_bytes: int
    path: str  # relative to `data_dir`
    converter: str | None = None


@dataclass(frozen=True)
class ImportedBook:
    """A checked and stored book that no library row uses yet."""

    info: BookInfo
    original: StoredFile
    kobo: StoredFile
    warning: str | None
    cover_path: str | None


def hash_file(path: Path) -> str:
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def _sync_dir(path: Path) -> None:
    handle = os.open(path, os.O_RDONLY)
    try:
        os.fsync(handle)
    finally:
        os.close(handle)


def write_atomic(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_name(f".{uuid.uuid4().hex}.tmp")
    try:
        with temp.open("xb") as file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        temp.replace(target)
    finally:
        temp.unlink(missing_ok=True)


def next_stamp(previous: int | None) -> int:
    """Now, but at least one second after `previous`: the Kobo sees only whole seconds."""
    return max(now_ms(), (previous or 0) + 1000)


class ArtifactStore:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.root = settings.data_dir
        self.files = self.root / "files"
        self.trash = self.root / "trash"
        self.incoming = self.root / "incoming"
        self.covers = self.root / "covers"
        for folder in (self.files, self.trash, self.incoming, self.covers):
            folder.mkdir(parents=True, exist_ok=True)

    # -- Files --

    def _trash_path(self, relative: str) -> Path:
        return self.trash / Path(relative).name

    def path(self, relative: str) -> Path:
        """The absolute path of a stored file. Takes it back from the trash when needed."""
        target = self.root / relative
        if not target.exists() and self._trash_path(relative).exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            self._trash_path(relative).replace(target)
        return target

    def is_intact(self, relative: str, size: int) -> bool:
        """The cheap check before each use: the file exists and has the exact size."""
        try:
            return self.path(relative).stat().st_size == size
        except OSError:
            return False

    def put(
        self,
        source: Path,
        format: Format,
        *,
        fixed_layout: bool = False,
        converter: str | None = None,
    ) -> StoredFile:
        """Copy a file into the store. Storing the same bytes again changes nothing."""
        temp = self.files / f".{uuid.uuid4().hex}.tmp"
        digest, size = hashlib.sha256(), 0
        try:
            with source.open("rb") as reader, temp.open("xb") as writer:
                while chunk := reader.read(1 << 20):
                    digest.update(chunk)
                    size += len(chunk)
                    writer.write(chunk)
                writer.flush()
                os.fchmod(writer.fileno(), 0o444)
                os.fsync(writer.fileno())
            sha = digest.hexdigest()
            relative = f"files/{sha[:2]}/{sha}{EXTENSION[format]}"
            target = self.path(relative)
            if not (target.exists() and hash_file(target) == sha):
                target.parent.mkdir(parents=True, exist_ok=True)
                temp.replace(target)
                _sync_dir(target.parent)
        finally:
            temp.unlink(missing_ok=True)
        return StoredFile(sha, format, fixed_layout, size, relative, converter)

    # -- Import --

    def job_dir(self, job_id: str) -> Path:
        """The private folder of one job. The job runner removes it."""
        if not job_id or "/" in job_id or job_id.startswith("."):
            raise ValueError("bad job id")
        folder = self.incoming / job_id
        folder.mkdir(parents=True, exist_ok=True)
        return folder

    def import_book(self, source: Path, expected: Expected | None = None) -> ImportedBook:
        """Validate, store, convert once, validate again, store. Never changes `source`."""
        work = self.incoming / f".import-{uuid.uuid4().hex}"
        work.mkdir()
        try:
            copy = work / "book.epub"
            shutil.copyfile(source, copy)
            info = validate_epub(copy, expected)
            original = self.put(
                copy, "kepub" if info.is_kepub else "epub", fixed_layout=info.fixed_layout
            )
            kobo, warnings = original, list(info.warnings)
            if not info.is_kepub and not info.fixed_layout:
                converted = work / "book.kepub.epub"
                try:
                    version = convert_to_kepub(copy, converted, self.settings.kepubify_path)
                    validate_epub(converted)
                    kobo = self.put(converted, "kepub", converter=version)
                except (ConversionError, InvalidBook) as error:
                    log.warning("serving the EPUB without conversion: %s", error)
                    warnings.append(NO_KEPUB_WARNING)
            cover = self.save_cover(info.cover) if info.cover else None
            return ImportedBook(info, original, kobo, ". ".join(warnings) or None, cover)
        finally:
            shutil.rmtree(work, ignore_errors=True)

    async def import_book_async(
        self, source: Path, expected: Expected | None = None
    ) -> ImportedBook:
        return await anyio.to_thread.run_sync(self.import_book, source, expected)

    def _save_artifact(self, conn: sqlite3.Connection, file: StoredFile) -> None:
        if not self.is_intact(file.path, file.size_bytes):
            raise OSError(f"stored file {file.sha256} is missing")
        now = now_ms()
        conn.execute(
            "INSERT INTO artifacts (sha256, format, fixed_layout, size_bytes, path, converter,"
            " verified_at, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (sha256) DO UPDATE SET verified_at = excluded.verified_at",
            (
                file.sha256,
                file.format,
                int(file.fixed_layout),
                file.size_bytes,
                file.path,
                file.converter,
                now,
                now,
            ),
        )

    def commit_import(
        self,
        conn: sqlite3.Connection,
        user_id: int,
        imported: ImportedBook,
        *,
        work_id: str | None = None,
        replaces_item_id: int | None = None,
        title: str | None = None,
        author: str | None = None,
        description: str | None = None,
        publisher: str | None = None,
        published: str | None = None,
        series_name: str | None = None,
        series_position: float | None = None,
        cover_path: str | None = None,
    ) -> int:
        """Save the artifacts and the library item in the caller's transaction.

        The keyword values come from the work and win over the metadata inside the file. For a
        book that is already in the library, this replaces the file and keeps the metadata.
        """
        self._save_artifact(conn, imported.original)
        self._save_artifact(conn, imported.kobo)
        if replaces_item_id is None and work_id is not None:
            live = conn.execute(
                "SELECT id FROM library_items"
                " WHERE user_id = ? AND work_id = ? AND deleted_at IS NULL",
                (user_id, work_id),
            ).fetchone()
            if live:
                replaces_item_id = live["id"]
                conn.execute(
                    "UPDATE library_items SET on_kobo = 1, kobo_changed_at = ?"
                    " WHERE id = ? AND on_kobo = 0",
                    (now_ms(), replaces_item_id),
                )
        if replaces_item_id is not None:
            self._replace_file(conn, user_id, replaces_item_id, imported)
            return replaces_item_id

        info, now = imported.info, now_ms()
        item_id = conn.execute(
            "INSERT INTO library_items (user_id, work_id, title, author, description, language,"
            " publisher, published, series_name, series_position, original_sha, kobo_sha,"
            " kobo_uuid, cover_path, warning, kobo_changed_at, metadata_updated_at, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING id",
            (
                user_id,
                work_id,
                title or info.title,
                author or info.author,
                description or info.description,
                info.language,
                publisher or info.publisher,
                published or info.published,
                series_name or info.series_name,
                series_position if series_name else info.series_position,
                imported.original.sha256,
                imported.kobo.sha256,
                f"new-{uuid.uuid4()}",
                cover_path or imported.cover_path,
                imported.warning,
                now,
                now,
                now,
            ),
        ).fetchone()["id"]
        conn.execute(
            "UPDATE library_items SET kobo_uuid = ? WHERE id = ?",
            (self._make_uuid(conn, item_id, 1), item_id),
        )
        return item_id

    @staticmethod
    def _make_uuid(conn: sqlite3.Connection, item_id: int, generation: int) -> str:
        namespace = ensure_setting(conn, "kobo.namespace", lambda: str(uuid.uuid4()))
        return str(uuid.uuid5(uuid.UUID(namespace), f"{item_id}:{generation}"))

    def _replace_file(
        self, conn: sqlite3.Connection, user_id: int, item_id: int, imported: ImportedBook
    ) -> None:
        """New bytes get a new Kobo UUID. The Kobo sees a removed book and a new book."""
        item = conn.execute(
            "SELECT * FROM library_items WHERE id = ? AND user_id = ? AND deleted_at IS NULL",
            (item_id, user_id),
        ).fetchone()
        if item is None:
            raise LookupError("the book to replace is not in the library")
        if (
            item["kobo_sha"] == imported.kobo.sha256
            and item["original_sha"] == imported.original.sha256
        ):
            conn.execute("UPDATE library_items SET damaged_at = NULL WHERE id = ?", (item_id,))
            return
        now, generation = now_ms(), item["file_generation"] + 1
        self._bury(conn, item, now)
        conn.execute(
            "UPDATE library_items SET original_sha = ?, kobo_sha = ?, file_generation = ?,"
            " kobo_uuid = ?, warning = ?, damaged_at = NULL, kobo_changed_at = ?,"
            " cover_path = COALESCE(cover_path, ?) WHERE id = ?",
            (
                imported.original.sha256,
                imported.kobo.sha256,
                generation,
                self._make_uuid(conn, item_id, generation),
                imported.warning,
                now,
                imported.cover_path,
                item_id,
            ),
        )
        self._trash_unused(conn, item["original_sha"], item["kobo_sha"])

    @staticmethod
    def _bury(conn: sqlite3.Connection, item: sqlite3.Row, at: int) -> None:
        conn.execute(
            "INSERT INTO kobo_tombstones VALUES (?, ?, 'book', ?, ?) ON CONFLICT (id) DO NOTHING",
            (item["kobo_uuid"], item["user_id"], item["title"], at),
        )

    # -- Delete, undelete, purge --

    def _trash_unused(self, conn: sqlite3.Connection, *hashes: str) -> None:
        """Move files that no live book uses. The write transaction keeps out new users."""
        for sha in set(hashes):
            used = conn.execute(
                "SELECT 1 FROM library_items"
                " WHERE (original_sha = ?1 OR kobo_sha = ?1) AND deleted_at IS NULL",
                (sha,),
            ).fetchone()
            row = conn.execute("SELECT path FROM artifacts WHERE sha256 = ?", (sha,)).fetchone()
            if used or row is None:
                continue
            source, target = self.root / row["path"], self._trash_path(row["path"])
            if source.exists():
                source.replace(target)
                os.utime(target)  # the 30 days start now

    def delete_item(self, conn: sqlite3.Connection, item: sqlite3.Row) -> None:
        conn.execute("UPDATE library_items SET deleted_at = ? WHERE id = ?", (now_ms(), item["id"]))
        self._trash_unused(conn, item["original_sha"], item["kobo_sha"])

    def undelete_item(self, conn: sqlite3.Connection, item: sqlite3.Row) -> None:
        """Raises `sqlite3.IntegrityError` when the same work was added again."""
        conn.execute(
            "UPDATE library_items SET deleted_at = NULL, kobo_changed_at = ? WHERE id = ?",
            (next_stamp(item["deleted_at"]), item["id"]),
        )
        for sha in (item["original_sha"], item["kobo_sha"]):
            self.path(self._row(conn, sha)["path"])

    @staticmethod
    def _row(conn: sqlite3.Connection, sha: str) -> sqlite3.Row:
        return conn.execute("SELECT * FROM artifacts WHERE sha256 = ?", (sha,)).fetchone()

    def purge(self, conn: sqlite3.Connection) -> int:
        """Remove books and files that have been in the trash for more than 30 days."""
        limit = now_ms() - TRASH_SECONDS * 1000
        old = conn.execute(
            "SELECT * FROM library_items WHERE deleted_at IS NOT NULL AND deleted_at < ?", (limit,)
        ).fetchall()
        for item in old:
            self._bury(conn, item, item["deleted_at"])
            for column in ("library_item_id", "replaces_item_id"):
                conn.execute(f"UPDATE jobs SET {column} = NULL WHERE {column} = ?", (item["id"],))
            conn.execute("DELETE FROM library_items WHERE id = ?", (item["id"],))
        unused = conn.execute(
            "SELECT * FROM artifacts a WHERE NOT EXISTS (SELECT 1 FROM library_items i"
            " WHERE i.original_sha = a.sha256 OR i.kobo_sha = a.sha256)"
        ).fetchall()
        for row in unused:
            trashed = self._trash_path(row["path"])
            if trashed.exists() and trashed.stat().st_mtime * 1000 > limit:
                continue
            trashed.unlink(missing_ok=True)
            (self.root / row["path"]).unlink(missing_ok=True)
            conn.execute("DELETE FROM artifacts WHERE sha256 = ?", (row["sha256"],))
        self._remove_orphans(conn)
        return len(old)

    def _remove_orphans(self, conn: sqlite3.Connection) -> None:
        """Files that a stopped import left behind."""
        limit = time.time() - ORPHAN_SECONDS
        known = {row["path"] for row in conn.execute("SELECT path FROM artifacts")}
        for file in self.files.rglob("*"):
            if (
                file.is_file()
                and str(file.relative_to(self.root)) not in known
                and file.stat().st_mtime < limit
            ):
                file.unlink(missing_ok=True)
        for folder in self.incoming.glob(".import-*"):
            if folder.stat().st_mtime < limit:
                shutil.rmtree(folder, ignore_errors=True)

    # -- Integrity --

    def is_exact(self, relative: str, size: int, sha: str) -> bool:
        """The full check: size and SHA-256."""
        try:
            return self.is_intact(relative, size) and hash_file(self.path(relative)) == sha
        except OSError:
            log.exception("could not read a stored file")
            return False

    def recheck(self, conn: sqlite3.Connection, sha: str) -> bool:
        row = self._row(conn, sha)
        good = self.is_exact(row["path"], row["size_bytes"], sha)
        self.record_check(conn, sha, good)
        return good

    def record_check(self, conn: sqlite3.Connection, sha: str, good: bool) -> None:
        """Mark or clear the damage."""
        if good:
            conn.execute("UPDATE artifacts SET verified_at = ? WHERE sha256 = ?", (now_ms(), sha))
            conn.execute("UPDATE library_items SET damaged_at = NULL WHERE kobo_sha = ?", (sha,))
        else:
            log.error("stored file %s is damaged or missing", sha)
            self.mark_damaged(conn, sha)

    @staticmethod
    def mark_damaged(conn: sqlite3.Connection, sha: str) -> None:
        conn.execute(
            "UPDATE library_items SET damaged_at = ? WHERE kobo_sha = ? AND damaged_at IS NULL",
            (now_ms(), sha),
        )

    @staticmethod
    def live_artifacts(conn: sqlite3.Connection) -> list[sqlite3.Row]:
        return conn.execute(
            "SELECT * FROM artifacts WHERE sha256 IN"
            " (SELECT original_sha FROM library_items WHERE deleted_at IS NULL"
            "  UNION SELECT kobo_sha FROM library_items WHERE deleted_at IS NULL)"
        ).fetchall()

    # -- Covers --

    def save_cover(self, data: bytes) -> str | None:
        """Store a cover as an RGB JPEG. Returns its path below `data_dir`, or None."""
        try:
            with Image.open(io.BytesIO(data)) as image:
                picture = to_rgb(ImageOps.exif_transpose(image))
        except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
            log.warning("could not read a cover image")
            return None
        picture.thumbnail((MAX_COVER_PX, MAX_COVER_PX), Image.Resampling.LANCZOS)
        out = io.BytesIO()
        picture.save(out, "JPEG", quality=92)
        relative = f"covers/items/{hashlib.sha256(out.getvalue()).hexdigest()}.jpg"
        if not (self.root / relative).exists():
            write_atomic(self.root / relative, out.getvalue())
        return relative

    def set_cover(self, conn: sqlite3.Connection, item_id: int, cover_path: str) -> None:
        """A new cover gets a new revision, so the Kobo and the browser load it again."""
        previous = conn.execute(
            "SELECT metadata_updated_at FROM library_items WHERE id = ?", (item_id,)
        ).fetchone()["metadata_updated_at"]
        conn.execute(
            "UPDATE library_items SET cover_path = ?, cover_rev = cover_rev + 1,"
            " metadata_updated_at = ? WHERE id = ?",
            (cover_path, next_stamp(previous), item_id),
        )


def to_rgb(image: Image.Image) -> Image.Image:
    """Put transparent images on white. JPEG has no transparency."""
    if image.mode in ("RGBA", "LA", "PA") or "transparency" in image.info:
        layer = image.convert("RGBA")
        page = Image.new("RGB", layer.size, "white")
        page.paste(layer, mask=layer.getchannel("A"))
        return page
    return image.convert("RGB")


def get_store(request: Request) -> ArtifactStore:
    return request.app.state.store
