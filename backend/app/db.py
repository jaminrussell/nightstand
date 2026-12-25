"""SQLite access: pooled connections, short transactions, migrations, and backups.

Usage:

    with db.read() as conn:      # a consistent snapshot
        row = conn.execute("SELECT ...", (...,)).fetchone()

    with db.write() as conn:     # BEGIN IMMEDIATE ... COMMIT, or ROLLBACK on an exception
        conn.execute("INSERT ...")

    await db.run_write(fn, arg)  # calls fn(conn, arg) in a worker thread

Do not `await` inside a `read()` or `write()` block.
"""

from __future__ import annotations

import logging
import queue
import re
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Concatenate

import anyio.to_thread
from fastapi import Request

log = logging.getLogger(__name__)

MIGRATIONS_DIR = Path(__file__).with_name("migrations")
BACKUPS_KEPT = 14


def now_ms() -> int:
    return time.time_ns() // 1_000_000


def iso(ms: int | None) -> str | None:
    """UTC Unix milliseconds to `YYYY-MM-DDTHH:MM:SSZ`."""
    if ms is None:
        return None
    return datetime.fromtimestamp(ms // 1000, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def like(text: str) -> str:
    """A `LIKE ... ESCAPE '\\'` pattern that finds `text` anywhere."""
    return "%" + re.sub(r"([\\%_])", r"\\\1", text) + "%"


class Database:
    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._idle: queue.SimpleQueue[sqlite3.Connection] = queue.SimpleQueue()
        self._write_lock = threading.Lock()
        self._writer: int | None = None

    def _connect(self) -> sqlite3.Connection:
        # A connection moves between threads, but only one thread uses it at a time.
        conn = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    @contextmanager
    def _transaction(self, begin: str) -> Iterator[sqlite3.Connection]:
        try:
            conn = self._idle.get_nowait()
        except queue.Empty:
            conn = self._connect()
        try:
            conn.execute(begin)
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            self._idle.put(conn)

    @contextmanager
    def read(self) -> Iterator[sqlite3.Connection]:
        with self._transaction("BEGIN") as conn:
            yield conn

    @contextmanager
    def write(self) -> Iterator[sqlite3.Connection]:
        me = threading.get_ident()
        if self._writer == me:
            raise RuntimeError("nested write transaction: pass the open connection instead")
        with self._write_lock:
            self._writer = me
            try:
                with self._transaction("BEGIN IMMEDIATE") as conn:
                    yield conn
            finally:
                self._writer = None

    async def run_read[**P, T](
        self, fn: Callable[Concatenate[sqlite3.Connection, P], T], *args: P.args, **kwargs: P.kwargs
    ) -> T:
        def call() -> T:
            with self.read() as conn:
                return fn(conn, *args, **kwargs)

        return await anyio.to_thread.run_sync(call)

    async def run_write[**P, T](
        self, fn: Callable[Concatenate[sqlite3.Connection, P], T], *args: P.args, **kwargs: P.kwargs
    ) -> T:
        def call() -> T:
            with self.write() as conn:
                return fn(conn, *args, **kwargs)

        return await anyio.to_thread.run_sync(call)

    def migrate(self) -> list[str]:
        """Apply each new `migrations/*.sql` file, in name order, one transaction per file."""
        applied: list[str] = []
        conn = self._connect()
        try:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(name TEXT PRIMARY KEY, applied_at INTEGER NOT NULL)"
            )
            done = {row["name"] for row in conn.execute("SELECT name FROM schema_migrations")}
            for file in sorted(MIGRATIONS_DIR.glob("*.sql")):
                if file.name in done:
                    continue
                if not re.fullmatch(r"[\w.-]+", file.name):
                    raise RuntimeError(f"bad migration name: {file.name}")
                try:
                    conn.executescript(
                        f"BEGIN IMMEDIATE;\n{file.read_text('utf-8')}\n;"
                        f"INSERT INTO schema_migrations VALUES ('{file.name}', {now_ms()});\n"
                        "COMMIT;"
                    )
                except BaseException:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    raise
                applied.append(file.name)
                log.info("applied migration %s", file.name)
        finally:
            conn.close()
        return applied

    def backup(self, folder: Path) -> Path:
        """Write a consistent copy with the SQLite backup API and keep the newest 14."""
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / f"app-{datetime.now(UTC):%Y%m%dT%H%M%SZ}.db"
        temp = target.with_suffix(".partial")
        temp.unlink(missing_ok=True)
        source, copy = self._connect(), sqlite3.connect(temp)
        try:
            source.backup(copy)
            result = copy.execute("PRAGMA integrity_check").fetchone()[0]
        finally:
            copy.close()
            source.close()
        if result != "ok":
            temp.unlink(missing_ok=True)
            raise RuntimeError(f"backup failed the integrity check: {result}")
        temp.replace(target)
        for old in list_backups(folder)[:-BACKUPS_KEPT]:
            old.unlink(missing_ok=True)
        return target

    def close(self) -> None:
        while True:
            try:
                self._idle.get_nowait().close()
            except queue.Empty:
                return


def list_backups(folder: Path) -> list[Path]:
    """Oldest first. The names sort by time."""
    return sorted(folder.glob("app-*.db"))


# -- The `settings` table ----------------------------------------------------------------------


def get_setting(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else None


def set_setting(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO settings (key, value) VALUES (?, ?) "
        "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
        (key, value),
    )


def ensure_setting(conn: sqlite3.Connection, key: str, make: Callable[[], str]) -> str:
    """Return a value that is made once, at install time. Needs a write transaction."""
    value = get_setting(conn, key)
    if value is None:
        value = make()
        set_setting(conn, key, value)
    return value


def get_db(request: Request) -> Database:
    return request.app.state.db
