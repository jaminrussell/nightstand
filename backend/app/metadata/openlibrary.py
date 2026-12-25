"""Open Library: works, series, subjects, trending, and authors. No key."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from .fusion import AuthorRef, Record, isbn_list
from .http_cache import (
    DETAIL,
    SEARCH,
    SHELF,
    USER_AGENT,
    Cached,
    CachedHttp,
    CachePolicy,
    OptionsSource,
)
from .series import openlibrary_series

NAME = "openlibrary"
BASE = "https://openlibrary.org"
FIELDS = (
    "key,title,subtitle,author_name,author_key,first_publish_year,isbn,cover_i,language,subject,"
    "series_key,series_name,series_position,ratings_average,ratings_count,readinglog_count,"
    "edition_count"
)

_LANGUAGES = {
    "eng": "en", "fre": "fr", "ger": "de", "spa": "es", "ita": "it", "por": "pt", "dut": "nl",
    "swe": "sv", "dan": "da", "nor": "no", "pol": "pl", "cze": "cs", "slo": "sk", "hun": "hu",
    "fin": "fi", "rus": "ru", "gre": "el", "jpn": "ja", "chi": "zh", "kor": "ko", "ara": "ar",
    "heb": "he", "tur": "tr", "rum": "ro", "ukr": "uk",
}  # fmt: skip


@dataclass
class AuthorInfo:
    name: str | None
    bio: str | None
    photo_url: str | None


def cover_url(cover_id: Any) -> str | None:
    if not isinstance(cover_id, int) or cover_id <= 0:
        return None
    return f"https://covers.openlibrary.org/b/id/{cover_id}-L.jpg?default=false"


def olid(key: str | None) -> str | None:
    """`/works/OL1W` and `OL1W` both give `OL1W`."""
    last = (key or "").rstrip("/").rsplit("/", 1)[-1]
    return last if re.fullmatch(r"OL\d+[AWML]", last) else None


def quote(value: str) -> str:
    """A Solr phrase. Quotes and backslashes in user text must not change the query."""
    return '"' + re.sub(r'["\\]+', " ", value).strip() + '"'


class OpenLibrary:
    name = NAME

    def __init__(self, http: CachedHttp, options: OptionsSource):
        self._http, self._options = http, options

    def _headers(self) -> dict[str, str] | None:
        """Open Library allows more calls when the caller identifies itself. The owner decides."""
        contact = self._options().contact_email
        return {"User-Agent": f"{USER_AGENT} ({contact})"} if contact else None

    async def _query(
        self,
        params: dict[str, Any],
        *,
        policy: CachePolicy,
        limit: int,
        path: str = "/search.json",
        background: bool = False,
    ) -> list[Record]:
        params = {**params, "limit": limit, "fields": FIELDS}
        response = await self._http.get(
            NAME,
            BASE + path,
            params,
            policy=policy,
            headers=self._headers(),
            require=("docs", "works"),
            background=background,
        )
        return parse_docs(response)

    async def search(self, term: str, *, scope: str = "all", limit: int = 40) -> list[Record]:
        params: dict[str, Any] = {"q": re.sub(r'[:"\\/\[\]{}()^~*?!+]', " ", term)}
        if scope in ("title", "author"):
            params = {scope: params["q"]}
        elif scope == "series":
            params = {"q": f"series_name:{quote(term)}"}
        return await self._query(params, policy=SEARCH, limit=limit)

    async def by_isbn(self, isbn13: str) -> list[Record]:
        records = await self._query({"q": f"isbn:{isbn13}"}, policy=DETAIL, limit=5)
        for record in records:
            record.isbn13 = list(dict.fromkeys([isbn13, *record.isbn13]))
        return records

    async def by_series(self, series_key: str, *, background: bool = False) -> list[Record]:
        """All books of a series, with their positions."""
        return await self._query(
            {"q": f"series_key:{series_key}"}, policy=DETAIL, limit=100, background=background
        )

    async def by_author(self, author_id: str, *, background: bool = False) -> list[Record]:
        return await self._query(
            {"q": f"author_key:{author_id}"}, policy=DETAIL, limit=100, background=background
        )

    async def trending(self, *, limit: int = 60) -> list[Record]:
        return await self._query(
            {}, path="/trending/weekly.json", policy=SHELF, limit=limit, background=True
        )

    async def by_subject(
        self, query: str, *, sort: str = "trending", limit: int = 100
    ) -> list[Record]:
        return await self._query(
            {"q": query, "sort": sort}, policy=SHELF, limit=limit, background=True
        )

    async def subject_page(self, slug: str, *, limit: int = 50) -> list[Record]:
        """`/subjects/{slug}.json`. It has fewer fields than a search, so it is a fallback."""
        response = await self._http.get(
            NAME,
            f"{BASE}/subjects/{slug}.json",
            {"limit": limit},
            policy=SHELF,
            headers=self._headers(),
            require=("works",),
            background=True,
        )
        return parse_docs(response)

    async def description(self, work_olid: str) -> str | None:
        data = await self._document(f"/works/{work_olid}.json")
        return _text(data.get("description"))

    async def author(self, author_olid: str) -> AuthorInfo:
        data = await self._document(f"/authors/{author_olid}.json")
        photos = [p for p in data.get("photos") or [] if isinstance(p, int) and p > 0]
        photo = f"https://covers.openlibrary.org/a/id/{photos[0]}-L.jpg" if photos else None
        return AuthorInfo(data.get("name"), _text(data.get("bio")), photo)

    async def _document(self, path: str) -> dict[str, Any]:
        data: dict[str, Any] = {}
        for _ in range(2):  # a merged record points to its new address
            response = await self._http.get(
                NAME, BASE + path, policy=DETAIL, headers=self._headers(), require=("key", "type")
            )
            data = response.json() or {}
            moved = data.get("location")
            if (data.get("type") or {}).get("key") != "/type/redirect" or not olid(moved):
                break
            path = f"{moved}.json"
        return data


def _text(value: Any) -> str | None:
    if isinstance(value, dict):
        value = value.get("value")
    if not isinstance(value, str):
        return None
    # Contributors add source notes and link lists after a rule.
    text = re.split(r"\r?\n\s*(?:-{4,}|\*{3,}|\(\[source\])", value, maxsplit=1)[0]
    text = re.sub(r"\[([^\]]+)\]\((?:https?:)?[^)]+\)", r"\1", text)
    return text.strip() or None


def _language(codes: Iterable[str]) -> str | None:
    known = [_LANGUAGES.get(str(c).rsplit("/", 1)[-1]) for c in codes]
    # The list has the languages of all editions, so one English edition is enough.
    return "en" if "en" in known else next((k for k in known if k), None)


def parse_docs(response: Cached) -> list[Record]:
    data = response.json() or {}
    records = []
    for rank, doc in enumerate(data.get("docs") or data.get("works") or []):
        key = olid(doc.get("key"))
        if not key or not doc.get("title"):
            continue
        records.append(_record(key, doc, rank))
    return records


def _record(key: str, doc: dict[str, Any], rank: int) -> Record:
    names = doc.get("author_name") or []
    keys = doc.get("author_key") or []
    authors = [
        AuthorRef(name, openlibrary_id=keys[i] if i < len(keys) else None)
        for i, name in enumerate(names)
    ] or [
        AuthorRef(a["name"], openlibrary_id=olid(a.get("key")))
        for a in doc.get("authors") or []
        if a.get("name")
    ]
    ratings = int(doc.get("ratings_count") or 0)
    return Record(
        provider=NAME,
        provider_id=key,
        title=doc["title"],
        subtitle=doc.get("subtitle"),
        authors=authors,
        isbn13=isbn_list(doc.get("isbn") or []),
        language=_language(doc.get("language") or []),
        first_published=doc.get("first_publish_year"),
        cover_url=cover_url(doc.get("cover_i") or doc.get("cover_id")),
        rating=round(doc["ratings_average"], 2) if ratings else None,
        rating_count=ratings,
        readers=int(doc.get("readinglog_count") or 0),
        subjects=_subjects(doc.get("subject") or []),
        series=openlibrary_series(doc),
        rank=rank,
    )


def _subjects(values: Iterable[str]) -> list[str]:
    """Drop machine tags such as `nyt:hardcover-fiction=2023-12-24` and `Serie:The_Empyrean`."""
    return [v for v in dict.fromkeys(values) if v == "book_set" or not re.search(r"[:=_]", v)][:40]
