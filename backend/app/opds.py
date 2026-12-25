"""OPDS 1.2 catalog (section 5.9).

`/opds/{opds_token}/...` needs no sign-in. `/opds/...` asks for HTTP Basic auth.
"""

from __future__ import annotations

import re
import sqlite3
from typing import Annotated
from urllib.parse import quote, urlencode
from xml.sax.saxutils import escape, quoteattr

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response

from app.artifacts.store import ArtifactStore, get_store
from app.artifacts.validate import split_authors
from app.auth import TOKEN_RE, ApiError, User, get_auth, get_settings
from app.config import Settings
from app.db import Database, get_db, iso, like
from app.kobo import covers
from app.kobo.download import MEDIA_TYPE, FileDamaged, FileDownload
from app.kobo.sync import format_position

router = APIRouter(include_in_schema=False)

PAGE = 50
NAVIGATION = "application/atom+xml;profile=opds-catalog;kind=navigation"
ACQUISITION = "application/atom+xml;profile=opds-catalog;kind=acquisition"
OPENSEARCH = "application/opensearchdescription+xml"
FEED_TAG = (
    '<feed xmlns="http://www.w3.org/2005/Atom" xmlns:dc="http://purl.org/dc/terms/"'
    ' xmlns:opds="http://opds-spec.org/2010/catalog">'
)
_NOT_XML = re.compile("[^\t\n\r\u0020-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")


def _x(text: object) -> str:
    return escape(_NOT_XML.sub("", str(text)))


def _link(rel: str, href: str, kind: str, **more: str) -> str:
    extra = "".join(f" {name}={quoteattr(_NOT_XML.sub('', value))}" for name, value in more.items())
    return f"<link rel={quoteattr(rel)} href={quoteattr(href)} type={quoteattr(kind)}{extra}/>"


