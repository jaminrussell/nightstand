"""Apple Books: the iTunes Search API, artist lookup, and the paid ebook charts. No key."""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from typing import Any

from .fusion import AuthorRef, Record, isbn_list, split_authors
from .http_cache import DETAIL, SEARCH, SHELF, Cached, CachedHttp, CachePolicy, OptionsSource

NAME = "apple"
RESULTS = ("results",)
BASE = "https://itunes.apple.com"
CHARTS = "https://rss.marketingtools.apple.com/api/v2"

_ARTWORK_SIZE = re.compile(r"/[^/]*bb(?:-\d+)?\.(?:jpe?g|png|webp)$", re.IGNORECASE)
_ISBN_IN_ARTWORK = re.compile(r"/(97[89]\d{10})[^/]*\.\w+/[^/]+$")
_ID_IN_URL = re.compile(r"/id(\d+)")


def cover_at(url: str | None, size: int = 1200) -> str | None:
    """Ask for a size that fits in `size` x `size`. Apple keeps the proportions."""
    if not url:
        return None
    return _ARTWORK_SIZE.sub(f"/{size}x{size}bb.jpg", url)


def _isbn_from_artwork(url: str | None) -> list[str]:
    """Publishers usually name the artwork file after the ISBN. The search API has no ISBN field."""
    match = _ISBN_IN_ARTWORK.search(url or "")
    return isbn_list([match.group(1)]) if match else []


class AppleBooks:
    name = NAME

    def __init__(self, http: CachedHttp, options: OptionsSource):
        self._http, self._options = http, options

    @property
    def _country(self) -> str:
        return self._options().country.lower()

    async def search(
        self, term: str, *, scope: str = "all", limit: int = 40, background: bool = False
    ) -> list[Record]:
        params: dict[str, Any] = {
            "entity": "ebook",
            "term": term,
            "country": self._country.upper(),
            "limit": limit,
        }
        if scope in ("title", "author"):
            params["attribute"] = f"{scope}Term"
        response = await self._http.get(
            NAME,
            f"{BASE}/search",
            params,
            policy=SEARCH,
            require=RESULTS,
            background=background,
        )
        return self._records(response)

    async def by_isbns(self, isbns: Sequence[str]) -> list[Record]:
        """Look up many ISBNs in one call. Apple does not say which ISBN gave which book."""
        params = {"isbn": ",".join(isbns), "country": self._country.upper()}
        return self._records(
            await self._http.get(
                NAME, f"{BASE}/lookup", params, policy=DETAIL, require=RESULTS, background=True
            )
        )

    async def by_isbn(self, isbn13: str, *, background: bool = False) -> list[Record]:
        params = {"isbn": isbn13, "country": self._country.upper()}
        response = await self._http.get(
            NAME, f"{BASE}/lookup", params, policy=DETAIL, require=RESULTS, background=background
        )
        records = self._records(response)
        for record in records:
            record.isbn13 = isbn_list([isbn13, *record.isbn13])
        return records

    async def by_ids(
        self, ids: Sequence[str], *, policy: CachePolicy = DETAIL, background: bool = False
    ) -> list[Record]:
        records: list[Record] = []
        for start in range(0, len(ids), 100):
            params = {"id": ",".join(ids[start : start + 100]), "country": self._country.upper()}
            records += self._records(
                await self._http.get(
                    NAME,
                    f"{BASE}/lookup",
                    params,
                    policy=policy,
                    require=RESULTS,
                    background=background,
                )
            )
        return records

    async def by_artist(self, artist_id: str, *, background: bool = False) -> list[Record]:
        params = {
            "id": artist_id,
            "entity": "ebook",
            "country": self._country.upper(),
            "limit": 200,
        }
        return self._records(
            await self._http.get(
                NAME,
                f"{BASE}/lookup",
                params,
                policy=DETAIL,
                require=RESULTS,
                background=background,
            )
        )

    async def chart(self, genre: int, *, limit: int = 100) -> list[Record]:
        url = f"{BASE}/{self._country}/rss/toppaidebooks/genre={genre}/limit={limit}/json"
        response = await self._http.get(NAME, url, policy=SHELF, require=("feed",), background=True)
        data = response.json() or {}
        entries = data.get("feed", {}).get("entry") or []
        if isinstance(entries, dict):  # a feed with one book is not a list
            entries = [entries]
        return _parse_all(_from_chart, entries)

    async def top_paid(self) -> list[Record]:
        url = f"{CHARTS}/{self._country}/books/top-paid/25/books.json"
        response = await self._http.get(NAME, url, policy=SHELF, require=("feed",), background=True)
        data = response.json() or {}
        return _parse_all(_from_top_paid, data.get("feed", {}).get("results") or [])

    @staticmethod
    def _records(response: Cached) -> list[Record]:
        data = response.json() or {}
        items = (i for i in data.get("results") or [] if i.get("kind") == "ebook")
        return _parse_all(_from_search, items)


