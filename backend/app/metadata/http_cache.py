"""SQLite access helper and the shared HTTP client for metadata providers.

`CachedHttp` gives every provider the same guarantees: stale-while-revalidate over the
`http_cache` table, one in-flight call per request, a token bucket, and a circuit breaker.
"""

from __future__ import annotations

import asyncio
import contextlib
import email.utils
import hashlib
import json
import logging
import sqlite3
import threading
import time
from collections.abc import Awaitable, Callable, Coroutine, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TypeVar

import httpx

log = logging.getLogger(__name__)
T = TypeVar("T")

HOUR = 3_600.0
DAY = 86_400.0

USER_AGENT = "Nightstand/0.1"

ConnectionFactory = Callable[[], sqlite3.Connection]


@dataclass(frozen=True)
class Options:
    country: str = "CA"
    languages: tuple[str, ...] = ("en",)
    contact_email: str | None = None
    google_books_key: str | None = None
    hardcover_token: str | None = None


# Read on every call, because an admin can change these settings at run time.
OptionsSource = Callable[[], Options]


class ProviderUnavailable(Exception):
    """The source did not answer. This is not the same as "no results"."""

    def __init__(self, provider: str, message: str):
        super().__init__(f"{provider}: {message}")
        self.provider = provider


# --------------------------------------------------------------------------- database


class Database:
    """Opens one short-lived connection per operation, from a path or a connection factory.

    A factory must return a **new** connection each time, because this class closes it.
    """

    def __init__(self, source: str | Path | ConnectionFactory):
        self._factory = source if callable(source) else None
        self._path = None if callable(source) else str(source)
        self._wal, self._wal_lock = False, threading.Lock()

    def _open(self) -> sqlite3.Connection:
        if self._factory is not None:
            conn = self._factory()
        else:
            conn = sqlite3.connect(self._path, timeout=5.0)
            # The change to WAL is permanent and needs the file alone, so do it once.
            with self._wal_lock:
                if not self._wal:
                    conn.execute("PRAGMA journal_mode=WAL")
                    self._wal = True
            conn.execute("PRAGMA synchronous=NORMAL")
        conn.row_factory = sqlite3.Row
        conn.isolation_level = None  # transactions are explicit, see write()
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    @contextlib.contextmanager
    def read(self) -> Iterator[sqlite3.Connection]:
        conn = self._open()
        try:
            yield conn
        finally:
            conn.close()

    @contextlib.contextmanager
    def write(self) -> Iterator[sqlite3.Connection]:
        conn = self._open()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")
        finally:
            conn.close()

    async def run_read(self, fn: Callable[..., T], *args: Any) -> T:
        def work() -> T:
            with self.read() as conn:
                return fn(conn, *args)

        return await asyncio.to_thread(work)

    async def run_write(self, fn: Callable[..., T], *args: Any) -> T:
        def work() -> T:
            with self.write() as conn:
                return fn(conn, *args)

        return await asyncio.to_thread(work)


def open_database(source: Any) -> Any:
    """Use `app.db.Database` (or anything with the same methods) as it is."""
    return source if hasattr(source, "run_write") else Database(source)


# --------------------------------------------------------------------------- background tasks


class TaskGroup:
    """Keeps a reference to background tasks, logs their failures, and cancels them on close."""

    def __init__(self) -> None:
        self._tasks: set[asyncio.Task[Any]] = set()

    def spawn(self, coro: Coroutine[Any, Any, T], name: str | None = None) -> asyncio.Task[T]:
        task = asyncio.create_task(coro, name=name)
        self._tasks.add(task)
        task.add_done_callback(self._done)
        return task

    def _done(self, task: asyncio.Task[Any]) -> None:
        self._tasks.discard(task)
        if task.cancelled():
            return
        error = task.exception()
        if isinstance(error, ProviderUnavailable):
            log.info("background task %s: %s", task.get_name(), error)
        elif error is not None:
            log.error("background task %s failed", task.get_name(), exc_info=error)

    async def join(self) -> None:
        """Wait until all current and newly added tasks are done."""
        while self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)

    async def close(self) -> None:
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


# --------------------------------------------------------------------------- limits


