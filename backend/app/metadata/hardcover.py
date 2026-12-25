"""Hardcover GraphQL. Optional: it has the best series data, but it needs a token."""

from __future__ import annotations

import json
from typing import Any

from .fusion import AuthorRef, Record, SeriesLink, isbn_list
from .http_cache import SEARCH, CachedHttp, OptionsSource
from .series import format_position

NAME = "hardcover"
URL = "https://api.hardcover.app/v1/graphql"
_SEARCH = """
query Search($q: String!, $n: Int!) {
  search(query: $q, query_type: "Book", per_page: $n, page: 1) { results }
}
""".strip()


class Hardcover:
    name = NAME

    def __init__(self, http: CachedHttp, options: OptionsSource):
        self._http, self._options = http, options

    @property
    def _token(self) -> str:
        token = (self._options().hardcover_token or "").strip()
        # The Hardcover settings page shows the token with the "Bearer " prefix.
        return token[7:].strip() if token.lower().startswith("bearer ") else token

    @property
    def enabled(self) -> bool:
        return bool(self._token)

    async def search(self, term: str, *, scope: str = "all", limit: int = 20) -> list[Record]:
        """`scope` has no effect: the ranking step applies it to every provider."""
        if not self.enabled:
            return []
        response = await self._http.get(
            NAME,
            URL,
            policy=SEARCH,
            require=("data",),
            payload={"query": _SEARCH, "variables": {"q": term, "n": limit}},
            headers={"Authorization": f"Bearer {self._token}"},
        )
        data = response.json() or {}
        results = ((data.get("data") or {}).get("search") or {}).get("results") or {}
        if isinstance(results, str):
            results = json.loads(results)
        documents = (hit.get("document") or {} for hit in results.get("hits") or [])
        records = (_record(doc, rank) for rank, doc in enumerate(documents))
        return [r for r in records if r is not None]

    async def by_isbn(self, isbn13: str) -> list[Record]:
        return [r for r in await self.search(isbn13, limit=5) if isbn13 in r.isbn13]


def _record(doc: dict[str, Any], rank: int) -> Record | None:
    if not doc.get("id") or not doc.get("title"):
        return None
    count = int(doc.get("ratings_count") or 0)
    year = doc.get("release_year")
    return Record(
        provider=NAME,
        provider_id=str(doc["id"]),
        title=doc["title"],
        subtitle=doc.get("subtitle") or None,
        authors=[AuthorRef(name) for name in doc.get("author_names") or [] if name],
        isbn13=isbn_list(doc.get("isbns") or []),
        description=doc.get("description"),
        first_published=int(year) if year else None,
        release_date=doc.get("release_date") or None,
        cover_url=(doc.get("image") or {}).get("url"),
        rating=round(float(doc["rating"]), 2) if count and doc.get("rating") else None,
        rating_count=count,
        readers=int(doc.get("users_count") or 0),
        genres=list(doc.get("genres") or []),
        subjects=[*(doc.get("moods") or []), *(doc.get("tags") or [])],
        series=_series(doc),
        rank=rank,
    )


def _series(doc: dict[str, Any]) -> list[SeriesLink]:
    featured = doc.get("featured_series") or {}
    name = (featured.get("series") or {}).get("name")
    if not name:
        return []
    return [SeriesLink(name, position=format_position(featured.get("position")), source=NAME)]
