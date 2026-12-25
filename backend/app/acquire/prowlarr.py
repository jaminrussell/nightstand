"""Optional direct adapter: Prowlarr search plus TorBox downloads.

Shelfmark already includes both, so use this only when that route is not reliable. The gates run
on the release name, and then again on the file list of the torrent.
"""

from __future__ import annotations

import asyncio
import logging
import re
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlsplit

import httpx
from rapidfuzz import fuzz

from app.metadata.fusion import title_key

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
    resolve,
)
from .scoring import author_similarity, marked_language

log = logging.getLogger(__name__)

TORBOX = "https://api.torbox.app/v1/api"
EBOOKS = 7020
POLL_SECONDS = 3.0
STATUS_FAILURES = 10
MAX_TORRENT_BYTES = 10 * 1024 * 1024
AUDIO_SUFFIXES = {".mp3", ".m4b", ".m4a", ".aax", ".aac", ".flac", ".ogg", ".opus", ".wav"}
_FORMATS = re.compile(
    r"\b(kepub|epub|mobi|azw3?|pdf|cbz|cbr|djvu|fb2|lit|m4b|mp3|aax|flac)\b", re.IGNORECASE
)
_NOISE = re.compile(
    r"\[[^\]]*\]|\((?:19|20)\d\d\)|\((?:e?pub|retail|ebook|mobi|azw3?)[^)]*\)|"
    r"\b(?:retail|ebook|e-book|epub3?|kepub|mobi|azw3?|v\d+(?:\.\d+)*)\b",
    re.IGNORECASE,
)


def read_release_name(name: str, wanted: Wanted) -> tuple[str, str | None]:
    """Split "Rebecca Yarros - Fourth Wing (2023) [EPUB]" into a title and an author."""
    if "." in name and " " not in name.strip():
        name = name.replace(".", " ")
    clean = " ".join(_NOISE.sub(" ", name.replace("_", " ")).split()).strip(" -–—")
    parts = [p.strip() for p in re.split(r"\s+[-–—]\s+|\s+by\s+", clean) if p.strip()]
    if len(parts) < 2:
        return clean or name, None
    matches = [author_similarity(wanted.author, part) or 0 for part in parts]
    if max(matches) >= 80:
        author = parts.pop(matches.index(max(matches)))
        return " - ".join(parts), author
    # The usual order is "Author - Title". A wrong guess gives `author_mismatch`, which stops an
    # automatic pick and is visible to the user.
    return " - ".join(parts[1:]), parts[0]


def choose_file(files: list[dict[str, Any]], title: str) -> dict[str, Any]:
    """The one EPUB of a torrent, or `FetchFailed` with the reason."""
    named = [(PurePosixPath(str(f.get("short_name") or f.get("name") or "")), f) for f in files]
    if any(path.suffix.casefold() in AUDIO_SUFFIXES for path, _ in named):
        raise FetchFailed("BAD_FILE", "The download is an audiobook.")
    books = [(path, f) for path, f in named if path.suffix.casefold() == ".epub"]
    if not books:
        raise FetchFailed("BAD_FILE", "The download has no EPUB file.")
    if len(books) > 1:
        goal = title_key(title)
        close = [
            (path, f)
            for path, f in books
            if any(
                fuzz.ratio(goal, title_key(part)) >= 90
                for part in re.split(
                    r"\s+-\s+", re.sub(r"(?:\.kepub)?\.epub$", "", path.name, flags=re.IGNORECASE)
                )
            )
        ]
        if len(close) != 1:
            raise FetchFailed("BAD_FILE", f"The download contained {len(books)} books, not one.")
        books = close
    size = books[0][1].get("size")
    if isinstance(size, int) and not MIN_FILE_BYTES <= size <= MAX_FILE_BYTES:
        raise FetchFailed("BAD_FILE", "The file has the wrong size for a book.")
    return books[0][1]


