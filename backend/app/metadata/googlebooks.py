"""Google Books. Optional: calls without a key get HTTP 429, so it is off until a key is set."""

from __future__ import annotations

import re
from typing import Any

from .fusion import AuthorRef, Record, isbn_list
from .http_cache import DETAIL, SEARCH, CachedHttp, CachePolicy, OptionsSource

NAME = "google"
URL = "https://www.googleapis.com/books/v1/volumes"
_SCOPES = {"title": "intitle:", "author": "inauthor:"}


class GoogleBooks:
    name = NAME

    def __init__(self, http: CachedHttp, options: OptionsSource):
        self._http, self._options = http, options

    @property
    def enabled(self) -> bool:
        return bool(self._options().google_books_key)

    async def search(self, term: str, *, scope: str = "all", limit: int = 20) -> list[Record]:
        return await self._query(_SCOPES.get(scope, "") + term, SEARCH, limit)

    async def by_isbn(self, isbn13: str) -> list[Record]:
        return await self._query(f"isbn:{isbn13}", DETAIL, 5)

    async def _query(self, query: str, policy: CachePolicy, limit: int) -> list[Record]:
        options = self._options()
        if not options.google_books_key:
            return []
        params = {
            "q": query,
            "maxResults": limit,
            "printType": "books",
            "country": options.country,
        }
        # The key goes in a header, so it cannot appear in a logged URL.
        response = await self._http.get(
            NAME,
            URL,
            params,
            policy=policy,
            require=("totalItems", "items"),
            headers={"X-Goog-Api-Key": options.google_books_key},
        )
        items = (response.json() or {}).get("items") or []
        records = (_record(item, rank) for rank, item in enumerate(items))
        return [r for r in records if r is not None]


def _record(item: dict[str, Any], rank: int) -> Record | None:
    info = item.get("volumeInfo") or {}
    if not item.get("id") or not info.get("title"):
        return None
    published = info.get("publishedDate") or ""
    count = int(info.get("ratingsCount") or 0)
    thumbnail = (info.get("imageLinks") or {}).get("thumbnail")
    if thumbnail:
        thumbnail = re.sub(r"^http:", "https:", thumbnail).replace("&edge=curl", "")
    return Record(
        provider=NAME,
        provider_id=item["id"],
        title=info["title"],
        subtitle=info.get("subtitle"),
        authors=[AuthorRef(name) for name in info.get("authors") or []],
        isbn13=isbn_list(i.get("identifier", "") for i in info.get("industryIdentifiers") or []),
        description=info.get("description"),
        language=(info.get("language") or "")[:2] or None,
        first_published=int(published[:4]) if re.match(r"\d{4}", published) else None,
        release_date=published if re.fullmatch(r"\d{4}-\d{2}-\d{2}", published) else None,
        cover_url=thumbnail,
        rating=info.get("averageRating") if count else None,
        rating_count=count,
        genres=list(info.get("categories") or []),
        rank=rank,
    )
