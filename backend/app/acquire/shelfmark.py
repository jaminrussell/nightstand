"""HTTP client for Shelfmark v1.9.1 (section 3.4).

The operator runs Shelfmark and chooses its sources. This module only talks to its API, and it
collects files over HTTP, never from a shared folder.
"""

from __future__ import annotations

import asyncio
import logging
import re
import shutil
import zipfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

from .base import (
    MAX_FILE_BYTES,
    MIN_FILE_BYTES,
    Candidate,
    FetchFailed,
    Health,
    ProgressFn,
    ProviderUnavailable,
    SearchResults,
    Setting,
    Wanted,
    download,
    parse_size,
    require_zip,
    resolve,
)
from .prowlarr import read_release_name

log = logging.getLogger(__name__)

POLL_SECONDS = 3.0
MISSING_SECONDS = 60.0
STATUS_FAILURES = 10
_TEXT = {
    "queued": "Waiting in Shelfmark",
    "resolving": "Finding the file",
    "locating": "Finding the file",
    "downloading": "Downloading from Shelfmark",
}


class ShelfmarkProvider:
    name = "shelfmark"
    label = "Shelfmark"

    def __init__(
        self,
        client: httpx.AsyncClient,
        url: Setting[str | None],
        api_key: Setting[str | None],
        *,
        languages: Setting[Sequence[str]] = ("en",),
        sources: Setting[Sequence[str]] = (),
        poll_seconds: float = POLL_SECONDS,
        missing_seconds: float = MISSING_SECONDS,
    ) -> None:
        self._client, self._url, self._key = client, url, api_key
        self._languages = languages
        self._sources = sources
        self._poll, self._missing = poll_seconds, missing_seconds
        self._background: set[asyncio.Task[None]] = set()

    @property
    def enabled(self) -> bool:
        return bool(resolve(self._url) and resolve(self._key))

    async def _call(
        self, method: str, path: str, *, timeout: float = 20.0, key: bool = True, **kwargs: Any
    ) -> httpx.Response:
        base = (resolve(self._url) or "").rstrip("/")
        headers = {"X-Api-Key": resolve(self._key) or ""} if key else {}
        try:
            response = await self._client.request(
                method, f"{base}{path}", headers=headers, timeout=timeout, **kwargs
            )
        except httpx.HTTPError as error:
            log.warning("Shelfmark %s: %s", path, type(error).__name__)
            raise ProviderUnavailable("Shelfmark did not respond.") from None
        if response.status_code in (401, 403):
            raise ProviderUnavailable("Shelfmark did not accept the API key.")
        return response

    async def health(self) -> Health:
        if not self.enabled:
            return Health(True, "Not set up.")
        try:
            response = await self._call("GET", "/api/health", key=False, timeout=5.0)
        except ProviderUnavailable as error:
            return Health(False, str(error))
        ok = response.status_code == 200
        return Health(ok, "" if ok else f"Shelfmark answered HTTP {response.status_code}.")

    # -- Search --

    async def _ebook_sources(self, timeout: float) -> list[str]:
        """Discover all enabled ebook sources in Shelfmark (e.g. libgen, irc, prowlarr)."""
        try:
            response = await self._call("GET", "/api/release-sources", timeout=min(5.0, timeout))
        except ProviderUnavailable:
            return []
        if response.status_code != 200:
            return []
        body = _json(response)
        if not isinstance(body, list):
            return []
        return [
            str(item["name"])
            for item in body
            if isinstance(item, dict)
            and item.get("enabled")
            and item.get("name")
            and "ebook" in (item.get("supported_content_types") or [])
        ]

    async def _search_one(
        self, wanted: Wanted, source: str | None, timeout: float
    ) -> tuple[list[Candidate], str | None, bool]:
        params = {
            "provider": "manual",
            "book_id": wanted.work_id,
            "title": wanted.search_title,
            "author": wanted.query_author or "",
            "languages": ",".join(resolve(self._languages)),
            "content_type": "ebook",
        }
        if source:
            params["source"] = source
        response = await self._call("GET", "/api/releases", params=params, timeout=timeout)
        body = _json(response)
        releases = body.get("releases") if isinstance(body, dict) else None
        found = [c for r in releases or [] if isinstance(r, dict) and (c := _candidate(r, wanted))]
        errors = _errors(body)
        ok = response.status_code == 200 and isinstance(releases, list) and (bool(found) or not errors)
        return found, errors, ok

    async def search(self, wanted: Wanted, deadline: float) -> list[Candidate]:
        left = max(1.0, deadline - asyncio.get_running_loop().time())
        configured = [s.strip().casefold() for s in resolve(self._sources) if s and s.strip()]
        if configured == ["auto"]:
            sources = await self._ebook_sources(left)
        else:
            sources = configured
        left = max(1.0, deadline - asyncio.get_running_loop().time())
        if len(sources) <= 1:
            # Single source (or default un-fanned mode): one call.
            only = sources[0] if len(sources) == 1 else None
            found, errors, ok = await self._search_one(wanted, only, left)
            if ok:
                return SearchResults(found, errors)
            if found:
                return SearchResults(found, errors or "Some Shelfmark sources did not respond.")
            raise ProviderUnavailable(errors or "Shelfmark's sources did not respond.")

        per_source = min(left, 35.0)
        tasks = [self._search_one(wanted, src, per_source) for src in sources]
        outcomes = await asyncio.gather(*tasks, return_exceptions=True)
        merged: list[Candidate] = []
        seen_refs: set[str] = set()
        error_parts: list[str] = []
        any_ok = False
        for outcome in outcomes:
            if isinstance(outcome, BaseException):
                if isinstance(outcome, ProviderUnavailable):
                    error_parts.append(str(outcome))
                continue
            found, err, ok = outcome
            any_ok = any_ok or ok
            if err:
                error_parts.append(err)
            for item in found:
                if item.provider_ref not in seen_refs:
                    seen_refs.add(item.provider_ref)
                    merged.append(item)
        joined_errors = "; ".join(dict.fromkeys(error_parts))[:300] or None
        if merged or any_ok:
            return SearchResults(merged, joined_errors)
        raise ProviderUnavailable(joined_errors or "Shelfmark's sources did not respond.")

    # -- Download --

    async def fetch(self, c: Candidate, dest: Path, progress: ProgressFn) -> Path:
        release = c.payload["release"]
        task_id = str(release["source_id"])
        queued = True  # even a lost answer can mean that the task was queued
        try:
            await self._queue(release)
            await self._wait(task_id, progress)
            await progress(text="Collecting the file")
            base = (resolve(self._url) or "").rstrip("/")
            packed = dest.with_name(dest.name + ".download")
            try:
                await download(
                    self._client,
                    f"{base}/api/localdownload",
                    packed,
                    progress,
                    label=self.label,
                    params={"id": task_id},
                    headers={"X-Api-Key": resolve(self._key) or ""},
                )
                queued = False
                await asyncio.to_thread(take_single_epub, packed, dest)
            finally:
                packed.unlink(missing_ok=True)
            return dest
        except BaseException:
            if queued:
                self._cancel_later(task_id)
            raise

    async def _queue(self, release: dict[str, Any]) -> None:
        response = await self._call("POST", "/api/releases/download", json=release)
        body = _json(response)
        if response.status_code >= 500:
            raise ProviderUnavailable("Shelfmark could not start the download.")
        if response.status_code >= 400 or not isinstance(body, dict):
            raise FetchFailed("BAD_FILE", "That copy is no longer available.")
        if body.get("status") != "queued":
            raise FetchFailed("DOWNLOAD_STALLED", "Shelfmark did not start the download.")

    async def _wait(self, task_id: str, progress: ProgressFn) -> None:
        loop = asyncio.get_running_loop()
        last_seen, failures = loop.time(), 0
        while True:
            try:
                response = await self._call("GET", "/api/status")
                body = _json(response) if response.status_code == 200 else None
                if not isinstance(body, dict):
                    raise ProviderUnavailable("Shelfmark did not respond.")
                failures = 0
            except ProviderUnavailable:
                failures += 1
                if failures >= STATUS_FAILURES:
                    raise
                await asyncio.sleep(self._poll)
                continue
            state, task = _find_task(body, task_id)
            if state is not None:
                last_seen = loop.time()
            elif loop.time() - last_seen >= self._missing:
                raise FetchFailed("DOWNLOAD_STALLED", "Shelfmark lost the download.")
            if state == "complete":
                return
            if state in ("error", "cancelled"):
                log.info("Shelfmark task ended as %s", state)
                raise FetchFailed("DOWNLOAD_STALLED", "Shelfmark could not download this copy.")
            if state is not None:
                message = task.get("status_message")
                text = str(message)[:200] if message else _TEXT.get(state)
                await progress(fraction=_fraction(task.get("progress")), text=text)
            await asyncio.sleep(self._poll)

    def _cancel_later(self, task_id: str) -> None:
        """Tell Shelfmark in the background. The job must not wait for it."""

        async def cancel() -> None:
            try:
                await self._call(
                    "DELETE", f"/api/download/{quote(task_id, safe='')}/cancel", timeout=5.0
                )
            except Exception as error:  # noqa: BLE001 - logged, and never fatal
                log.info("Shelfmark cancel failed: %s", type(error).__name__)

        task = asyncio.create_task(cancel())
        self._background.add(task)
        task.add_done_callback(self._background.discard)


