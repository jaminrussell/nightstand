"""Types, interfaces, and bounded I/O helpers that every acquisition module shares."""

from __future__ import annotations

import asyncio
import errno
import logging
import re
import sqlite3
from collections.abc import Awaitable, Callable, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal, Protocol, runtime_checkable
from urllib.parse import urljoin, urlsplit

import httpx

log = logging.getLogger(__name__)

# httpx writes each URL at INFO level, and a TorBox download URL contains the API key.
logging.getLogger("httpx").setLevel(logging.WARNING)

MIN_FILE_BYTES = 20 * 1024
MAX_FILE_BYTES = 200 * 1024 * 1024
CANCEL_GRACE_SECONDS = 1.0

# -- Errors ------------------------------------------------------------------------------------


class ProviderUnavailable(Exception):
    """The source is down or refused us. This is NOT "no copies found".

    The message can reach the user, so it never holds a URL, a key, or a stack trace.
    """


class FetchFailed(Exception):
    """One candidate could not be downloaded. The next candidate can still work."""

    def __init__(self, code: Literal["BAD_FILE", "DOWNLOAD_STALLED"], message: str) -> None:
        super().__init__(message)
        self.code, self.message = code, message


class ArtifactError(Exception):
    """The validator refuses a file. `code` is `BAD_FILE`, `DRM`, or `WRONG_BOOK`.

    The service reads only `code` and the message, so another exception class with the same
    `code` attribute works too.
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code, self.message = code, message


class AcquireError(Exception):
    """A request that cannot be done. It has the fields of the API error shape (section 6.1)."""

    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        *,
        retryable: bool = False,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status, self.code, self.message = status, code, message
        self.retryable, self.details = retryable, details or {}


def is_disk_full(error: BaseException) -> bool:
    if isinstance(error, OSError):
        return error.errno in (errno.ENOSPC, errno.EDQUOT)
    return isinstance(error, sqlite3.OperationalError) and "disk is full" in str(error)


# -- Search types ------------------------------------------------------------------------------


@dataclass(frozen=True)
class Wanted:
    """The book that we look for. `query_*` hold the words of one search variant."""

    work_id: str
    title: str
    author: str | None = None  # all authors, joined with " & "
    subtitle: str | None = None
    language: str | None = None
    series_name: str | None = None
    query_title: str | None = None
    query_author: str | None = None

    @property
    def search_title(self) -> str:
        return self.query_title or self.title

    def variants(self) -> list[Wanted]:
        """The full title, then without the subtitle, then the title only (section 3.3)."""
        author = re.split(r"\s+&\s+", self.author)[0] if self.author else None
        full = f"{self.title}: {self.subtitle}" if self.subtitle else self.title
        head = re.split(r":\s|\s[-–—]\s|\s*[(\[]", self.title, maxsplit=1)[0].strip() or self.title
        queries = dict.fromkeys([(full, author), (head, author), (head, None)])
        return [replace(self, query_title=t, query_author=a) for t, a in queries]


@dataclass(frozen=True)
class Candidate:
    provider: str
    provider_ref: str  # opaque, unique within the provider
    title: str
    author: str | None
    format: str  # as reported; after the gates it is "epub" or "kepub"
    size_bytes: int | None
    language: str | None
    source_label: str
    score: int = 0
    warnings: list[str] = field(default_factory=list)
    payload: dict[str, Any] = field(default_factory=dict)  # stays on the server
    # Only for the gates.
    categories: tuple[int, ...] = ()
    duration_seconds: float | None = None
    release_name: str | None = None


class SearchResults(list[Candidate]):
    """A plain list of candidates, plus an optional note such as "1 of 3 sources failed"."""

    def __init__(self, items: Sequence[Candidate] = (), message: str | None = None) -> None:
        super().__init__(items)
        self.message = message


@dataclass(frozen=True)
class ProviderResult:
    """What one source answered. Saved on the job as `Job.providers`."""

    name: str
    result: Literal["pending", "ok", "empty", "unavailable"]
    message: str | None = None

    def as_json(self) -> dict[str, str | None]:
        return {"name": self.name, "result": self.result, "message": self.message}


@dataclass(frozen=True)
class Health:
    ok: bool
    message: str = ""


class ProgressFn(Protocol):
    async def __call__(
        self,
        done: int | None = None,
        total: int | None = None,
        *,
        fraction: float | None = None,
        text: str | None = None,
    ) -> None: ...


@runtime_checkable
class AcquisitionProvider(Protocol):
    name: str  # stable key
    label: str  # for people

    @property
    def enabled(self) -> bool: ...
    async def health(self) -> Health: ...
    async def search(self, wanted: Wanted, deadline: float) -> list[Candidate]:
        """`deadline` is an absolute `asyncio` loop time."""
        ...

    async def fetch(self, c: Candidate, dest: Path, progress: ProgressFn) -> Path:
        """Write the file to `dest`, or to a new file in the same folder, and return its path."""
        ...


# -- Interfaces that other packages implement --------------------------------------------------


class Database(Protocol):
    """The part of `app.db.Database` that this package uses."""

    def read(self) -> AbstractContextManager[sqlite3.Connection]: ...
    async def run_read[T](self, fn: Callable[..., T], *args: Any, **kwargs: Any) -> T: ...
    async def run_write[T](self, fn: Callable[..., T], *args: Any, **kwargs: Any) -> T: ...


class EventPublisher(Protocol):
    """`app.events.EventBus` already has these two methods."""

    def publish_job(self, user_id: int, job_id: str) -> None: ...
    def publish_library(self, user_id: int, item_id: int) -> None: ...


class BookInfo(Protocol):
    """What this package reads from a checked EPUB. `app.artifacts.validate.BookInfo` fits."""

    title: str
    fixed_layout: bool
    is_kepub: bool
    warnings: list[str]  # for example "This may be a sample"

    @property
    def author(self) -> str: ...


class StoredArtifact(Protocol):
    """One file in the store. `app.artifacts.store.StoredFile` fits."""

    @property
    def sha256(self) -> str: ...


@dataclass(frozen=True)
class Imported:
    """A checked and stored book, with the same fields as `app.artifacts.store.ImportedBook`."""

    info: BookInfo
    original: StoredArtifact
    kobo: StoredArtifact  # the same as `original` when there is no KEPUB
    warning: str | None = None
    cover_path: str | None = None


class ArtifactPipeline(Protocol):
    """Validator, converter, store, and library writer.

    The steps are separate, so that a validated EPUB is never lost when the conversion hangs.
    """

    async def validate(self, path: Path) -> BookInfo:
        """Section 3.5, steps 1 to 5 and 7. It can repair `path`, which is a private copy.

        For a bad file, raise an error with a `code`: `BAD_FILE` or `DRM`.
        """
        ...

    async def put(
        self,
        path: Path,
        format: Literal["epub", "kepub"],
        *,
        fixed_layout: bool = False,
        converter: str | None = None,
    ) -> StoredArtifact:
        """Copy the file into the content-addressed store. Leave `path` in place."""
        ...

    async def convert(self, source: Path, dest: Path) -> str:
        """Write a KEPUB to `dest` and return the tool version. Raise on any failure."""
        ...

    async def save_cover(self, info: BookInfo) -> str | None:
        """Save the cover from inside the file and return its path."""
        ...

    def commit(
        self,
        conn: sqlite3.Connection,
        user_id: int,
        imported: Imported,
        *,
        work_id: str | None = None,
        replaces_item_id: int | None = None,
        title: str | None = None,
        author: str | None = None,
        description: str | None = None,
        published: str | None = None,
        series_name: str | None = None,
        series_position: float | None = None,
    ) -> int:
        """Save the artifacts and the library item in the caller's transaction.

        For a book that is already in the library: new bytes, `file_generation + 1`, and a new
        `kobo_uuid`. Return the item ID.
        """
        ...


# -- Runtime values ----------------------------------------------------------------------------

type Setting[T] = T | Callable[[], T]


def resolve[T](value: Setting[T]) -> T:
    """An admin can change a setting at run time, so providers read it for each call."""
    return value() if callable(value) else value


# -- Bounded waiting ---------------------------------------------------------------------------

_abandoned: set[asyncio.Task[Any]] = set()


def _forget(task: asyncio.Task[Any]) -> None:
    _abandoned.discard(task)
    if not task.cancelled():
        task.exception()  # mark it as retrieved


def abandon(task: asyncio.Task[Any]) -> None:
    """Cancel a task and never wait for it. Keep a reference until it ends."""
    _abandoned.add(task)
    task.add_done_callback(_forget)
    task.cancel()


async def bounded[T](awaitable: Awaitable[T], until: float | Callable[[], float]) -> T:
    """Wait until a loop time, then raise `TimeoutError`.

    `asyncio.timeout` waits for the cancelled code to finish. Code that swallows
    `CancelledError` would then hang the job, so this function gives up on it instead.
    `until` can be a function, because progress moves the limit of a download.
    """
    loop = asyncio.get_running_loop()
    task: asyncio.Task[T] = asyncio.ensure_future(awaitable)  # type: ignore[assignment]
    try:
        while not task.done():
            left = (until() if callable(until) else until) - loop.time()
            if left <= 0:
                task.cancel()
                await asyncio.wait({task}, timeout=CANCEL_GRACE_SECONDS)
                raise TimeoutError
            await asyncio.wait({task}, timeout=left)
    finally:
        if not task.done():
            abandon(task)
        elif not task.cancelled():
            task.exception()
    if task.cancelled():  # by itself; it must not look like a cancellation of the caller
        raise RuntimeError("the operation cancelled itself")
    return task.result()


# -- Downloads ---------------------------------------------------------------------------------


def _host_allowed(url: str, hosts: Sequence[str] | None) -> bool:
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return False
    if hosts is None:
        return True
    return parts.scheme == "https" and any(
        parts.hostname == host or parts.hostname.endswith(f".{host}") for host in hosts
    )


async def download(
    client: httpx.AsyncClient,
    url: str,
    dest: Path,
    progress: ProgressFn,
    *,
    label: str,
    params: dict[str, str] | None = None,
    headers: dict[str, str] | None = None,
    auth: httpx.Auth | tuple[str, str] | None = None,
    allowed_hosts: Sequence[str] | None = None,
    max_bytes: int = MAX_FILE_BYTES,
) -> Path:
    """Stream one file to disk and check its length and first bytes.

    Credentials go only to the host of the first URL. With `allowed_hosts`, every redirect must
    stay on HTTPS and on one of those hosts.
    """
    first_host = urlsplit(url).netloc
    try:
        for _ in range(6):
            if not _host_allowed(url, allowed_hosts):
                raise FetchFailed("BAD_FILE", f"{label} sent us to an unexpected address.")
            own = urlsplit(url).netloc == first_host
            async with client.stream(
                "GET",
                url,
                params=params,
                headers=headers if own else None,
                auth=auth if own else None,
                follow_redirects=False,
            ) as response:
                if response.is_redirect:
                    url, params = urljoin(url, response.headers.get("location", "")), None
                    continue
                _check_status(response.status_code, label)
                await _save(response, dest, progress, max_bytes)
            require_zip(dest, label)
            return dest
        raise FetchFailed("BAD_FILE", f"{label} redirected too many times.")
    except httpx.HTTPError as error:
        dest.unlink(missing_ok=True)
        log.warning("%s: download failed: %s", label, type(error).__name__)
        raise ProviderUnavailable(f"{label} stopped responding.") from None
    except BaseException:
        dest.unlink(missing_ok=True)
        raise


def _check_status(status: int, label: str) -> None:
    if status == 200:
        return
    if status in (404, 410):
        raise FetchFailed("BAD_FILE", "That copy is no longer available.")
    raise ProviderUnavailable(f"{label} refused the download (HTTP {status}).")


async def _save(response: httpx.Response, dest: Path, progress: ProgressFn, max_bytes: int) -> None:
    length = response.headers.get("content-length", "")
    # With a content encoding, the length counts the encoded bytes, not the ones we write.
    encoded = response.headers.get("content-encoding", "identity") != "identity"
    total = int(length) if length.isdigit() and not encoded else None
    if total is not None and total > max_bytes:
        raise FetchFailed("BAD_FILE", "The file is too large.")
    done = 0
    with dest.open("wb") as out:
        async for chunk in response.aiter_bytes(64 * 1024):
            done += len(chunk)
            if done > max_bytes:
                raise FetchFailed("BAD_FILE", "The file is too large.")
            out.write(chunk)
            await progress(done, total)
    if total is not None and done != total:
        raise FetchFailed("DOWNLOAD_STALLED", "The download stopped before it finished.")


def require_zip(path: Path, label: str) -> None:
    """A source can return an HTML page with status 200. Check the content (rule 6)."""
    with path.open("rb") as file:
        head = file.read(512)
    if head.startswith(b"PK\x03\x04"):
        return
    if head.lstrip()[:1] == b"<":
        raise FetchFailed("BAD_FILE", f"{label} returned a web page instead of a book.")
    raise FetchFailed("BAD_FILE", "The file is not an EPUB.")


_SIZE = re.compile(r"([\d.,]+)\s*([kmg]?)i?b", re.IGNORECASE)


def parse_size(value: Any) -> int | None:
    """An integer, or text such as "2.4 MB"."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int | float):
        return int(value) if value > 0 else None
    text = str(value).strip()
    if text.isdigit():
        return int(text) or None
    match = _SIZE.search(text)
    if not match:
        return None
    try:
        number = float(match[1].replace(",", "."))
    except ValueError:
        return None
    return int(number * 1024 ** " kmg".index(match[2].lower() or " ")) or None