class TokenBucket:
    """A FIFO rate limiter. At most `capacity + rate * t` calls start in any period `t`.

    Background callers leave `reserve` tokens free, so a shelf refresh cannot make a search wait.
    """

    def __init__(
        self,
        rate: float,
        capacity: float,
        reserve: float = 0.0,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ):
        if rate <= 0 or capacity < 1 or reserve > capacity - 1:
            raise ValueError("rate must be positive and capacity must hold reserve + 1 token")
        self.rate, self.capacity, self.reserve = rate, capacity, reserve
        self._clock, self._sleep = clock, sleep
        self._tokens, self._at = capacity, clock()
        self._foreground, self._background = asyncio.Lock(), asyncio.Lock()

    def _refill(self) -> None:
        now = self._clock()
        self._tokens = min(self.capacity, self._tokens + (now - self._at) * self.rate)
        self._at = now

    async def acquire(self, *, background: bool = False) -> None:
        need = 1.0 + (self.reserve if background else 0.0)
        async with self._background if background else self._foreground:
            while True:
                self._refill()
                if self._tokens >= need - 1e-9:
                    self._tokens -= 1.0
                    return
                await self._sleep((need - self._tokens) / self.rate)


class CircuitBreaker:
    """Opens after `threshold` failures in a row. After the cooldown, one trial call is allowed."""

    def __init__(
        self,
        threshold: int = 5,
        cooldown: float = 300.0,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.threshold, self.cooldown, self._clock = threshold, cooldown, clock
        self.failures = 0
        self._blocked_until = 0.0
        self._trial = False

    @property
    def is_open(self) -> bool:
        return self._clock() < self._blocked_until

    def allow(self) -> bool:
        if self.is_open:
            return False
        if self.failures >= self.threshold:
            if self._trial:
                return False
            self._trial = True
        return True

    def success(self) -> None:
        self.failures, self._trial = 0, False

    def failure(self, retry_after: float | None = None) -> None:
        self.failures += 1
        self._trial = False
        now = self._clock()
        if self.failures >= self.threshold:
            self._blocked_until = max(self._blocked_until, now + self.cooldown)
        if retry_after:
            self._blocked_until = max(self._blocked_until, now + retry_after)

    def abandon(self) -> None:
        """The call ended with no verdict (it was cancelled), so let another trial run."""
        self._trial = False


def parse_retry_after(value: str | None, now: float) -> float | None:
    """Seconds to wait, from delta-seconds or an HTTP date. Limited to one day."""
    if not value:
        return None
    try:
        seconds = float(value)
    except ValueError:
        try:
            seconds = email.utils.parsedate_to_datetime(value).timestamp() - now
        except (TypeError, ValueError):
            return None
    return min(seconds, DAY) if seconds > 0 else None


# --------------------------------------------------------------------------- client


@dataclass(frozen=True)
class CachePolicy:
    fresh: float
    stale: float


SEARCH = CachePolicy(24 * HOUR, 30 * DAY)
DETAIL = CachePolicy(7 * DAY, 180 * DAY)
SHELF = CachePolicy(6 * HOUR, 30 * DAY)
NOT_FOUND_SECONDS = 6 * HOUR


@dataclass
class ProviderLimits:
    bucket: TokenBucket
    breaker: CircuitBreaker = field(default_factory=CircuitBreaker)


@dataclass(frozen=True)
class Cached:
    status: int
    body: bytes
    fetched_at: float
    stale: bool = False

    @property
    def found(self) -> bool:
        return self.status == 200

    def json(self) -> Any:
        return json.loads(self.body) if self.found else None


@dataclass(frozen=True)
class _Request:
    provider: str
    method: str
    url: str
    params: tuple[tuple[str, str], ...]
    payload: Any
    headers: tuple[tuple[str, str], ...]
    policy: CachePolicy
    kind: str
    require: tuple[str, ...]
    background: bool

    @property
    def key(self) -> str:
        # Headers are left out on purpose: they can hold credentials and do not change the answer.
        raw = json.dumps(
            [self.provider, self.method, self.url, sorted(self.params), self.payload],
            sort_keys=True,
        )
        return hashlib.sha256(raw.encode()).hexdigest()


class CachedHttp:
    def __init__(
        self,
        db: Database,
        client: httpx.AsyncClient,
        limits: dict[str, ProviderLimits],
        *,
        clock: Callable[[], float] = time.time,
        tasks: TaskGroup | None = None,
        total_timeout: float = 6.0,
        connect_timeout: float = 2.0,
    ):
        self._db, self._client, self.limits, self._clock = db, client, limits, clock
        self.tasks = tasks or TaskGroup()
        self._total = total_timeout
        self._timeout = httpx.Timeout(total_timeout, connect=connect_timeout)
        self._inflight: dict[str, asyncio.Task[Cached]] = {}

    async def get(
        self,
        provider: str,
        url: str,
        params: dict[str, Any] | None = None,
        *,
        policy: CachePolicy,
        headers: dict[str, str] | None = None,
        payload: Any = None,
        kind: str = "json",
        require: tuple[str, ...] = (),
        background: bool = False,
    ) -> Cached:
        """Return a cached or live response. `payload` makes it a POST (used for GraphQL).

        `require` names top-level keys; an answer with none of them is an error message.
        Raises `ProviderUnavailable` only when there is no usable cached copy.
        """
        request = _Request(
            provider,
            "POST" if payload is not None else "GET",
            url,
            tuple((k, str(v)) for k, v in (params or {}).items() if v is not None),
            payload,
            tuple((headers or {}).items()),
            policy,
            kind,
            require,
            background,
        )
        key = request.key
        row = await self._db.run_read(
            lambda c: c.execute(
                "SELECT status, body, fetched_at, fresh_until, stale_until"
                " FROM http_cache WHERE key=?",
                (key,),
            ).fetchone()
        )
        now_ms = self._clock() * 1000
        if row is not None and now_ms < row["stale_until"]:
            stale = now_ms >= row["fresh_until"]
            if stale:
                self._start(key, request)
            return Cached(row["status"], row["body"] or b"", row["fetched_at"] / 1000, stale)
        # shield: a caller that gives up must not stop the call for the others or for the cache.
        return await asyncio.shield(self._start(key, request))

    def _start(self, key: str, request: _Request) -> asyncio.Task[Cached]:
        task = self._inflight.get(key)
        if task is None:
            task = self.tasks.spawn(self._fetch(key, request), name=f"fetch:{request.provider}")
            self._inflight[key] = task
            task.add_done_callback(lambda _: self._inflight.pop(key, None))
        return task

    async def _fetch(self, key: str, request: _Request) -> Cached:
        provider = request.provider
        limits = self.limits[provider]
        if limits.breaker.is_open:
            raise ProviderUnavailable(provider, "paused after repeated failures")
        await limits.bucket.acquire(background=request.background)
        if not limits.breaker.allow():
            raise ProviderUnavailable(provider, "paused after repeated failures")
        try:
            async with asyncio.timeout(self._total):
                response = await self._client.request(
                    request.method,
                    request.url,
                    params=dict(request.params) or None,
                    json=request.payload,
                    headers=dict(request.headers) or None,
                    timeout=self._timeout,
                    follow_redirects=request.method == "GET",
                )
        except (httpx.HTTPError, TimeoutError) as error:
            limits.breaker.failure()
            raise ProviderUnavailable(provider, type(error).__name__) from error
        except BaseException:
            limits.breaker.abandon()
            raise

        status = response.status_code
        if status == 404:
            limits.breaker.success()
            return await self._save(key, provider, 404, b"", NOT_FOUND_SECONDS, NOT_FOUND_SECONDS)
        if status != 200:
            # A plain 4xx is our bad request, not an outage. 401/403/408/429 and 5xx are outages.
            if status >= 500 or status in (401, 403, 408, 429):
                wait = parse_retry_after(response.headers.get("retry-after"), self._clock())
                limits.breaker.failure(wait)
            else:
                limits.breaker.success()
            raise ProviderUnavailable(provider, f"HTTP {status}")

        problem = _content_problem(response.content, request.kind, request.require)
        if problem:
            limits.breaker.failure()
            raise ProviderUnavailable(provider, problem)
        limits.breaker.success()
        policy = request.policy
        return await self._save(key, provider, 200, response.content, policy.fresh, policy.stale)

    async def _save(
        self, key: str, provider: str, status: int, body: bytes, fresh: float, stale: float
    ) -> Cached:
        now = self._clock()
        values = (key, provider, status, body, *(int(t * 1000) for t in (now, now + fresh)))
        values += (int((now + max(stale, fresh)) * 1000),)
        try:
            await self._db.run_write(
                lambda c: c.execute(
                    "INSERT OR REPLACE INTO http_cache"
                    " (key, provider, status, body, fetched_at, fresh_until, stale_until)"
                    " VALUES (?,?,?,?,?,?,?)",
                    values,
                )
            )
        except sqlite3.OperationalError:
            log.warning("could not save the %s response in the cache", provider, exc_info=True)
        return Cached(status, body, now)

    async def purge(self) -> None:
        """Delete entries that are too old to serve."""
        now = int(self._clock() * 1000)
        await self._db.run_write(
            lambda c: c.execute("DELETE FROM http_cache WHERE stale_until<?", (now,))
        )


def _content_problem(body: bytes, kind: str, require: tuple[str, ...]) -> str | None:
    """Check the content, because an error page can arrive with HTTP 200."""
    if kind == "json":
        try:
            data = json.loads(body)
        except ValueError:
            return "the answer was not JSON"
        if isinstance(data, dict) and data.get("errors") and not data.get("data"):
            return "the answer was an error"
        if require and not (isinstance(data, dict) and any(key in data for key in require)):
            return "the answer did not have the expected data"
    elif kind == "xml" and not body.lstrip().startswith(b"<?xml"):
        return "the answer was not XML"
    return None