def _json(response: httpx.Response) -> Any:
    try:
        return response.json()
    except ValueError:
        return None


def _errors(body: Any) -> str | None:
    """Join `errors[]`, or `error`, into one short line."""
    if not isinstance(body, dict):
        return None
    raw = body.get("errors") or ([body["error"]] if body.get("error") else [])
    items = raw if isinstance(raw, list) else [raw]
    texts = [str(e.get("message") or e.get("error") or e) if isinstance(e, dict) else str(e)
             for e in items]  # fmt: skip
    return "; ".join(t for t in texts if t)[:300] or None


def _first(*values: Any) -> Any:
    return next((v for v in values if v not in (None, "", [])), None)


_TITLE_FORMAT = re.compile(
    r"\b(kepub|epub|mobi|azw3?|pdf|cbz|cbr|djvu|fb2|lit|m4b|mp3|aax|flac)\b", re.IGNORECASE
)
_SOURCE_LABELS = {
    "libgen": "LibGen",
    "irc": "IRC #ebooks",
    "prowlarr": "Prowlarr",
    "direct_download": "Direct",
}
_EBOOK_GUESS_MAX = 30 * 1024 * 1024


def _infer_format(raw: Any, title: str, *, source: str = "", size_bytes: int | None = None) -> str:
    if raw not in (None, ""):
        return str(raw)
    match = _TITLE_FORMAT.search(title)
    if match:
        return match.group(1).lower()
    if source == "prowlarr" and size_bytes is not None and MIN_FILE_BYTES <= size_bytes <= _EBOOK_GUESS_MAX:
        return "epub"
    return "unknown"