class ProwlarrProvider:
    name = "prowlarr"
    label = "Prowlarr"

    def __init__(
        self,
        client: httpx.AsyncClient,
        url: Setting[str | None],
        api_key: Setting[str | None],
        torbox_key: Setting[str | None],
        *,
        poll_seconds: float = POLL_SECONDS,
    ) -> None:
        self._client, self._url, self._key, self._torbox_key = client, url, api_key, torbox_key
        self._poll = poll_seconds

    @property
    def enabled(self) -> bool:
        return all(resolve(value) for value in (self._url, self._key, self._torbox_key))

    @property
    def _base(self) -> str:
        return (resolve(self._url) or "").rstrip("/")

    async def _prowlarr(self, path: str, params: dict[str, str], timeout: float) -> Any:
        headers = {"X-Api-Key": resolve(self._key) or ""}
        try:
            response = await self._client.get(
                f"{self._base}{path}", params=params, headers=headers, timeout=timeout
            )
            if response.status_code in (401, 403):
                raise ProviderUnavailable("Prowlarr did not accept the API key.")
            if response.status_code != 200:
                raise ProviderUnavailable("Prowlarr did not respond.")
            return response.json()
        except (httpx.HTTPError, ValueError) as error:
            log.warning("Prowlarr %s: %s", path, type(error).__name__)
            raise ProviderUnavailable("Prowlarr did not respond.") from None

    async def _torbox(self, method: str, path: str, **kwargs: Any) -> Any:
        """Return `data`. Errors never include the URL, because it can hold the API key."""
        headers = {"Authorization": f"Bearer {resolve(self._torbox_key)}"}
        try:
            response = await self._client.request(
                method, f"{TORBOX}{path}", headers=headers, timeout=30.0, **kwargs
            )
            body = response.json()
        except (httpx.HTTPError, ValueError) as error:
            log.warning("TorBox %s: %s", path, type(error).__name__)
            raise ProviderUnavailable("TorBox did not respond.") from None
        if response.status_code in (401, 403):
            raise ProviderUnavailable("TorBox did not accept the API key.")
        if response.status_code != 200 or not isinstance(body, dict) or not body.get("success"):
            raise ProviderUnavailable("TorBox refused the request.")
        return body.get("data")

    async def health(self) -> Health:
        if not self.enabled:
            return Health(True, "Not set up.")
        try:
            await self._prowlarr("/api/v1/system/status", {}, 5.0)
        except ProviderUnavailable as error:
            return Health(False, str(error))
        return Health(True)

    async def search(self, wanted: Wanted, deadline: float) -> list[Candidate]:
        left = deadline - asyncio.get_running_loop().time()
        query = " ".join(p for p in (wanted.search_title, wanted.query_author) if p)
        params = {"query": query, "type": "book", "categories": str(EBOOKS)}
        body = await self._prowlarr("/api/v1/search", params, max(1.0, left))
        if not isinstance(body, list):
            raise ProviderUnavailable("Prowlarr gave an answer that we could not read.")
        found = [c for r in body if isinstance(r, dict) and (c := self._candidate(r, wanted))]
        found.sort(key=lambda c: -(c.payload.get("seeders") or 0))
        return SearchResults(found)

    def _candidate(self, release: dict[str, Any], wanted: Wanted) -> Candidate | None:
        name, guid = str(release.get("title") or ""), release.get("guid")
        link = release.get("magnetUrl") or release.get("downloadUrl")
        if not name or not guid or not link or release.get("protocol", "torrent") != "torrent":
            return None  # TorBox gets torrents only
        title, author = read_release_name(name, wanted)
        formats = list(dict.fromkeys(m.casefold() for m in _FORMATS.findall(name)))
        size = release.get("size")
        categories = [c.get("id") if isinstance(c, dict) else c
                      for c in release.get("categories") or []]  # fmt: skip
        size_int = size if isinstance(size, int) and size > 0 else None
        is_ebook_cat = any(isinstance(c, int) and 7000 <= c < 8000 for c in categories)
        inferred = (
            " ".join(formats)
            if formats
            else (
                "epub"
                if is_ebook_cat and size_int is not None and MIN_FILE_BYTES <= size_int <= 30 * 1024 * 1024
                else "unknown"
            )
        )
        return Candidate(
            provider=self.name,
            provider_ref=str(release.get("infoHash") or guid),
            title=title,
            author=author,
            format=inferred,
            size_bytes=size_int,
            language=marked_language(name),
            source_label=f"{release.get('indexer') or 'Prowlarr'} (torrent)",
            payload={"link": link, "title": title, "seeders": release.get("seeders")},
            categories=tuple(c for c in categories if isinstance(c, int)),
            release_name=name,
        )

    async def fetch(self, c: Candidate, dest: Path, progress: ProgressFn) -> Path:
        await progress(text="Sending to TorBox")
        torrent_id = await self._add(str(c.payload["link"]))
        chosen = await self._wait(torrent_id, str(c.payload.get("title") or c.title), progress)
        params = {
            "token": resolve(self._torbox_key) or "",
            "torrent_id": str(torrent_id),
            "file_id": str(chosen["id"]),
        }
        url = await self._torbox("GET", "/torrents/requestdl", params=params)
        if not isinstance(url, str) or urlsplit(url).scheme != "https":
            raise ProviderUnavailable("TorBox did not give a download link.")
        return await download(self._client, url, dest, progress, label="TorBox")

    async def _add(self, link: str) -> int:
        if link.startswith("magnet:"):
            form: dict[str, Any] = {"data": {"magnet": link}}
        else:
            form = await self._torrent(link)
        data = await self._torbox("POST", "/torrents/createtorrent", **form)
        torrent_id = data.get("torrent_id") if isinstance(data, dict) else None
        if not isinstance(torrent_id, int):
            raise ProviderUnavailable("TorBox did not accept the torrent.")
        return torrent_id

    async def _torrent(self, link: str) -> dict[str, Any]:
        """Prowlarr links return a torrent file, or redirect to a magnet link."""
        if urlsplit(link).netloc != urlsplit(self._base).netloc:
            raise FetchFailed("BAD_FILE", "That copy is no longer available.")
        try:
            response = await self._client.get(link, timeout=30.0, follow_redirects=False)
        except httpx.HTTPError as error:
            log.warning("Prowlarr torrent: %s", type(error).__name__)
            raise ProviderUnavailable("Prowlarr did not respond.") from None
        target = response.headers.get("location", "")
        if response.is_redirect and target.startswith("magnet:"):
            return {"data": {"magnet": target}}
        content = response.content
        if response.status_code != 200 or not content.startswith(b"d"):
            raise FetchFailed("BAD_FILE", "That copy is no longer available.")
        if len(content) > MAX_TORRENT_BYTES:
            raise FetchFailed("BAD_FILE", "The torrent file is too large.")
        return {"files": {"file": ("book.torrent", content, "application/x-bittorrent")}}

    async def _wait(self, torrent_id: int, title: str, progress: ProgressFn) -> dict[str, Any]:
        failures = 0
        while True:
            params = {"id": str(torrent_id), "bypass_cache": "true"}
            try:
                data = await self._torbox("GET", "/torrents/mylist", params=params)
                failures = 0
            except ProviderUnavailable:
                failures += 1
                if failures >= STATUS_FAILURES:
                    raise
                data = None
            if isinstance(data, list):
                data = next((t for t in data if t.get("id") == torrent_id), None)
            if isinstance(data, dict):
                files = data.get("files") or []
                # Check the list as soon as it is known, so a wrong torrent stops early.
                chosen = choose_file(files, title) if files else None
                if chosen and (data.get("download_present") or data.get("download_finished")):
                    return chosen
                share = data.get("progress")
                if isinstance(share, int | float):
                    share = max(0.0, min(1.0, float(share)))
                    await progress(fraction=share, text="Downloading with TorBox")
            await asyncio.sleep(self._poll)