class Catalog:
    def __init__(
        self,
        base: str,
        user: User,
        request: Request,
        db: Database,
        store: ArtifactStore,
    ) -> None:
        self.base, self.user, self.request = base, user, request
        self.db, self.store = db, store

    # -- Feeds --

    def _feed(self, path: str, title: str, updated: str, kind: str, parts: list[str]) -> Response:
        href = f"{self.base}{path}"
        body = [
            '<?xml version="1.0" encoding="UTF-8"?>',
            FEED_TAG,
            f"<id>{_x(href)}</id><title>{_x(title)}</title><updated>{updated}</updated>",
            "<author><name>Nightstand</name></author>",
            _link("self", href, kind),
            _link("start", self.base, NAVIGATION),
            _link("search", f"{self.base}/opensearch.xml", OPENSEARCH),
            *parts,
            "</feed>",
        ]
        return Response("\n".join(body), media_type=f"{kind};charset=utf-8")

    def _nav_entry(self, path: str, title: str, updated: str, content: str, kind: str) -> str:
        href = f"{self.base}{path}"
        return (
            f"<entry><title>{_x(title)}</title><id>{_x(href)}</id><updated>{updated}</updated>"
            f'<content type="text">{_x(content)}</content>{_link("subsection", href, kind)}</entry>'
        )

    def _rows(self, where: str = "", args: tuple[object, ...] = (), order: str = "") -> list:
        with self.db.read() as conn:
            return conn.execute(
                "SELECT i.*, o.format AS original_format, o.size_bytes AS original_size,"
                " k.format AS kobo_format, k.size_bytes AS kobo_size"
                " FROM library_items i JOIN artifacts o ON o.sha256 = i.original_sha"
                " JOIN artifacts k ON k.sha256 = i.kobo_sha"
                f" WHERE i.user_id = ? AND i.deleted_at IS NULL {where}"
                f" ORDER BY {order or 'i.title COLLATE NOCASE, i.id'}",
                (self.user.id, *args),
            ).fetchall()

    @staticmethod
    def _updated(rows: list[sqlite3.Row]) -> str:
        return iso(max((row["metadata_updated_at"] for row in rows), default=0)) or ""

    def _book(self, item: sqlite3.Row) -> str:
        files = [("epub", item["original_format"], item["original_size"])]
        if item["kobo_sha"] != item["original_sha"]:
            files.append(("kepub", item["kobo_format"], item["kobo_size"]))
        cover = f"{self.base}/cover/{item['id']}?v={item['cover_rev']}"
        authors = "".join(
            f"<author><name>{_x(name)}</name></author>" for name in split_authors(item["author"])
        )
        series = ""
        if item["series_name"]:
            position = format_position(item["series_position"])
            series = item["series_name"] + (f" #{position}" if position else "")
        summary = "\n".join(filter(None, [series, item["description"]]))
        links = "".join(
            _link(
                "http://opds-spec.org/acquisition",
                f"{self.base}/download/{item['id']}/{name}",
                MEDIA_TYPE,
                title="KEPUB" if kind == "kepub" else "EPUB",
                length=str(size),
            )
            for name, kind, size in files
        )
        return (
            f"<entry><title>{_x(item['title'])}</title><id>urn:uuid:{item['kobo_uuid']}</id>"
            f"<updated>{iso(item['metadata_updated_at'])}</updated>{authors}"
            f"<dc:language>{_x(item['language'])}</dc:language>"
            + (f"<dc:publisher>{_x(item['publisher'])}</dc:publisher>" if item["publisher"] else "")
            + (f"<dc:issued>{_x(item['published'])}</dc:issued>" if item["published"] else "")
            + (f'<summary type="html">{_x(summary)}</summary>' if summary else "")
            + _link("http://opds-spec.org/image", cover, "image/jpeg")
            + _link("http://opds-spec.org/image/thumbnail", f"{cover}&w=320", "image/jpeg")
            + f"{links}</entry>"
        )

    def _books(self, path: str, title: str, rows: list[sqlite3.Row], **query: str) -> Response:
        try:
            page = max(1, int(self.request.query_params.get("page", "1")))
        except ValueError:
            page = 1
        shown = rows[(page - 1) * PAGE : page * PAGE]
        namespace = 'xmlns="http://a9.com/-/spec/opensearch/1.1/"'
        parts = [f"<totalResults {namespace}>{len(rows)}</totalResults>"]
        for rel, number, exists in (
            ("previous", page - 1, page > 1),
            ("next", page + 1, len(rows) > page * PAGE),
        ):
            if exists:
                href = f"{self.base}{path}?{urlencode({**query, 'page': number})}"
                parts.append(_link(rel, href, ACQUISITION))
        parts += [self._book(row) for row in shown]
        own = f"{path}?{urlencode({**query, 'page': page})}" if query or page > 1 else path
        return self._feed(own, title, self._updated(rows), ACQUISITION, parts)

    def _groups(self, path: str, title: str, names: dict[str, list[sqlite3.Row]]) -> Response:
        entries = [
            self._nav_entry(
                f"{path}?{urlencode({'name': name})}",
                name,
                self._updated(rows),
                f"{len(rows)} book{'' if len(rows) == 1 else 's'}",
                ACQUISITION,
            )
            for name, rows in sorted(names.items(), key=lambda pair: pair[0].casefold())
        ]
        updated = self._updated([row for rows in names.values() for row in rows])
        return self._feed(path, title, updated, NAVIGATION, entries)

    # -- Pages --

    def answer(self, path: str) -> Response:
        match [part for part in path.split("/") if part]:
            case []:
                return self.root()
            case ["recent"]:
                rows = self._rows(order="i.created_at DESC, i.id DESC")
                return self._books("/recent", "Recently added", rows)
            case ["all"]:
                return self._books("/all", "All books", self._rows())
            case ["series"]:
                return self.series()
            case ["authors"]:
                return self.authors()
            case ["search"]:
                query = self.request.query_params.get("q", "").strip()[:200]
                clause = (
                    "AND (i.title LIKE ?1 ESCAPE '\\' OR i.author LIKE ?1 ESCAPE '\\'"
                    " OR i.series_name LIKE ?1 ESCAPE '\\')"
                ).replace("?1", "?")
                rows = self._rows(clause, (like(query),) * 3) if query else []
                return self._books("/search", f"Search: {query}", rows, q=query)
            case ["opensearch.xml"]:
                return self.opensearch()
            case ["cover", item_id]:
                return self.cover(item_id)
            case ["download", item_id, ("epub" | "kepub") as format]:
                return self.download(item_id, format)
        raise ApiError(404, "NOT_FOUND", "Not found.")

    def root(self) -> Response:
        updated = self._updated(self._rows())
        entries = [
            self._nav_entry("/recent", "Recently added", updated, "Newest first", ACQUISITION),
            self._nav_entry("/all", "All books", updated, "By title", ACQUISITION),
            self._nav_entry("/series", "Series", updated, "In reading order", NAVIGATION),
            self._nav_entry("/authors", "Authors", updated, "By author", NAVIGATION),
        ]
        return self._feed("", "Nightstand", updated, NAVIGATION, entries)

    def series(self) -> Response:
        name = self.request.query_params.get("name")
        if name:
            rows = self._rows(
                "AND i.series_name = ?", (name,), "i.series_position IS NULL, i.series_position"
            )
            return self._books("/series", name, rows, name=name)
        groups: dict[str, list[sqlite3.Row]] = {}
        for row in self._rows("AND i.series_name IS NOT NULL"):
            groups.setdefault(row["series_name"], []).append(row)
        return self._groups("/series", "Series", groups)

    def authors(self) -> Response:
        groups: dict[str, list[sqlite3.Row]] = {}
        for row in self._rows():
            for author in split_authors(row["author"]):
                groups.setdefault(author, []).append(row)
        name = self.request.query_params.get("name")
        if name:
            return self._books("/authors", name, groups.get(name, []), name=name)
        return self._groups("/authors", "Authors", groups)

    def opensearch(self) -> Response:
        body = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<OpenSearchDescription xmlns="http://a9.com/-/spec/opensearch/1.1/">'
            "<ShortName>Nightstand</ShortName><Description>Search your books</Description>"
            f"<InputEncoding>UTF-8</InputEncoding><Url type={quoteattr(ACQUISITION)}"
            f" template={quoteattr(self.base + '/search?q={searchTerms}')}/>"
            "</OpenSearchDescription>"
        )
        return Response(body, media_type=OPENSEARCH)

    def _item(self, item_id: str) -> sqlite3.Row:
        rows = self._rows("AND i.id = ?", (int(item_id),)) if re.fullmatch(r"\d{1,15}", item_id) else []
        if not rows:
            raise ApiError(404, "NOT_FOUND", "Not found.")
        return rows[0]

    def cover(self, item_id: str) -> Response:
        width = 320 if self.request.query_params.get("w") == "320" else 1200
        data = covers.render(self.store, self._item(item_id), width, width * 2, grey=False)
        return Response(data, media_type="image/jpeg", headers={"Cache-Control": "private"})

    def download(self, item_id: str, format: str) -> Response:
        return stored_file(self.db, self.store, self._item(item_id), format, self.request)