def _candidate(release: dict[str, Any], wanted: Wanted | None = None) -> Candidate | None:
    source, ref = str(release.get("source") or ""), release.get("source_id")
    raw_title = release.get("title")
    if not ref or not raw_title:
        return None
    title_text = str(raw_title)
    extra = release.get("extra") if isinstance(release.get("extra"), dict) else {}
    author = _first(release.get("author"), release.get("authors"), extra.get("author"))
    if isinstance(author, list):
        author = " & ".join(str(a) for a in author)
    clean_title = title_text
    if not author and source == "prowlarr" and wanted is not None:
        clean_title, author = read_release_name(title_text, wanted)
    kind = str(release.get("content_type") or "")
    size_bytes = parse_size(_first(release.get("size_bytes"), release.get("size")))
    form = _infer_format(
        _first(release.get("format"), extra.get("format")),
        title_text,
        source=source,
        size_bytes=size_bytes,
    )
    categories = _first(release.get("categories"), extra.get("categories")) or []
    return Candidate(
        provider="shelfmark",
        provider_ref=f"{source}:{ref}",
        title=clean_title,
        author=str(author) if author else None,
        format=form,
        size_bytes=size_bytes,
        language=_first(release.get("language"), extra.get("language")),
        source_label=_SOURCE_LABELS.get(source, "Shelfmark"),
        payload={"release": release},  # sent back unchanged
        categories=tuple(c for c in categories if isinstance(c, int)),
        duration_seconds=_number(_first(release.get("duration"), extra.get("duration"))),
        release_name="audiobook" if "audio" in kind.casefold() else title_text,
    )


def _number(value: Any) -> float | None:
    """A duration in any form means audio, so text such as "9h 12m" also counts."""
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return 1.0


def _fraction(value: Any) -> float | None:
    """Shelfmark reports 0 to 100."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return max(0.0, min(1.0, value / 100))


def _find_task(body: dict[str, Any], task_id: str) -> tuple[str | None, dict[str, Any]]:
    for state, tasks in body.items():
        if isinstance(tasks, dict) and task_id in tasks:
            task = tasks[task_id]
            return str(state).casefold(), task if isinstance(task, dict) else {}
    return None, {}


def take_single_epub(packed: Path, dest: Path) -> None:
    """Shelfmark answers with the EPUB itself, or with a ZIP when the download made many files."""
    require_zip(packed, "Shelfmark")
    try:
        with zipfile.ZipFile(packed) as archive:
            entries = [e for e in archive.infolist() if not e.is_dir()]
            names = {e.filename for e in entries}
            if "META-INF/container.xml" in names or "mimetype" in names:
                shutil.copyfile(packed, dest)
                return
            books = [e for e in entries if e.filename.casefold().endswith(".epub")]
            if len(books) != 1:
                count = "no EPUB" if not books else f"{len(books)} books"
                raise FetchFailed("BAD_FILE", f"The download contained {count}, not one book.")
            if books[0].file_size > MAX_FILE_BYTES:
                raise FetchFailed("BAD_FILE", "The file is too large.")
            with archive.open(books[0]) as source, dest.open("wb") as out:
                # `file_size` comes from the archive and can be false, so count again.
                left = MAX_FILE_BYTES + 1
                while left > 0 and (chunk := source.read(min(1 << 20, left))):
                    out.write(chunk)
                    left -= len(chunk)
            if left <= 0:
                raise FetchFailed("BAD_FILE", "The file is too large.")
    except FetchFailed:
        dest.unlink(missing_ok=True)
        raise
    except (zipfile.BadZipFile, NotImplementedError, RuntimeError, EOFError, ValueError):
        dest.unlink(missing_ok=True)
        raise FetchFailed("BAD_FILE", "The download was damaged.") from None