def _parse_all(parse: Any, items: Iterable[dict[str, Any]]) -> list[Record]:
    records = (parse(item, rank) for rank, item in enumerate(items))
    return [r for r in records if r is not None]


def _genres(names: Iterable[str]) -> list[str]:
    return [n for n in dict.fromkeys(names) if n and n != "Books"]


def _authors(names: str, artist_id: Any) -> list[AuthorRef]:
    split = split_authors(names)
    # With two or more names, Apple does not say which one the ID belongs to.
    known = str(artist_id) if artist_id and len(split) == 1 else None
    return [AuthorRef(name, apple_id=known) for name in split]


def _from_search(item: dict[str, Any], rank: int) -> Record | None:
    if not item.get("trackId") or not item.get("trackName"):
        return None
    artwork = item.get("artworkUrl100") or item.get("artworkUrl60")
    return Record(
        provider=NAME,
        provider_id=str(item["trackId"]),
        title=item["trackName"],
        authors=_authors(item.get("artistName") or "", item.get("artistId")),
        isbn13=_isbn_from_artwork(artwork),
        description=item.get("description"),
        release_date=(item.get("releaseDate") or "")[:10] or None,
        cover_url=cover_at(artwork),
        rating=item.get("averageUserRating"),
        rating_count=int(item.get("userRatingCount") or 0),
        genres=_genres(item.get("genres") or []),
        rank=rank,
    )


def _label(entry: dict[str, Any], key: str) -> str | None:
    value = entry.get(key)
    return value.get("label") if isinstance(value, dict) else None


def _from_chart(entry: dict[str, Any], rank: int) -> Record | None:
    apple_id = (entry.get("id") or {}).get("attributes", {}).get("im:id")
    title = _label(entry, "im:name")
    if not apple_id or not title:
        return None
    images = entry.get("im:image") or []
    artwork = images[-1].get("label") if images else None
    artist_url = (entry.get("im:artist") or {}).get("attributes", {}).get("href") or ""
    artist = _ID_IN_URL.search(artist_url)
    category = (entry.get("category") or {}).get("attributes", {}).get("label")
    return Record(
        provider=NAME,
        provider_id=str(apple_id),
        title=title,
        subtitle=_label(entry, "subtitle"),
        authors=_authors(_label(entry, "im:artist") or "", artist.group(1) if artist else None),
        isbn13=_isbn_from_artwork(artwork),
        description=_label(entry, "summary"),
        release_date=(_label(entry, "im:releaseDate") or "")[:10] or None,
        cover_url=cover_at(artwork),
        genres=_genres([category] if category else []),
        rank=rank,
    )


def _from_top_paid(item: dict[str, Any], rank: int) -> Record | None:
    if not item.get("id") or not item.get("name"):
        return None
    return Record(
        provider=NAME,
        provider_id=str(item["id"]),
        title=item["name"],
        authors=_authors(item.get("artistName") or "", item.get("artistId")),
        isbn13=_isbn_from_artwork(item.get("artworkUrl100")),
        release_date=item.get("releaseDate"),
        cover_url=cover_at(item.get("artworkUrl100")),
        genres=_genres(g.get("name", "") for g in item.get("genres") or []),
        rank=rank,
    )