def stored_file(
    db: Database, store: ArtifactStore, item: sqlite3.Row, format: str, request: Request
) -> Response:
    """The stored bytes of a library item. `epub` is the original; `kepub` is the Kobo file."""
    sha = item["kobo_sha"] if format == "kepub" else item["original_sha"]
    with db.read() as conn:
        row = conn.execute("SELECT * FROM artifacts WHERE sha256 = ?", (sha,)).fetchone()
    if format == "kepub" and row["format"] != "kepub":
        raise ApiError(404, "NO_KEPUB", "This book has no KEPUB file.")
    try:
        return FileDownload(
            store.path(row["path"]), row["size_bytes"], sha, item["title"], request
        )
    except FileDamaged:
        raise ApiError(503, "FILE_DAMAGED", "The stored file is damaged.") from None


@router.api_route("/opds", methods=["GET", "HEAD"])
@router.api_route("/opds/{path:path}", methods=["GET", "HEAD"])
def opds(
    request: Request,
    settings: Annotated[Settings, Depends(get_settings)],
    db: Annotated[Database, Depends(get_db)],
    store: Annotated[ArtifactStore, Depends(get_store)],
    path: str = "",
) -> Response:
    auth, base = get_auth(request), f"{settings.public_base_url}/opds"
    first, _, rest = path.partition("/")
    if TOKEN_RE.fullmatch(first):
        user: User | None = auth.user_for_token("opds", first, request)
        base, path = f"{base}/{quote(first)}", rest
    else:
        user = auth.basic_user(request)
    if user is None:
        raise ApiError(
            401,
            "SIGN_IN",
            "Sign in with your name and PIN.",
            headers={"WWW-Authenticate": 'Basic realm="Nightstand", charset="UTF-8"'},
        )
    return Catalog(base, user, request, db, store).answer(path)
