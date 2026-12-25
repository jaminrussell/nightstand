"""Standard Ebooks through the OPDS feed of the Patrons Circle.

Without a Patrons Circle email this provider is off, and the UI can show `book_page_link`. Plain
download URLs return an HTML page, and the site bans crawlers. So this module reads only the feed
and never works around that page.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from urllib.parse import quote_plus, urljoin, urlsplit

import httpx
from defusedxml import ElementTree

from .base import (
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
    resolve,
)
from .scoring import MIN_TITLE, title_similarity

log = logging.getLogger(__name__)

HOST = "standardebooks.org"
FEED_URL = f"https://{HOST}/feeds/opds/all"
FEED_SECONDS = 24 * 3600.0
_ATOM = "{http://www.w3.org/2005/Atom}"
_DC = ("{http://purl.org/dc/terms/}", "{http://purl.org/dc/elements/1.1/}")


def book_page_link(wanted: Wanted) -> str:
    """For the user to open. This app never requests it."""
    return f"https://{HOST}/ebooks?query={quote_plus(wanted.title)}"


def parse_feed(content: bytes) -> list[Candidate]:
    root = ElementTree.fromstring(content)
    if root.tag != f"{_ATOM}feed":
        raise ValueError("not an Atom feed")
    found = []
    for entry in root.iter(f"{_ATOM}entry"):
        link = _epub_link(entry)
        title = " ".join((entry.findtext(f"{_ATOM}title") or "").split())
        if link is None or not title:
            continue
        url = urljoin(FEED_URL, link.get("href", ""))
        parts = urlsplit(url)
        if parts.scheme != "https" or parts.hostname != HOST:
            continue  # the login must never go to another host
        names = [a.findtext(f"{_ATOM}name") for a in entry.findall(f"{_ATOM}author")]
        language = next((v for ns in _DC if (v := entry.findtext(f"{ns}language"))), "en")
        found.append(
            Candidate(
                provider="standardebooks",
                provider_ref=parts.path,
                title=title,
                author=" & ".join(n.strip() for n in names if n) or None,
                format="epub",
                size_bytes=parse_size(link.get("length")),
                language=language,
                source_label="Standard Ebooks",
                payload={"url": url},
            )
        )
    return found


def _epub_link(entry: ElementTree.Element) -> ElementTree.Element | None:  # type: ignore[name-defined]
    """The compatible EPUB. The "advanced" build does not work on every reader."""
    links = [
        link
        for link in entry.findall(f"{_ATOM}link")
        if link.get("rel", "").startswith("http://opds-spec.org/acquisition")
        and link.get("type", "").split(";")[0].strip() == "application/epub+zip"
        and "_advanced" not in link.get("href", "")
    ]
    return links[0] if links else None


class StandardEbooksProvider:
    name = "standardebooks"
    label = "Standard Ebooks"

    def __init__(self, client: httpx.AsyncClient, email: Setting[str | None] = None) -> None:
        self._client, self._email = client, email
        self._lock = asyncio.Lock()
        self._feed: tuple[float, list[Candidate]] | None = None

    @property
    def enabled(self) -> bool:
        return bool(resolve(self._email))

    def _auth(self) -> httpx.BasicAuth:
        email = resolve(self._email)
        if not email:
            raise ProviderUnavailable("Standard Ebooks needs a Patrons Circle email.")
        return httpx.BasicAuth(email, "")

    async def health(self) -> Health:
        if not self.enabled:
            return Health(True, "Not set up. Add a Patrons Circle email to turn it on.")
        try:
            return Health(True, f"{len(await self._books())} books")
        except ProviderUnavailable as error:
            return Health(False, str(error))

    async def _books(self) -> list[Candidate]:
        auth = self._auth()
        loop = asyncio.get_running_loop()
        async with self._lock:
            if self._feed and loop.time() - self._feed[0] < FEED_SECONDS:
                return self._feed[1]
            try:
                response = await self._client.get(FEED_URL, auth=auth, timeout=60.0)
            except httpx.HTTPError as error:
                log.warning("Standard Ebooks: %s", type(error).__name__)
                raise ProviderUnavailable("Standard Ebooks did not respond.") from None
            if response.status_code in (401, 403):
                raise ProviderUnavailable(
                    "Standard Ebooks did not accept the Patrons Circle email."
                )
            if response.status_code != 200:
                raise ProviderUnavailable("Standard Ebooks did not respond.")
            try:
                books = await asyncio.to_thread(parse_feed, response.content)
            except (ValueError, SyntaxError) as error:  # not XML, or XML with forbidden entities
                log.warning("Standard Ebooks feed: %s", type(error).__name__)
                raise ProviderUnavailable("The Standard Ebooks feed was not readable.") from None
            self._feed = (loop.time(), books)
            return books

    async def search(self, wanted: Wanted, deadline: float) -> list[Candidate]:
        books = await self._books()
        return SearchResults([b for b in books if title_similarity(wanted, b.title) >= MIN_TITLE])

    async def fetch(self, c: Candidate, dest: Path, progress: ProgressFn) -> Path:
        url = str(c.payload.get("url", ""))
        if urlsplit(url).hostname != HOST:
            raise FetchFailed("BAD_FILE", "That copy is no longer available.")
        return await download(
            self._client,
            url,
            dest,
            progress,
            label=self.label,
            auth=self._auth(),
            allowed_hosts=(HOST,),
        )
