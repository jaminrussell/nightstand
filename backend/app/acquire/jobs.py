"""The acquisition job runner.

Guarantee: no job waits without a limit. Three independent layers enforce it.

1. Every active state has `deadline_at` in the database. A CHECK constraint needs it.
2. Each step of a job runs inside `bounded()`, which gives up on code that does not stop.
3. A watchdog reads the database every 15 seconds and settles each job whose deadline passed,
   also when the step that owned the job is stuck or gone.

One process owns all jobs. A dispatcher starts one task for each active job, so a slow download
never makes the next book wait. The database row is the only state: a task that is replaced can
still run for a moment, but `_guarded` refuses its writes.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import logging
import os
import shutil
import sqlite3
import time
import uuid
from collections.abc import Callable, Coroutine, Iterable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal

from app.db import iso
from app.metadata.fusion import author_key, title_key

from .base import (
    MAX_FILE_BYTES,
    AcquireError,
    AcquisitionProvider,
    ArtifactError,
    ArtifactPipeline,
    BookInfo,
    Candidate,
    Database,
    EventPublisher,
    FetchFailed,
    Imported,
    ProviderResult,
    ProviderUnavailable,
    Setting,
    StoredArtifact,
    Wanted,
    abandon,
    bounded,
    is_disk_full,
    require_zip,
    resolve,
)
from .scoring import (
    AUTO_PICK,
    evaluate,
    identity_problem,
    recommended,
)
from .upload import title_from_filename

log = logging.getLogger(__name__)

ACTIVE = ("QUEUED", "SEARCHING", "DOWNLOADING", "CONVERTING")
_ACTIVE = "('QUEUED','SEARCHING','DOWNLOADING','CONVERTING')"
MINUTE = 60 * 1000
DAY = 24 * 60 * MINUTE

# Reason codes and their actions (section 3.3). `_actions` removes those that cannot work now.
REASON_ACTIONS: dict[str, tuple[str, ...]] = {
    "NO_COPIES": ("retry", "upload"),
    "LOW_CONFIDENCE": ("pick",),
    "SOURCE_DOWN": ("retry", "upload"),
    "BAD_FILE": ("pick", "retry", "upload"),
    "DRM": ("pick", "upload"),
    "WRONG_BOOK": ("use_anyway", "pick"),
    "DOWNLOAD_STALLED": ("pick", "retry"),
    "DISK_FULL": ("retry",),
    "WORKER_STALLED": ("retry",),
    "INTERRUPTED": ("retry",),
}
SERVER_PROBLEMS = ("DISK_FULL", "WORKER_STALLED", "INTERRUPTED")
FILE_PROBLEMS = ("BAD_FILE", "DRM", "WRONG_BOOK")
NO_KEPUB_WARNING = "Sent as a standard EPUB, because the Kobo version could not be made"

Conn = sqlite3.Connection
Row = sqlite3.Row


@dataclass(frozen=True)
class Limits:
    """Milliseconds, except where the name says something else."""

    queued: int = 5 * MINUTE
    searching: int = 90 * 1000
    download_stall: int = 5 * MINUTE
    download_total: int = 45 * MINUTE
    converting: int = 3 * MINUTE
    converter_run: int = 120 * 1000
    cover_seconds: float = 15.0
    keep_looking: int = 30 * DAY
    keep_looking_every: int = DAY
    history: int = 30 * DAY
    max_attempts: int = 3
    max_restarts: int = 3
    max_parallel: int = 32
    max_conversions: int = 4
    min_free_bytes: int = 300 * 1024 * 1024
    watchdog_seconds: float = 15.0
    poll_seconds: float = 1.0
    maintain_seconds: float = 3600.0


class _Revoked(Exception):
    """This task no longer owns the job."""


@dataclass(eq=False)
class _Run:
    job_id: str
    task: asyncio.Task[None] | None = None
    alive: bool = True
    # Set when the original EPUB is safe in the store, so that the watchdog can still use it.
    validated: Imported | None = None


WorkCardLoader = Callable[[Conn, int, str], dict[str, Any] | None]


def _now_ms() -> int:
    return time.time_ns() // 1_000_000


def basic_work_card(conn: Conn, user_id: int, work_id: str) -> dict[str, Any] | None:
    """A `WorkCard` from the tables of section 4. Wave 2 can inject the full builder."""
    work = conn.execute("SELECT * FROM works WHERE id = ?", (work_id,)).fetchone()
    if work is None:
        return None
    authors = conn.execute(
        "SELECT a.id, a.name FROM work_authors wa JOIN authors a ON a.id = wa.author_id "
        "WHERE wa.work_id = ? ORDER BY wa.position",
        (work_id,),
    ).fetchall()
    series = conn.execute(
        "SELECT s.id, s.name, ws.position, ws.confidence FROM work_series ws "
        "JOIN series s ON s.id = ws.series_id WHERE ws.work_id = ? ORDER BY ws.confidence DESC",
        (work_id,),
    ).fetchone()
    free = conn.execute(
        "SELECT 1 FROM work_identifiers WHERE work_id = ? AND scheme = 'gutenberg'", (work_id,)
    ).fetchone()
    rating = None
    if work["rating"] is not None:
        rating = {
            "value": work["rating"],
            "count": work["rating_count"] or 0,
            "source": work["rating_source"] or "",
        }
    return {
        "id": work["id"],
        "title": work["title"],
        "subtitle": work["subtitle"],
        "authors": [{"id": a["id"], "name": a["name"]} for a in authors],
        "cover_url": f"/api/covers/{work['id']}",
        "year": work["first_published"],
        "series": series
        and {
            "id": series["id"],
            "name": series["name"],
            "position": None if series["position"] is None else f"{series['position']:g}",
            "total": None,
            "confidence": series["confidence"],
        },
        "genres": json.loads(work["genres"]),
        "kind": work["kind"],
        "rating": rating,
        "instant": free is not None,
        "library": None,
        "job": None,
        "reason": None,
    }


class AcquisitionService:
    """All job operations. Every public method checks that the job belongs to the user."""

    def __init__(
        self,
        db: Database,
        providers: Sequence[AcquisitionProvider],
        artifacts: ArtifactPipeline,
        events: EventPublisher | None = None,
        *,
        data_dir: Path,
        languages: Setting[Sequence[str]] = ("en",),
        limits: Limits | None = None,
        clock: Callable[[], int] = _now_ms,
        work_card: WorkCardLoader = basic_work_card,
    ) -> None:
        self.db = db
        self.providers = list(providers)
        self.artifacts = artifacts
        self.events = events
        self.languages = languages
        self.limits = limits or Limits()
        self.clock = clock
        self.incoming = Path(data_dir) / "incoming"
        self.upload_dir = self.incoming / ".uploads"
        self._data_dir = Path(data_dir)
        self._work_card = work_card
        self._runs: dict[str, _Run] = {}
        self._wake = asyncio.Event()
        self._convert_slots = asyncio.Semaphore(self.limits.max_conversions)
        self._loops: dict[str, asyncio.Task[None]] = {}
        self._started = False
        self._beats: dict[str, int] = {}

    # == Lifecycle =============================================================================

    async def start(self) -> None:
        """Recover interrupted jobs, then start the dispatcher and the watchdog."""
        self.upload_dir.mkdir(parents=True, exist_ok=True)
        changed = await self.db.run_write(self._recover)
        await self.db.run_read(self._clean_incoming)
        self._started = True
        self._ensure_loops()
        self._publish(changed)

    async def stop(self) -> None:
        """Stop without changing any job. `start` recovers them."""
        self._started = False
        tasks = [*self._loops.values(), *(r.task for r in self._runs.values() if r.task)]
        self._loops.clear()
        for run in list(self._runs.values()):
            run.alive = False
        self._runs.clear()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.wait(tasks, timeout=5)

    def _ensure_loops(self) -> None:
        jobs = {
            "dispatcher": (self.dispatch_tick, self.limits.poll_seconds),
            "watchdog": (self.watchdog_tick, self.limits.watchdog_seconds),
            "maintenance": (self._maintain, self.limits.maintain_seconds),
        }
        for name, (tick, seconds) in jobs.items():
            task = self._loops.get(name)
            if task is None or task.done():
                if task is not None:
                    log.error("the %s stopped; starting it again", name)
                self._beats[name] = self.clock()
                self._loops[name] = asyncio.create_task(self._loop(name, tick, seconds))

    async def _loop(
        self, name: str, tick: Callable[[], Coroutine[Any, Any, None]], seconds: float
    ) -> None:
        while True:
            if name == "dispatcher":
                self._wake.clear()  # before the tick, so that a change during it is not lost
            try:
                await tick()
                self._beats[name] = self.clock()
            except Exception:
                log.exception("%s failed; it runs again", name)
            if name == "dispatcher":
                try:
                    async with asyncio.timeout(seconds):
                        await self._wake.wait()
                except TimeoutError:
                    pass
            else:
                await asyncio.sleep(seconds)

    async def _maintain(self) -> None:
        for provider in self.providers:
            maintain = getattr(provider, "maintain", None)
            if maintain is None or not provider.enabled:
                continue
            try:
                await bounded(maintain(), asyncio.get_running_loop().time() + 600)
            except Exception as error:  # noqa: BLE001 - logged, and never fatal
                log.warning("%s maintenance failed: %s", provider.name, type(error).__name__)

    async def health(self) -> dict[str, Any]:
        """`ok` is false when the runner is late, or when a job expired in the queue."""
        now = self.clock()
        late = [n for n in ("dispatcher", "watchdog") if now - self._beats.get(n, 0) > 2 * MINUTE]
        stalled = await self.db.run_read(
            lambda conn: conn.execute(
                "SELECT count(*) FROM jobs WHERE state = 'FAILED' "
                "AND reason_code = 'WORKER_STALLED' AND state_changed_at > ?",
                (now - 15 * MINUTE,),
            ).fetchone()[0]
        )
        ok = self._started and not late and not stalled
        return {"ok": ok, "running": len(self._runs), "late": late, "stalled_jobs": stalled}

    async def provider_health(self) -> list[dict[str, Any]]:
        async def check(p: AcquisitionProvider) -> dict[str, Any]:
            try:
                health = await bounded(p.health(), asyncio.get_running_loop().time() + 10)
                ok, message = health.ok, health.message
            except Exception as error:  # noqa: BLE001 - logged, and never fatal
                log.warning("%s health check: %s", p.name, type(error).__name__)
                ok, message = False, f"{p.label} did not respond."
            return {"name": p.name, "label": p.label, "enabled": p.enabled, "ok": ok,
                    "message": message}  # fmt: skip

        return list(await asyncio.gather(*(check(p) for p in self.providers)))

    def _recover(self, conn: Conn) -> list[tuple[int, str]]:
        now, changed = self.clock(), []
        for job in conn.execute(f"SELECT * FROM jobs WHERE state IN {_ACTIVE}").fetchall():
            if job["state"] == "QUEUED":  # no work was lost, but the server was off for a while
                conn.execute(
                    "UPDATE jobs SET deadline_at = ?, updated_at = ? WHERE id = ?",
                    (now + self.limits.queued, now, job["id"]),
                )
            elif job["restarts"] >= self.limits.max_restarts:
                self._fail(conn, job, "INTERRUPTED", "The server restarted too many times.", now)
            else:
                self._move(conn, job, "QUEUED", "The server restarted. Starting this step again.",
                           now, restarts=job["restarts"] + 1)  # fmt: skip
            changed.append((job["user_id"], job["id"]))
        return changed

    def _clean_incoming(self, conn: Conn) -> None:
        """Delete work folders that no job can use any more."""
        old = self.clock() - self.limits.history
        keep = {
            row["id"]
            for row in conn.execute(
                f"SELECT id FROM jobs WHERE state IN {_ACTIVE} "
                "OR (state IN ('FAILED','NEEDS_PICK') AND updated_at > ?)",
                (old,),
            )
        }
        for folder in self.incoming.iterdir():
            if folder.name not in keep and folder.is_dir() and not folder.is_symlink():
                shutil.rmtree(folder, ignore_errors=True)
        self.upload_dir.mkdir(parents=True, exist_ok=True)

    # == Dispatcher and watchdog ===============================================================

    async def dispatch_tick(self) -> None:
        """Start a task for each active job that has none, oldest first."""
        ids = await self.db.run_read(
            lambda conn: [
                row["id"]
                for row in conn.execute(
                    f"SELECT id FROM jobs WHERE state IN {_ACTIVE} ORDER BY created_at, id"
                )
            ]
        )
        for job_id in ids:
            if job_id not in self._runs and len(self._runs) < self.limits.max_parallel:
                run = self._runs[job_id] = _Run(job_id)
                run.task = asyncio.create_task(self._run(run), name=f"job {job_id}")
                run.task.add_done_callback(lambda task, run=run: self._ended(run, task))

    def _ended(self, run: _Run, task: asyncio.Task[None]) -> None:
        if self._runs.get(run.job_id) is run:
            del self._runs[run.job_id]
            self._wake.set()
        if not task.cancelled() and task.exception():
            log.error("job %s: the runner failed", run.job_id, exc_info=task.exception())

    def _revoke(self, job_id: str) -> _Run | None:
        run = self._runs.pop(job_id, None)
        if run:
            run.alive = False
            if run.task and not run.task.done():
                abandon(run.task)
        return run

    async def watchdog_tick(self) -> None:
        """Settle every job whose deadline passed. Never trust the task that owns it."""
        now = self.clock()
        expired = await self.db.run_read(
            lambda conn: [
                (row["user_id"], row["id"])
                for row in conn.execute(
                    f"SELECT id, user_id FROM jobs WHERE state IN {_ACTIVE} AND deadline_at <= ?",
                    (now,),
                )
            ]
        )
        for user_id, job_id in expired:
            run = self._revoke(job_id)
            validated = run.validated if run else None
            item_id = None
            try:
                item_id = await self.db.run_write(self._expire, job_id, validated)
            except Exception:
                log.exception("job %s: could not expire it; it fails instead", job_id)
                await self.db.run_write(self._expire_plainly, job_id)
            self._publish([(user_id, job_id)])
            if item_id is not None:
                self._emit("publish_library", user_id, item_id)
        self._publish(await self.db.run_write(self._keep_looking_tick))
        if self._started:
            self._ensure_loops()
        self._wake.set()

    def _expired_job(self, conn: Conn, job_id: str) -> Row | None:
        return conn.execute(
            f"SELECT * FROM jobs WHERE id = ? AND state IN {_ACTIVE} AND deadline_at <= ?",
            (job_id, self.clock()),
        ).fetchone()

    def _expire(self, conn: Conn, job_id: str, validated: Imported | None) -> int | None:
        job, now = self._expired_job(conn, job_id), self.clock()
        if job is None:
            return None  # it moved on just before
        log.warning("job %s: %s passed its deadline", job_id, job["state"])
        match job["state"]:
            case "QUEUED":
                self._fail(conn, job, "WORKER_STALLED", "The server did not start this job.", now)
            case "SEARCHING":
                self._decide(conn, job, now)
            case "DOWNLOADING":
                self._next_or_stop(conn, job, "DOWNLOAD_STALLED", "The download stopped.", now)
            case "CONVERTING" if validated:
                return self._commit(conn, job, validated, now)
            case "CONVERTING":
                self._next_or_stop(
                    conn, job, "WORKER_STALLED", "Checking the file took too long.", now
                )
        return None

    def _expire_plainly(self, conn: Conn, job_id: str) -> None:
        if job := self._expired_job(conn, job_id):
            reason = "Something went wrong on the server."
            self._fail(conn, job, "WORKER_STALLED", reason, self.clock())

    def _keep_looking_tick(self, conn: Conn) -> list[tuple[int, str]]:
        now, changed = self.clock(), []
        conn.execute(
            "UPDATE jobs SET keep_looking_until = NULL WHERE state = 'FAILED' "
            "AND keep_looking_until <= ?",
            (now,),
        )
        due = conn.execute(
            "SELECT * FROM jobs WHERE state = 'FAILED' AND keep_looking_until > ? "
            "AND state_changed_at <= ? ORDER BY state_changed_at LIMIT 5",
            (now, now - self.limits.keep_looking_every),
        ).fetchall()
        for job in due:
            if self._superseded(conn, job):
                conn.execute("UPDATE jobs SET keep_looking_until = NULL WHERE id = ?", (job["id"],))
            else:
                self._restart_search(conn, job, "Looking again.", now, forget_failures=False)
            changed.append((job["user_id"], job["id"]))
        return changed

    def _superseded(self, conn: Conn, job: Row) -> bool:
        """A newer job, or a book in the library, already does what this job is for."""
        if job["work_id"] is None:
            return False
        newer = conn.execute(
            "SELECT 1 FROM jobs WHERE user_id = ? AND work_id = ? AND id != ? "
            f"AND (created_at > ? OR state IN {_ACTIVE} OR state = 'NEEDS_PICK')",
            (job["user_id"], job["work_id"], job["id"], job["created_at"]),
        ).fetchone()
        owned = job["replaces_item_id"] is None and self._live_item(
            conn, job["user_id"], job["work_id"]
        )
        return bool(newer or owned)

    # == State changes =========================================================================

    def _move(
        self,
        conn: Conn,
        job: Row,
        state: str,
        message: str,
        now: int,
        *,
        reason_code: str | None = None,
        reason: str | None = None,
        **fields: Any,
    ) -> None:
        """The only place that changes `state`. It always sets the deadline and adds an event."""
        limit = {
            "QUEUED": self.limits.queued,
            "SEARCHING": self.limits.searching,
            "DOWNLOADING": min(self.limits.download_stall, self.limits.download_total),
            "CONVERTING": self.limits.converting,
        }.get(state)
        values = {
            "state": state,
            # Always a new value: `_guarded` uses it to recognize one visit to a state.
            "state_changed_at": max(now, job["state_changed_at"] + 1),
            "updated_at": now,
            "deadline_at": None if limit is None else now + limit,
            "reason_code": reason_code,
            "reason": reason,
            "status_text": message,
            "progress": None,
            "bytes_done": None,
            "bytes_total": None,
            "progress_at": now if state == "DOWNLOADING" else None,
            **fields,
        }
        columns = ", ".join(f"{name} = ?" for name in values)
        conn.execute(f"UPDATE jobs SET {columns} WHERE id = ?", (*values.values(), job["id"]))
        conn.execute(
            "INSERT INTO job_events (job_id, at, state, message) VALUES (?, ?, ?, ?)",
            (job["id"], now, state, message),
        )
        if state in ("READY_TO_SYNC", "CANCELLED"):
            shutil.rmtree(self._folder(job["id"]), ignore_errors=True)

    def _fail(self, conn: Conn, job: Row, code: str, reason: str, now: int) -> None:
        self._move(conn, job, "FAILED", reason, now, reason_code=code, reason=reason)

    def _ask(self, conn: Conn, job: Row, code: str, reason: str, now: int) -> None:
        self._move(conn, job, "NEEDS_PICK", reason, now, reason_code=code, reason=reason)

    def _folder(self, job_id: str) -> Path:
        return self.incoming / job_id

    def _book(self, job_id: str) -> Path:
        """The one file that this job wants to add. It exists only after a complete download."""
        return self._folder(job_id) / "book.epub"

    def _visible(self, conn: Conn, job_id: str) -> list[Row]:
        return conn.execute(
            "SELECT * FROM candidates WHERE job_id = ? AND rejected_reason IS NULL "
            "ORDER BY score DESC, id",
            (job_id,),
        ).fetchall()

    def _start_download(
        self, conn: Conn, job: Row, candidate: Row, now: int, **fields: Any
    ) -> None:
        self._book(job["id"]).unlink(missing_ok=True)
        self._move(conn, job, "DOWNLOADING", f"Downloading from {candidate['source_label']}", now,
                   candidate_id=candidate["id"], **fields)  # fmt: skip

    def _decide(self, conn: Conn, job: Row, now: int) -> None:
        """The search ended or expired. Use the candidates found so far."""
        results = json.loads(job["providers"])
        for result in results:
            if result["result"] == "pending":
                result.update(result="unavailable", message="Did not answer in time.")
        conn.execute("UPDATE jobs SET providers = ? WHERE id = ?", (json.dumps(results), job["id"]))
        visible = self._visible(conn, job["id"])
        fresh = [c for c in visible if c["failure"] is None]
        if job["mode"] == "auto" and fresh and fresh[0]["score"] >= AUTO_PICK:
            self._start_download(conn, job, fresh[0], now)
        elif visible:
            sure = job["mode"] == "pick"
            text = "Choose the copy you want." if sure else (
                "We found copies but are not sure they match."
            )  # fmt: skip
            self._ask(conn, job, "LOW_CONFIDENCE", text, now)
        elif down := [r["name"] for r in results if r["result"] == "unavailable"]:
            names = " and ".join(self._label(name) for name in down)
            self._fail(conn, job, "SOURCE_DOWN", f"{names} did not respond.", now)
        elif results:
            count = f"{len(results)} source{'s' if len(results) != 1 else ''}"
            self._fail(conn, job, "NO_COPIES", f"No EPUB found in {count}.", now)
        else:
            self._fail(conn, job, "NO_COPIES", "No book sources are turned on.", now)

    def _label(self, name: str) -> str:
        return next((p.label for p in self.providers if p.name == name), name)

    def _next_or_stop(self, conn: Conn, job: Row, code: str, reason: str, now: int) -> None:
        """The current file failed. Try the next good candidate, up to three in total."""
        attempts = job["attempts"]
        if job["candidate_id"] is not None:
            attempts += 1
            hide = reason if code in FILE_PROBLEMS else None
            conn.execute(
                "UPDATE candidates SET attempted_at = ?, failure = ?, "
                "rejected_reason = coalesce(?, rejected_reason) WHERE id = ?",
                (now, code, hide, job["candidate_id"]),
            )
        conn.execute("UPDATE jobs SET attempts = ? WHERE id = ?", (attempts, job["id"]))
        if code in ("BAD_FILE", "DRM"):
            self._book(job["id"]).unlink(missing_ok=True)
        visible = self._visible(conn, job["id"])
        automatic = job["mode"] == "auto" and job["candidate_id"] is not None
        if automatic and code != "DISK_FULL" and attempts < self.limits.max_attempts:
            good = [c for c in visible if c["failure"] is None and c["score"] >= AUTO_PICK]
            if good:
                self._start_download(conn, job, good[0], now)
                return
        if visible and code not in SERVER_PROBLEMS:
            self._ask(conn, job, code, reason, now)
        else:
            self._fail(conn, job, code, reason, now)

    def _restart_search(
        self, conn: Conn, job: Row, message: str, now: int, *, forget_failures: bool
    ) -> None:
        """Queue the job for a new search. A daily retry does not download a bad file again."""
        keep = "" if forget_failures else f"AND coalesce(failure, '') NOT IN {FILE_PROBLEMS}"
        conn.execute(f"DELETE FROM candidates WHERE job_id = ? {keep}", (job["id"],))
        self._book(job["id"]).unlink(missing_ok=True)
        self._move(conn, job, "QUEUED", message, now, candidate_id=None, attempts=0, restarts=0,
                   allow_mismatch=0, providers="[]")  # fmt: skip

    # == Running one job =======================================================================

    async def _run(self, run: _Run) -> None:
        """Do one step for the current state, then read the state again, until it is settled."""
        steps = {
            "QUEUED": self._do_start,
            "SEARCHING": self._do_search,
            "DOWNLOADING": self._do_download,
            "CONVERTING": self._do_convert,
        }
        before = None
        while run.alive:
            job = await self.db.run_read(_get, run.job_id)
            if job is None or job["state"] not in ACTIVE:
                return
            position = (job["state"], job["candidate_id"], job["attempts"])
            try:
                if position == before:
                    raise RuntimeError(f"{job['state']} made no progress")
                before = position
                await steps[job["state"]](run, job)
            except _Revoked:
                return
            except Exception as error:
                log.exception("job %s: %s failed", run.job_id, job["state"])
                full = is_disk_full(error)
                code = "DISK_FULL" if full else "INTERRUPTED"
                reason = (
                    "The server disk is full." if full else "Something went wrong on the server."
                )
                try:
                    await self._guarded(run, job, self._fail, code, reason, self.clock())
                except _Revoked:
                    return
            self._publish([(job["user_id"], run.job_id)])

    async def _guarded[T](
        self, run: _Run, job: Row, fn: Callable[..., T], *args: Any, **kwargs: Any
    ) -> T:
        """Call `fn(conn, current_row, ...)`, but only while this task still owns this state."""

        def call(conn: Conn) -> T:
            current = _get(conn, run.job_id)
            same = current is not None and all(
                current[key] == job[key]
                for key in ("state", "state_changed_at", "candidate_id", "attempts")
            )
            if not run.alive or not same:
                raise _Revoked
            return fn(conn, current, *args, **kwargs)

        return await self.db.run_write(call)

    def _loop_time(self, deadline_ms: int, margin: float = 0.0) -> float:
        left = (deadline_ms - self.clock()) / 1000 - margin
        return asyncio.get_running_loop().time() + max(0.0, left)

    async def _do_start(self, run: _Run, job: Row) -> None:
        def start(conn: Conn, job: Row) -> None:
            now = self.clock()
            if self._book(job["id"]).is_file():
                self._move(conn, job, "CONVERTING", "Checking the file", now)
                return
            if job["candidate_id"] is not None:
                candidate = conn.execute(
                    "SELECT * FROM candidates WHERE id = ? AND rejected_reason IS NULL",
                    (job["candidate_id"],),
                ).fetchone()
                if candidate:
                    self._start_download(conn, job, candidate, now)
                    return
            wanted = self._wanted(conn, job)
            if wanted is None:
                self._fail(conn, job, "INTERRUPTED", "The uploaded file is gone. Upload it again.",
                           now)  # fmt: skip
                return
            pending = [ProviderResult(p.name, "pending").as_json() for p in self._enabled()]
            count = f"{len(pending)} source{'s' if len(pending) != 1 else ''}"
            self._move(conn, job, "SEARCHING", f"Searching {count}", now, candidate_id=None,
                       providers=json.dumps(pending))  # fmt: skip

        await self._guarded(run, job, start)

    def _enabled(self) -> list[AcquisitionProvider]:
        return [p for p in self.providers if p.enabled]

    def _wanted(self, conn: Conn, job: Row) -> Wanted | None:
        """The book that the job is for, or None for an upload without a target."""
        if job["work_id"] is not None:
            work = conn.execute("SELECT * FROM works WHERE id = ?", (job["work_id"],)).fetchone()
            series = _series(conn, job["work_id"])
            return Wanted(
                work_id=work["id"],
                title=work["title"],
                subtitle=work["subtitle"],
                author=_author_line(conn, job["work_id"]) or None,
                language=work["language"],
                series_name=series[0],
            )
        if job["replaces_item_id"] is not None:
            item = conn.execute(
                "SELECT * FROM library_items WHERE id = ?", (job["replaces_item_id"],)
            ).fetchone()
            return Wanted(
                work_id=f"item_{item['id']}",
                title=item["title"],
                author=item["author"] or None,
                language=item["language"],
                series_name=item["series_name"],
            )
        return None

    # -- Search --

    async def _do_search(self, run: _Run, job: Row) -> None:
        wanted = await self.db.run_read(self._wanted, job)
        if wanted is None:
            raise RuntimeError("a search needs a book")
        languages = tuple(resolve(self.languages))
        until = self._loop_time(job["deadline_at"], margin=1.0)
        found = asyncio.Event()

        async def ask(provider: AcquisitionProvider) -> None:
            accepted, message = 0, None
            try:
                # Each source tries the shorter queries by itself, so a slow source does not
                # delay the others. Stop as soon as any source has a usable copy.
                for query in wanted.variants():
                    items = await provider.search(query, until)
                    message = message or getattr(items, "message", None)
                    accepted = await self._guarded(
                        run, job, self._save_candidates, wanted, list(items), languages
                    )
                    if accepted:
                        found.set()
                    if found.is_set():
                        break
                result = ProviderResult(provider.name, "ok" if accepted else "empty", message)
            except _Revoked:
                raise
            except ProviderUnavailable as error:
                text = str(error) or f"{provider.label} did not respond."
                result = ProviderResult(provider.name, "unavailable", text)
            except Exception as error:
                log.warning("%s search failed: %s", provider.name, type(error).__name__,
                            exc_info=not str(type(error).__module__).startswith("httpx"))  # fmt: skip
                result = ProviderResult(
                    provider.name, "unavailable", f"{provider.label} had an unexpected problem."
                )
            await self._guarded(run, job, _save_result, result)

        answers = await asyncio.gather(
            *(bounded(ask(p), until) for p in self._enabled()), return_exceptions=True
        )
        for answer in answers:
            if isinstance(answer, _Revoked):
                raise answer
            if isinstance(answer, Exception) and not isinstance(answer, TimeoutError):
                raise answer
        await self._guarded(run, job, lambda conn, job: self._decide(conn, job, self.clock()))

    def _save_candidates(
        self, conn: Conn, job: Row, wanted: Wanted, items: list[Candidate], languages: Sequence[str]
    ) -> int:
        """Save every candidate, also the rejected ones. Return the number that can be used."""
        accepted = 0
        for item in items[:200]:
            verdict = evaluate(item, wanted, languages)
            c = verdict.candidate
            conn.execute(
                "INSERT INTO candidates (job_id, provider, provider_ref, title, author, format, "
                "size_bytes, language, source_label, score, warnings, rejected_reason, payload) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT (job_id, provider, provider_ref) DO UPDATE SET "
                "score = excluded.score, warnings = excluded.warnings, payload = excluded.payload, "
                "rejected_reason = CASE WHEN failure IS NULL THEN excluded.rejected_reason "
                "ELSE rejected_reason END",
                (job["id"], c.provider, c.provider_ref, c.title[:500], c.author, c.format,
                 c.size_bytes, c.language, c.source_label, c.score, json.dumps(c.warnings),
                 verdict.rejected_reason, json.dumps(c.payload)),
            )  # fmt: skip
            accepted += verdict.accepted
        return accepted

    # -- Download --

    async def _do_download(self, run: _Run, job: Row) -> None:
        loop = asyncio.get_running_loop()
        row = await self.db.run_read(
            lambda conn: conn.execute(
                "SELECT * FROM candidates WHERE id = ?", (job["candidate_id"],)
            ).fetchone()
        )
        provider = next((p for p in self._enabled() if row and p.name == row["provider"]), None)

        async def stop(code: str, reason: str) -> None:
            await self._guarded(run, job, self._next_or_stop, code, reason, self.clock())

        if provider is None:
            await stop("SOURCE_DOWN", "This source is turned off.")
            return
        folder = self._folder(job["id"])
        folder.mkdir(parents=True, exist_ok=True)
        if shutil.disk_usage(folder).free < self.limits.min_free_bytes:
            await stop("DISK_FULL", "The server disk is full.")
            return

        candidate = _candidate(row)
        total_until = self._loop_time(job["state_changed_at"] + self.limits.download_total)
        moved_at = loop.time()
        saved_at = -1.0
        seen: tuple[Any, ...] = ()
        current = True

        async def progress(
            done: int | None = None,
            total: int | None = None,
            *,
            fraction: float | None = None,
            text: str | None = None,
        ) -> None:
            """Only a change is progress. The same numbers again do not move the deadline."""
            nonlocal moved_at, saved_at, seen
            if not current or not run.alive:
                raise _Revoked
            if fraction is None and done is not None and total:
                fraction = min(1.0, done / total)
            if (done, fraction, text) == seen:
                return
            seen, moved_at = (done, fraction, text), loop.time()
            if saved_at < 0 or moved_at - saved_at >= 1.0:
                saved_at = moved_at
                await self._guarded(run, job, self._save_progress, done, total, fraction, text)
                self._publish([(job["user_id"], job["id"])])

        def until() -> float:
            return min(moved_at + self.limits.download_stall / 1000, total_until)

        # A unique name, so that an old download cannot write into the file of a new one.
        dest = folder / f"fetch-{uuid.uuid4().hex[:12]}.epub"
        try:
            path = await bounded(provider.fetch(candidate, dest, progress), until)
            self._check_fetched(path, folder, provider.label)
        except _Revoked:
            raise
        except TimeoutError:
            await stop("DOWNLOAD_STALLED", "The download stopped.")
        except ProviderUnavailable:
            await stop("SOURCE_DOWN", f"{provider.label} did not respond.")
        except FetchFailed as error:
            await stop(error.code, error.message)
        except Exception as error:
            if is_disk_full(error):
                await stop("DISK_FULL", "The server disk is full.")
                return
            log.warning(
                "%s download failed: %s", provider.name, type(error).__name__, exc_info=True
            )
            await stop("DOWNLOAD_STALLED", "The download stopped.")
        else:

            def keep(conn: Conn, job: Row) -> None:
                self._move(conn, job, "CONVERTING", "Checking the file", self.clock())
                os.replace(path, self._book(job["id"]))

            await self._guarded(run, job, keep)
        finally:
            current = False

    @staticmethod
    def _check_fetched(path: Path, folder: Path, label: str) -> None:
        if path.is_symlink() or not path.is_file() or path.resolve().parent != folder.resolve():
            raise FetchFailed("BAD_FILE", "The download did not make a file.")
        if not 0 < path.stat().st_size <= MAX_FILE_BYTES:
            raise FetchFailed("BAD_FILE", "The file has the wrong size for a book.")
        require_zip(path, label)

    def _save_progress(
        self,
        conn: Conn,
        job: Row,
        done: int | None,
        total: int | None,
        fraction: float | None,
        text: str | None,
    ) -> None:
        now = self.clock()
        deadline = min(
            now + self.limits.download_stall, job["state_changed_at"] + self.limits.download_total
        )
        conn.execute(
            "UPDATE jobs SET bytes_done = coalesce(?, bytes_done), "
            "bytes_total = coalesce(?, bytes_total), progress = coalesce(?, progress), "
            "status_text = coalesce(?, status_text), progress_at = ?, deadline_at = ?, "
            "updated_at = ? WHERE id = ?",
            (done, total, fraction, text, now, deadline, now, job["id"]),
        )

    # -- Check, convert, and store --

    async def _do_convert(self, run: _Run, job: Row) -> None:
        run.validated = None
        hard = self._loop_time(job["deadline_at"], margin=5.0)
        async with self._convert_slots:
            path = self._book(job["id"])

            async def stop(code: str, reason: str) -> None:
                await self._guarded(run, job, self._next_or_stop, code, reason, self.clock())

            if not path.is_file():
                await stop("INTERRUPTED", "The file is no longer on the server.")
                return
            try:
                info = await bounded(self.artifacts.validate(path), hard)
                if not job["allow_mismatch"]:
                    wanted = await self.db.run_read(self._wanted, job)
                    if wanted and (problem := identity_problem(info, wanted)):
                        raise ArtifactError("WRONG_BOOK", problem)
                original = await bounded(
                    self.artifacts.put(
                        path, "kepub" if info.is_kepub else "epub", fixed_layout=info.fixed_layout
                    ),
                    hard,
                )
            except TimeoutError:
                await stop("WORKER_STALLED", "Checking the file took too long.")
                return
            except Exception as error:
                code = getattr(error, "code", None)
                if code not in FILE_PROBLEMS:
                    raise
                await stop(code, _file_reason(code, error))
                return
            needs_kepub = not info.fixed_layout and not info.is_kepub
            imported = Imported(info, original, original, _warning(info, not needs_kepub))
            run.validated = imported
            imported = replace(imported, cover_path=await self._cover(run.job_id, info))
            run.validated = imported
            if needs_kepub and (kobo := await self._convert(run.job_id, path, hard)):
                imported = replace(imported, kobo=kobo, warning=_warning(info, True))
            item_id = await self._guarded(
                run, job, lambda conn, job: self._commit(conn, job, imported, self.clock())
            )
        if item_id is not None:
            self._emit("publish_library", job["user_id"], item_id)

    async def _cover(self, job_id: str, info: BookInfo) -> str | None:
        """A bad cover must not stop a good book."""
        try:
            until = asyncio.get_running_loop().time() + self.limits.cover_seconds
            return await bounded(self.artifacts.save_cover(info), until)
        except Exception as error:  # noqa: BLE001 - logged, and never fatal
            log.warning("job %s: no cover: %r", job_id, error)
            return None

    async def _convert(self, job_id: str, source: Path, hard: float) -> StoredArtifact | None:
        """The stored KEPUB, or None when the EPUB must do. Convert only once for each file."""
        loop = asyncio.get_running_loop()
        output = self._folder(job_id) / f"kobo-{uuid.uuid4().hex[:12]}.kepub.epub"
        limit = min(hard, loop.time() + self.limits.converter_run / 1000)
        try:
            version = await bounded(self.artifacts.convert(source, output), limit)
            await bounded(self.artifacts.validate(output), hard)
            return await bounded(self.artifacts.put(output, "kepub", converter=version), hard)
        except Exception as error:  # noqa: BLE001 - logged, and the EPUB is good
            log.warning("job %s: conversion failed: %r", job_id, error)
            return None

    def _commit(self, conn: Conn, job: Row, imported: Imported, now: int) -> int | None:
        """In one transaction: the artifacts, the library item, and the job state."""
        user_id, work_id, target = job["user_id"], job["work_id"], job["replaces_item_id"]
        item = None
        if target is not None:
            item = conn.execute(
                "SELECT * FROM library_items WHERE id = ? AND deleted_at IS NULL", (target,)
            ).fetchone()
            if item is None:
                self._move(conn, job, "CANCELLED", "The book was removed from the library.", now)
                return None
        elif work_id is not None:
            item = self._live_item(conn, user_id, work_id)
        else:
            # The same file again must not make a second copy on the Kobo.
            item = conn.execute(
                "SELECT * FROM library_items WHERE user_id = ? AND original_sha = ? "
                "AND deleted_at IS NULL",
                (user_id, imported.original.sha256),
            ).fetchone()
            work_id = item["work_id"] if item else self._match_work(conn, user_id, imported.info)

        if item is not None:
            if target is None and not item["on_kobo"]:  # the user asked for this book again
                conn.execute(
                    "UPDATE library_items SET on_kobo = 1, kobo_changed_at = ? WHERE id = ?",
                    (now, item["id"]),
                )
            item_id = self.artifacts.commit(
                conn, user_id, imported, work_id=work_id, replaces_item_id=item["id"]
            )
        else:
            details = self._details(conn, work_id) if work_id else {}
            details.setdefault("title", imported.info.title or job["title"] or "Untitled")
            item_id = self.artifacts.commit(conn, user_id, imported, work_id=work_id, **details)
        title = conn.execute("SELECT title FROM library_items WHERE id = ?", (item_id,)).fetchone()[
            "title"
        ]
        self._move(
            conn,
            job,
            "READY_TO_SYNC",
            "Ready. Tap Sync on your Kobo.",
            now,
            progress=1.0,
            library_item_id=item_id,
            title=title,
            work_id=work_id,
            keep_looking_until=None,
        )
        return item_id

    @staticmethod
    def _details(conn: Conn, work_id: str) -> dict[str, Any]:
        """What we know about the work. It is better than the metadata in most files."""
        work = conn.execute("SELECT * FROM works WHERE id = ?", (work_id,)).fetchone()
        series, position = _series(conn, work_id)
        return {
            "title": work["title"],
            "author": _author_line(conn, work_id) or None,
            "description": work["description"],
            "published": work["release_date"],
            "series_name": series,
            "series_position": position,
        }

    def _match_work(self, conn: Conn, user_id: int, info: BookInfo) -> str | None:
        """Find a known work for an upload without a target. Never one that the user has."""
        if not info.title or not info.author:
            return None
        first = info.author.split(" & ")[0].split(";")[0]
        row = conn.execute(
            "SELECT id FROM works WHERE title_key = ? AND author_key = ? AND kind = 'book' LIMIT 1",
            (title_key(info.title), author_key(first)),
        ).fetchone()
        return row["id"] if row and not self._live_item(conn, user_id, row["id"]) else None

    @staticmethod
    def _live_item(conn: Conn, user_id: int, work_id: str) -> Row | None:
        return conn.execute(
            "SELECT * FROM library_items WHERE user_id = ? AND work_id = ? AND deleted_at IS NULL",
            (user_id, work_id),
        ).fetchone()

    # == Events ================================================================================

    def _emit(self, method: str, *args: Any) -> None:
        """An event is a hint. A problem with it must never change a job."""
        if self.events is None:
            return
        try:
            getattr(self.events, method)(*args)
        except Exception:
            log.exception("could not publish an event")

    def _publish(self, jobs: Iterable[tuple[int, str]]) -> None:
        for user_id, job_id in jobs:
            self._emit("publish_job", user_id, job_id)

    def job_event(self, user_id: int, job_id: str) -> dict[str, Any] | None:
        """The serializer for `EventBus.register("job", service.job_event)`."""
        with self.db.read() as conn:
            row = _get(conn, job_id)
            return self._json(conn, row) if row and row["user_id"] == user_id else None

    # == Reading jobs ==========================================================================

    def job_cards(
        self, conn: Conn, user_id: int, work_ids: Sequence[str]
    ) -> dict[str, dict[str, Any]]:
        """`WorkCard.job`: the newest job of each work, without its nested work."""
        rows = conn.execute(
            f"SELECT * FROM jobs WHERE user_id = ? AND work_id IN ({', '.join('?' * len(work_ids))})"
            " ORDER BY created_at, id",
            (user_id, *work_ids),
        ).fetchall()
        newest = {row["work_id"]: row for row in rows}
        return {work_id: self._json(conn, row, nested=True) for work_id, row in newest.items()}

    def _json(self, conn: Conn, job: Row, *, nested: bool = False) -> dict[str, Any]:
        """The `Job` type of section 6.3, plus `now`. A nested job is inside its own work."""
        count = conn.execute(
            "SELECT count(*) FROM candidates WHERE job_id = ? AND rejected_reason IS NULL",
            (job["id"],),
        ).fetchone()[0]
        work = None
        if job["work_id"] and not nested:
            work = self._work_card(conn, job["user_id"], job["work_id"])
        results = [r for r in json.loads(job["providers"]) if r["result"] != "pending"]
        return {
            "id": job["id"],
            "origin": job["origin"],
            "work": work or None,
            "title": (work or {}).get("title") or job["title"] or "Untitled",
            "state": job["state"],
            "progress": job["progress"],
            "bytes_done": job["bytes_done"],
            "bytes_total": job["bytes_total"],
            "state_changed_at": iso(job["state_changed_at"]),
            "progress_at": iso(job["progress_at"]),
            "status_text": "On your Kobo"
            if job["state"] == "SYNCED_TO_KOBO"  # `app.kobo` sets this state
            else job["status_text"] or "",
            "reason_code": job["reason_code"],
            "reason": job["reason"],
            "actions": self._actions(job, count),
            "candidate_count": count,
            "replaces_item_id": job["replaces_item_id"],
            "library_item_id": job["library_item_id"],
            "providers": results,
            "keep_looking_until": iso(job["keep_looking_until"]),
            "created_at": iso(job["created_at"]),
            "updated_at": iso(job["updated_at"]),
            "now": iso(self.clock()),
        }

    def _actions(self, job: Row, candidate_count: int) -> list[str]:
        if job["state"] in ACTIVE:
            return ["cancel"]
        if job["state"] not in ("NEEDS_PICK", "FAILED"):
            return []
        possible = {
            "retry": self._can_retry(job),
            "pick": candidate_count > 0,
            "use_anyway": self._book(job["id"]).is_file(),
            "upload": True,
        }
        actions = [a for a in REASON_ACTIONS.get(job["reason_code"], ("retry",)) if possible[a]]
        if job["state"] == "NEEDS_PICK":
            return [*actions, "cancel"]
        return actions or ["upload"]

    def _can_retry(self, job: Row) -> bool:
        has_target = job["work_id"] is not None or job["replaces_item_id"] is not None
        return has_target or (
            job["reason_code"] in SERVER_PROBLEMS and self._book(job["id"]).is_file()
        )

    def _mine(self, conn: Conn, user_id: int, job_id: str) -> Row:
        job = _get(conn, job_id)
        if job is None or job["user_id"] != user_id:
            raise AcquireError(404, "NOT_FOUND", "This job does not exist.")
        return job

    async def get_job(self, user_id: int, job_id: str) -> dict[str, Any]:
        return await self.db.run_read(
            lambda conn: self._json(conn, self._mine(conn, user_id, job_id))
        )

    # Jobs that still need something: working, waiting for the user, or waiting for the Kobo.
    # Leave out a job when a newer one for the same book took its place.
    _OPEN = f"""(
      j.state IN {_ACTIVE} OR j.state = 'NEEDS_PICK'
      OR (j.state = 'FAILED' AND (j.updated_at > :old OR j.keep_looking_until IS NOT NULL)
          AND NOT EXISTS (SELECT 1 FROM jobs n WHERE n.user_id = j.user_id
                          AND n.work_id = j.work_id AND n.created_at > j.created_at))
      OR (j.state = 'READY_TO_SYNC'
          AND EXISTS (SELECT 1 FROM library_items i WHERE i.id = j.library_item_id
                      AND i.deleted_at IS NULL AND i.on_kobo = 1)
          AND NOT EXISTS (SELECT 1 FROM jobs n WHERE n.library_item_id = j.library_item_id
                          AND n.state_changed_at > j.state_changed_at)))"""

    async def list_jobs(
        self, user_id: int, *, active: bool = False, cursor: str | None = None, limit: int = 50
    ) -> dict[str, Any]:
        after = _read_cursor(cursor)

        def read(conn: Conn) -> dict[str, Any]:
            now = self.clock()
            rows = conn.execute(
                f"SELECT j.* FROM jobs j WHERE j.user_id = :user AND {self._OPEN if active else '1'} "
                "AND (:at IS NULL OR (j.created_at, j.id) < (:at, :id)) "
                "ORDER BY j.created_at DESC, j.id DESC LIMIT :limit",
                {"user": user_id, "old": now - self.limits.history, "at": after and after[0],
                 "id": after and after[1], "limit": limit + 1},
            ).fetchall()  # fmt: skip
            more = len(rows) > limit
            rows = rows[:limit]
            return {
                "items": [self._json(conn, row) for row in rows],
                "next_cursor": _write_cursor(rows[-1]) if more else None,
                "now": iso(now),
            }

        return await self.db.run_read(read)

    async def activity(self, user_id: int) -> dict[str, Any]:
        page = await self.list_jobs(user_id, active=True, limit=200)

        def read(conn: Conn) -> list[dict[str, Any]]:
            rows = conn.execute(
                "SELECT e.at, e.job_id, e.state, e.message, "
                "coalesce(w.title, j.title, 'Untitled') AS title "
                "FROM job_events e JOIN jobs j ON j.id = e.job_id "
                "LEFT JOIN works w ON w.id = j.work_id "
                "WHERE j.user_id = ? AND e.at > ? ORDER BY e.at DESC, e.id DESC LIMIT 1000",
                (user_id, self.clock() - self.limits.history),
            )
            return [{**dict(row), "at": iso(row["at"])} for row in rows]

        events = await self.db.run_read(read)
        return {"now": iso(self.clock()), "active": page["items"], "events": events}

    async def list_candidates(self, user_id: int, job_id: str) -> dict[str, Any]:
        def read(conn: Conn) -> dict[str, Any]:
            self._mine(conn, user_id, job_id)
            items = []
            for index, row in enumerate(self._visible(conn, job_id)):
                warnings = json.loads(row["warnings"])
                best = index == 0 and row["failure"] is None
                items.append(
                    {
                        "id": row["id"],
                        "provider": row["provider"],
                        "source_label": row["source_label"],
                        "title": row["title"],
                        "author": row["author"],
                        "format": row["format"],
                        "size_bytes": row["size_bytes"],
                        "language": row["language"],
                        "score": row["score"],
                        "recommended": best
                        and recommended(row["score"], warnings, row["language"]),
                        "warnings": warnings,
                    }
                )
            hidden = conn.execute(
                "SELECT title, rejected_reason AS reason FROM candidates "
                "WHERE job_id = ? AND rejected_reason IS NOT NULL ORDER BY id",
                (job_id,),
            ).fetchall()
            return {
                "items": items,
                "hidden": [dict(row) for row in hidden[:100]],
                "rejected_count": len(hidden),
            }

        return await self.db.run_read(read)

    # == Changing jobs =========================================================================

    async def _change(
        self, user_id: int, job_id: str, fn: Callable[[Conn, Row], bool]
    ) -> dict[str, Any]:
        """`fn` returns True when it moved the job. Then the old task loses the job."""

        def write(conn: Conn) -> bool:
            try:
                return fn(conn, self._mine(conn, user_id, job_id))
            except sqlite3.IntegrityError as error:
                if "jobs." in str(error):  # the index `jobs_one_active`
                    raise AcquireError(
                        409, "ALREADY_ACTIVE", "This book already has a newer request."
                    ) from None
                raise

        if await self.db.run_write(write):
            self._revoke(job_id)
            self._wake.set()
            self._publish([(user_id, job_id)])
        return await self.get_job(user_id, job_id)

    def _insert(self, conn: Conn, job_id: str, user_id: int, now: int, state: str, message: str,
                **fields: Any) -> Row:  # fmt: skip
        values = {
            "id": job_id, "user_id": user_id, "state": "CANCELLED", "state_changed_at": now,
            "created_at": now, "updated_at": now, **fields,
        }  # fmt: skip
        conn.execute(
            f"INSERT INTO jobs ({', '.join(values)}) VALUES ({', '.join('?' * len(values))})",
            tuple(values.values()),
        )
        job = _get(conn, job_id)
        assert job is not None
        self._move(conn, job, state, message, now)
        return job

    def _work_id(self, conn: Conn, work_id: str) -> str:
        alias = conn.execute(
            "SELECT work_id FROM work_aliases WHERE alias_id = ?", (work_id,)
        ).fetchone()
        work_id = alias["work_id"] if alias else work_id
        if conn.execute("SELECT 1 FROM works WHERE id = ?", (work_id,)).fetchone() is None:
            raise AcquireError(404, "NOT_FOUND", "This book does not exist.")
        return work_id

    @staticmethod
    def _open_job(
        conn: Conn, user_id: int, work_id: str | None, item_id: int | None = None
    ) -> Row | None:
        """The active or waiting job for this book. The index allows only one for each work."""
        return conn.execute(
            f"SELECT * FROM jobs WHERE user_id = ? AND (work_id = ? OR replaces_item_id = ?) "
            f"AND (state IN {_ACTIVE} OR state = 'NEEDS_PICK') ORDER BY created_at DESC",
            (user_id, work_id, item_id),
        ).fetchone()

    async def create_job(
        self, user_id: int, work_id: str, mode: Literal["auto", "pick"] = "auto"
    ) -> tuple[dict[str, Any], bool]:
        """Return the job, and False when it existed. A repeat is the same request."""

        def write(conn: Conn) -> tuple[str, bool]:
            work = self._work_id(conn, work_id)
            if job := self._open_job(conn, user_id, work):
                return job["id"], False
            if item := self._live_item(conn, user_id, work):
                done = conn.execute(
                    "SELECT id FROM jobs WHERE library_item_id = ? ORDER BY created_at DESC",
                    (item["id"],),
                ).fetchone()
                if done and item["on_kobo"]:
                    return done["id"], False
                raise AcquireError(409, "ALREADY_IN_LIBRARY", "This book is already in your library.",
                                   details={"library_item_id": item["id"]})  # fmt: skip
            now, job_id = self.clock(), f"j_{uuid.uuid4().hex}"
            title = conn.execute("SELECT title FROM works WHERE id = ?", (work,)).fetchone()[0]
            self._stop_looking(conn, user_id, work)
            self._insert(conn, job_id, user_id, now, "QUEUED", "Waiting to start",
                         origin="request", work_id=work, mode=mode, title=title)  # fmt: skip
            return job_id, True

        job_id, created = await self.db.run_write(write)
        if created:
            self._wake.set()
            self._publish([(user_id, job_id)])
        return await self.get_job(user_id, job_id), created

    @staticmethod
    def _stop_looking(conn: Conn, user_id: int, work_id: str) -> None:
        conn.execute(
            "UPDATE jobs SET keep_looking_until = NULL WHERE user_id = ? AND work_id = ? "
            "AND state = 'FAILED'",
            (user_id, work_id),
        )

    async def pick(self, user_id: int, job_id: str, candidate_id: int) -> dict[str, Any]:
        def change(conn: Conn, job: Row) -> bool:
            candidate = conn.execute(
                "SELECT * FROM candidates WHERE id = ? AND job_id = ?", (candidate_id, job_id)
            ).fetchone()
            if candidate is None:
                raise AcquireError(404, "NOT_FOUND", "That copy is no longer available.")
            if job["candidate_id"] == candidate_id and job["state"] in ACTIVE:
                return False  # a double tap
            if candidate["rejected_reason"] is not None:
                raise AcquireError(409, "CANDIDATE_UNAVAILABLE", "That copy is no longer available.",
                                   details={"reason": candidate["rejected_reason"]})  # fmt: skip
            if job["state"] not in ("NEEDS_PICK", "FAILED", "QUEUED", "SEARCHING", "DOWNLOADING"):
                raise _wrong_state(job)
            # The user chose this copy, so never change to another one without asking.
            conn.execute(
                "UPDATE candidates SET failure = NULL, attempted_at = NULL WHERE id = ?",
                (candidate_id,),
            )
            self._book(job_id).unlink(missing_ok=True)
            self._move(conn, job, "QUEUED", "Waiting to start", self.clock(), mode="pick",
                       candidate_id=candidate_id, attempts=0, restarts=0, allow_mismatch=0)  # fmt: skip
            return True

        return await self._change(user_id, job_id, change)

    async def retry(self, user_id: int, job_id: str) -> dict[str, Any]:
        def change(conn: Conn, job: Row) -> bool:
            if job["state"] in ACTIVE:
                return False  # it is already trying
            if job["state"] not in ("FAILED", "NEEDS_PICK") or not self._can_retry(job):
                raise _wrong_state(job)
            now = self.clock()
            if job["reason_code"] in SERVER_PROBLEMS and self._book(job_id).is_file():
                self._move(conn, job, "QUEUED", "Trying again.", now, restarts=0)
            else:
                self._restart_search(conn, job, "Trying again.", now, forget_failures=True)
            return True

        return await self._change(user_id, job_id, change)

    async def use_anyway(self, user_id: int, job_id: str) -> dict[str, Any]:
        def change(conn: Conn, job: Row) -> bool:
            if job["allow_mismatch"] and job["state"] in ("CONVERTING", "READY_TO_SYNC"):
                return False
            if (
                job["state"] not in ("FAILED", "NEEDS_PICK")
                or job["reason_code"] != "WRONG_BOOK"
                or not self._book(job_id).is_file()
            ):
                raise _wrong_state(job)
            self._move(conn, job, "CONVERTING", "Checking the file", self.clock(),
                       allow_mismatch=1, restarts=0)  # fmt: skip
            return True

        return await self._change(user_id, job_id, change)

    async def cancel(self, user_id: int, job_id: str) -> dict[str, Any]:
        """Also removes a failed job from the Activity page."""

        def change(conn: Conn, job: Row) -> bool:
            if job["state"] == "CANCELLED":
                return False
            if job["state"] not in (*ACTIVE, "NEEDS_PICK", "FAILED"):
                raise _wrong_state(job)
            self._move(conn, job, "CANCELLED", "Cancelled", self.clock(), keep_looking_until=None)
            return True

        return await self._change(user_id, job_id, change)

    async def set_keep_looking(self, user_id: int, job_id: str, enabled: bool) -> dict[str, Any]:
        def write(conn: Conn) -> None:
            job, now = self._mine(conn, user_id, job_id), self.clock()
            has_target = job["work_id"] is not None or job["replaces_item_id"] is not None
            if enabled and (
                job["state"] not in (*ACTIVE, "NEEDS_PICK", "FAILED") or not has_target
            ):
                raise _wrong_state(job)
            until = now + self.limits.keep_looking if enabled else None
            conn.execute(
                "UPDATE jobs SET keep_looking_until = ?, updated_at = ? WHERE id = ?",
                (until, now, job_id),
            )

        await self.db.run_write(write)
        self._publish([(user_id, job_id)])
        return await self.get_job(user_id, job_id)

    # == Uploads, replacements, and the drop folder ============================================

    def _item(self, conn: Conn, user_id: int, item_id: int) -> Row:
        item = conn.execute(
            "SELECT * FROM library_items WHERE id = ? AND user_id = ? AND deleted_at IS NULL",
            (item_id, user_id),
        ).fetchone()
        if item is None:
            raise AcquireError(404, "NOT_FOUND", "This book is not in your library.")
        return item

    async def add_upload(
        self,
        user_id: int,
        path: Path,
        filename: str,
        *,
        work_id: str | None = None,
        replaces_item_id: int | None = None,
        origin: Literal["upload", "drop"] = "upload",
        job_id: str | None = None,
    ) -> dict[str, Any]:
        """Take ownership of `path` and start at `CONVERTING`.

        When this book already has an open or failed job, the file goes into that job. Its other
        copies then stay available if this file is not good.
        """

        def write(conn: Conn) -> str:
            now, work = self.clock(), work_id and self._work_id(conn, work_id)
            if replaces_item_id is not None:
                work = self._item(conn, user_id, replaces_item_id)["work_id"]
            target: Row | None = None
            if work or replaces_item_id is not None:
                newest = conn.execute(
                    "SELECT * FROM jobs WHERE user_id = ? AND (work_id = ? OR replaces_item_id = ?) "
                    "ORDER BY created_at DESC, id DESC",
                    (user_id, work, replaces_item_id),
                ).fetchone()
                target = self._open_job(conn, user_id, work, replaces_item_id)
                if target is None and newest and newest["state"] == "FAILED":
                    target = newest
            changes = {"candidate_id": None, "attempts": 0, "restarts": 0, "allow_mismatch": 0}
            if replaces_item_id is not None:
                changes["replaces_item_id"] = replaces_item_id
            new_id = target["id"] if target else job_id or f"j_{uuid.uuid4().hex}"
            if target:
                self._move(conn, target, "CONVERTING", "Checking your file", now, **changes)
            else:
                self._insert(conn, new_id, user_id, now, "CONVERTING", "Checking your file",
                             origin=origin, work_id=work or None,
                             title=title_from_filename(filename), **changes)  # fmt: skip
            self._folder(new_id).mkdir(parents=True, exist_ok=True)
            os.replace(path, self._book(new_id))
            return new_id

        try:
            job = await self.db.run_write(write)
        except BaseException:
            path.unlink(missing_ok=True)
            raise
        self._revoke(job)
        self._wake.set()
        self._publish([(user_id, job)])
        return await self.get_job(user_id, job)

    async def replace_by_search(
        self, user_id: int, item_id: int, mode: Literal["auto", "pick"] = "pick"
    ) -> dict[str, Any]:
        """Find another copy. The old file stays on the Kobo until the new one is ready."""

        def write(conn: Conn) -> tuple[str, bool]:
            item = self._item(conn, user_id, item_id)
            if job := self._open_job(conn, user_id, item["work_id"], item_id):
                return job["id"], False
            now, job_id = self.clock(), f"j_{uuid.uuid4().hex}"
            self._insert(conn, job_id, user_id, now, "QUEUED", "Waiting to start",
                         origin="request", work_id=item["work_id"], mode=mode,
                         title=item["title"], replaces_item_id=item_id)  # fmt: skip
            return job_id, True

        job_id, created = await self.db.run_write(write)
        if created:
            self._wake.set()
            self._publish([(user_id, job_id)])
        return await self.get_job(user_id, job_id)

    async def job_state(self, job_id: str) -> tuple[str, str | None] | None:
        """For the drop folder: the state and the reason."""
        row = await self.db.run_read(_get, job_id)
        return (row["state"], row["reason"]) if row else None

    async def first_user(self) -> int | None:
        """The owner of files from the drop folder."""
        row = await self.db.run_read(
            lambda conn: conn.execute("SELECT min(id) FROM users").fetchone()
        )
        return row[0]


# -- Helpers -----------------------------------------------------------------------------------


def _get(conn: Conn, job_id: str) -> Row | None:
    return conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()


def _save_result(conn: Conn, job: Row, result: ProviderResult) -> None:
    results = [
        result.as_json() if saved["name"] == result.name else saved
        for saved in json.loads(job["providers"])
    ]
    conn.execute("UPDATE jobs SET providers = ? WHERE id = ?", (json.dumps(results), job["id"]))


def _candidate(row: Row) -> Candidate:
    fields = ("provider", "provider_ref", "title", "author", "format", "size_bytes", "language",
              "source_label", "score")  # fmt: skip
    base = Candidate(**{name: row[name] for name in fields})
    return replace(base, warnings=json.loads(row["warnings"]), payload=json.loads(row["payload"]))


def _author_line(conn: Conn, work_id: str | None) -> str:
    rows = conn.execute(
        "SELECT a.name FROM work_authors wa JOIN authors a ON a.id = wa.author_id "
        "WHERE wa.work_id = ? ORDER BY wa.position",
        (work_id,),
    )
    return " & ".join(row["name"] for row in rows)


def _series(conn: Conn, work_id: str | None) -> tuple[str | None, float | None]:
    row = conn.execute(
        "SELECT s.name, ws.position FROM work_series ws JOIN series s ON s.id = ws.series_id "
        "WHERE ws.work_id = ? ORDER BY ws.confidence DESC",
        (work_id,),
    ).fetchone()
    return (row["name"], row["position"]) if row else (None, None)


def _warning(info: BookInfo, best_format: bool) -> str | None:
    notes = [*info.warnings, *([] if best_format else [NO_KEPUB_WARNING])]
    return ". ".join(dict.fromkeys(notes)) or None


def _file_reason(code: str, error: Exception) -> str:
    if code == "DRM":
        return "This copy is locked."
    if code == "BAD_FILE":
        return "The file was damaged or was not a book."
    return str(error)


def _wrong_state(job: Row) -> AcquireError:
    return AcquireError(409, "WRONG_STATE", "This book moved on. Refresh and try again.",
                        details={"state": job["state"]})  # fmt: skip


def _write_cursor(row: Row) -> str:
    return base64.urlsafe_b64encode(f"{row['created_at']}|{row['id']}".encode()).decode()


def _read_cursor(cursor: str | None) -> tuple[int, str] | None:
    if not cursor:
        return None
    try:
        at, _, job_id = base64.urlsafe_b64decode(cursor.encode()).decode().partition("|")
        return int(at), job_id
    except (ValueError, binascii.Error):
        raise AcquireError(400, "BAD_CURSOR", "The page cursor is not valid.") from None
