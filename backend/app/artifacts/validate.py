"""EPUB checks of section 3.5. Nothing is ever extracted to disk."""

from __future__ import annotations

import html
import posixpath
import re
import unicodedata
import zipfile
import zlib
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from typing import Literal
from urllib.parse import unquote
from xml.etree.ElementTree import Element, ParseError

from defusedxml import DefusedXmlException
from defusedxml.ElementTree import fromstring
from rapidfuzz import fuzz

MIMETYPE = b"application/epub+zip"
MAX_ENTRIES = 10_000
MAX_UNCOMPRESSED = 1024**3
MAX_XML = 20 * 1024**2
MAX_COVER = 30 * 1024**2
SAMPLE_CHARS = 15_000
SAMPLE_WARNING = "This may be a sample"

# Font obfuscation is not DRM. Every other algorithm in `encryption.xml` is.
FONT_ALGORITHMS = frozenset(
    {"http://www.idpf.org/2008/embedding", "http://ns.adobe.com/pdf/enc#RC"}
)

Reason = Literal["BAD_FILE", "DRM", "WRONG_BOOK"]


class InvalidBook(Exception):
    """The file cannot be used. `code` is a job reason code of section 3.3."""

    def __init__(self, code: Reason, message: str) -> None:
        super().__init__(message)
        self.code: Reason = code
        self.message = message


@dataclass(frozen=True)
class Expected:
    """The wanted work, for the identity check."""

    title: str
    authors: Sequence[str] = ()


@dataclass
class BookInfo:
    title: str
    authors: list[str]
    language: str = "en"
    description: str | None = None
    publisher: str | None = None
    published: str | None = None
    series_name: str | None = None
    series_position: float | None = None
    isbn13: list[str] = field(default_factory=list)
    fixed_layout: bool = False
    is_kepub: bool = False
    text_chars: int = 0
    cover: bytes | None = None
    warnings: list[str] = field(default_factory=list)

    @property
    def author(self) -> str:
        """All authors in one string. `split_authors` is the reverse."""
        return " & ".join(self.authors) or "Unknown author"


def split_authors(author: str) -> list[str]:
    return [name.strip() for name in author.split(" & ") if name.strip()] or [author]


def _bad(message: str) -> InvalidBook:
    return InvalidBook("BAD_FILE", message)


# -- ZIP container -----------------------------------------------------------------------------


def _check_name(name: str) -> None:
    parts = name.replace("\\", "/").split("/")
    if (
        not name
        or name.startswith(("/", "\\"))
        or ".." in parts
        or re.match(r"[A-Za-z]:", name)
        or "\0" in name
    ):
        raise _bad("The file contains an unsafe path.")


def _open_zip(path: Path) -> zipfile.ZipFile:
    with path.open("rb") as file:
        if file.read(2) != b"PK":
            raise _bad("This is not an EPUB file.")
    try:
        return zipfile.ZipFile(path)
    except (zipfile.BadZipFile, OSError, ValueError, NotImplementedError) as error:
        raise _bad("The file is damaged or incomplete.") from error


def _check_entries(archive: zipfile.ZipFile) -> None:
    """Limits first, because they are cheap; then read each entry to check its CRC."""
    entries = archive.infolist()
    if len(entries) > MAX_ENTRIES:
        raise _bad("The file has too many entries.")
    if sum(entry.file_size for entry in entries) > MAX_UNCOMPRESSED:
        raise _bad("The file is too large when unpacked.")
    for entry in entries:
        _check_name(entry.filename)
        if entry.flag_bits & 0x1:
            raise _bad("The file is locked with a password.")
    try:
        # `testzip` never reads more than the declared size, which is checked above.
        damaged = archive.testzip()
    except (zipfile.BadZipFile, zlib.error, EOFError, OSError, NotImplementedError) as error:
        raise _bad("The file is damaged or incomplete.") from error
    except Exception as error:  # lzma and bz2 have their own error types
        raise _bad("The file is damaged or incomplete.") from error
    if damaged:
        raise _bad("The file is damaged: a checksum does not match.")


def _mimetype_ok(archive: zipfile.ZipFile) -> bool:
    entries = archive.infolist()
    first = entries[0] if entries else None
    return (
        first is not None
        and first.filename == "mimetype"
        and first.header_offset == 0
        and first.compress_type == zipfile.ZIP_STORED
        and archive.read(first) == MIMETYPE
    )


def _repair_container(archive: zipfile.ZipFile, target: Path) -> None:
    """Write the same entries again, with a correct `mimetype` entry first."""
    stamp = (1980, 1, 1, 0, 0, 0)
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as out:
        out.writestr(zipfile.ZipInfo("mimetype", stamp), MIMETYPE, zipfile.ZIP_STORED)
        for entry in archive.infolist():
            if entry.filename == "mimetype" or entry.is_dir():
                continue
            copy = zipfile.ZipInfo(entry.filename, stamp)
            stored = entry.compress_type == zipfile.ZIP_STORED
            copy.compress_type = zipfile.ZIP_STORED if stored else zipfile.ZIP_DEFLATED
            copy.file_size = entry.file_size
            with archive.open(entry) as source, out.open(copy, "w") as sink:
                while chunk := source.read(1 << 20):
                    sink.write(chunk)


def _ensure_mimetype(path: Path) -> None:
    """Repair the container once, in place, when only the `mimetype` entry is wrong."""
    with _open_zip(path) as archive:
        _check_entries(archive)
        if _mimetype_ok(archive):
            return
        if "mimetype" in archive.namelist():
            found = archive.read("mimetype")[:200].removeprefix(b"\xef\xbb\xbf").strip().lower()
            if found not in (MIMETYPE, b""):
                raise _bad("This ZIP file is not an EPUB.")
        temp = path.with_name(path.name + ".repair")
        try:
            _repair_container(archive, temp)
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)


# -- XML ---------------------------------------------------------------------------------------


def _local(tag: object) -> str:
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def _find_all(root: Element, name: str) -> Iterator[Element]:
    return (node for node in root.iter() if _local(node.tag) == name)


def _text(node: Element | None) -> str:
    return " ".join("".join(node.itertext()).split()) if node is not None else ""


def _parse(archive: zipfile.ZipFile, name: str) -> Element:
    try:
        entry = archive.getinfo(name)
    except KeyError as error:
        raise _bad(f"The file has no {posixpath.basename(name)}.") from error
    if entry.file_size > MAX_XML:
        raise _bad(f"{posixpath.basename(name)} is too large.")
    try:
        return fromstring(archive.read(entry))
    except (ParseError, DefusedXmlException, ValueError, LookupError) as error:
        raise _bad(f"{posixpath.basename(name)} cannot be read.") from error


def _resolve(base: str, href: str) -> str:
    path = posixpath.normpath(posixpath.join(base, unquote(href.split("#", 1)[0])))
    _check_name(path)
    return path


# -- DRM ---------------------------------------------------------------------------------------


def _check_drm(archive: zipfile.ZipFile) -> None:
    names = {name.lower(): name for name in archive.namelist()}
    locked = InvalidBook("DRM", "This copy is locked with DRM.")
    if any(f"meta-inf/{name}" in names for name in ("rights.xml", "sinf.xml", "license.lcpl")):
        raise locked
    encryption = names.get("meta-inf/encryption.xml")
    if encryption is None:
        return
    for item in _find_all(_parse(archive, encryption), "EncryptedData"):
        methods = [m for m in item if _local(m.tag) == "EncryptionMethod"]
        if not methods or any(m.get("Algorithm") not in FONT_ALGORITHMS for m in methods):
            raise locked


# -- Text --------------------------------------------------------------------------------------

MAX_SPINE_BYTES = 20 * 1024 * 1024
_IMAGE = re.compile(rb"<(?:\w+:)?(?:img|image|svg)\b", re.IGNORECASE)
_KOBO_SPAN = re.compile(rb"class\s*=\s*[\"'][^\"']*\bkoboSpan\b")


class _TextCounter(HTMLParser):
    """Linear-time text counter that ignores <head>, <script>, <style>, and comments."""

    SKIP = frozenset({"head", "script", "style"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.skipping = 0
        self.count = 0

    def handle_starttag(self, tag: str, attrs: object) -> None:
        if tag in self.SKIP:
            self.skipping += 1

    def handle_endtag(self, tag: str) -> None:
        if tag in self.SKIP:
            self.skipping = max(0, self.skipping - 1)

    def handle_data(self, data: str) -> None:
        if not self.skipping:
            self.count += sum(len(part) for part in data.split())


def _count_text(raw: bytes) -> int:
    encoding = "utf-16" if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else "utf-8"
    parser = _TextCounter()
    parser.feed(raw.decode(encoding, "replace"))
    parser.close()
    return parser.count


# -- Identity ----------------------------------------------------------------------------------


def _fold(text: str) -> str:
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c)).casefold()
    return " ".join(re.sub(r"[^\w ]+", " ", text.replace("&", " and ")).split())


def _title_forms(title: str) -> set[str]:
    """The full title, and the title without a subtitle, brackets, or a leading article."""
    bare = re.sub(r"\([^)]*\)|\[[^\]]*\]", " ", title)
    short = re.split(r":| [-\u2013\u2014] ", bare, maxsplit=1)[0]
    forms = {re.sub(r"^(the|a|an) ", "", _fold(form)) for form in (title, bare, short)}
    return forms - {""}


def title_similarity(a: str, b: str) -> float:
    return max(
        (fuzz.ratio(x, y) for x in _title_forms(a) for y in _title_forms(b)),
        default=0.0,
    )


def _name_tokens(name: str) -> list[str]:
    last, comma, first = name.partition(",")
    return _fold(f"{first} {last}" if comma else name).split()


def same_author(a: str, b: str) -> bool:
    """Compare names such as `Austen, Jane`, `J. Austen` and `Jane Austen`."""
    x, y = _name_tokens(a), _name_tokens(b)
    if not x or not y:
        return False
    if x[-1] == y[-1] and x[0][0] == y[0][0]:
        return True
    return fuzz.token_sort_ratio(" ".join(x), " ".join(y)) >= 80


_UNKNOWN_AUTHOR = {"", "unknown", "unknown author", "various", "anonymous"}


def _check_identity(info: BookInfo, expected: Expected) -> None:
    found = [name for name in info.authors if _fold(name) not in _UNKNOWN_AUTHOR]
    wanted = [name for name in expected.authors if _fold(name) not in _UNKNOWN_AUTHOR]
    wrong_author = bool(found and wanted) and not any(
        same_author(a, b) for a in found for b in wanted
    )
    if title_similarity(info.title, expected.title) < 60 or wrong_author:
        raise InvalidBook("WRONG_BOOK", f"The file is \u201c{info.title}\u201d by {info.author}.")


# -- Description HTML --------------------------------------------------------------------------


class _Sanitizer(HTMLParser):
    KEEP = frozenset({"p", "br", "b", "i", "em", "strong"})
    DROP = frozenset({"script", "style", "head", "title", "iframe", "object"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.open: list[str] = []
        self.dropping = 0

    def handle_starttag(self, tag: str, attrs: object) -> None:
        if tag in self.DROP:
            self.dropping += 1
        elif tag in self.KEEP and not self.dropping:
            self.out.append(f"<{tag}>")
            if tag != "br":
                self.open.append(tag)

    def handle_startendtag(self, tag: str, attrs: object) -> None:
        if tag == "br" and not self.dropping:
            self.out.append("<br>")

    def handle_endtag(self, tag: str) -> None:
        if tag in self.DROP:
            self.dropping = max(0, self.dropping - 1)
        elif tag in self.open and not self.dropping:
            while (last := self.open.pop()) != tag:
                self.out.append(f"</{last}>")
            self.out.append(f"</{tag}>")

    def handle_data(self, data: str) -> None:
        if not self.dropping:
            self.out.append(html.escape(data, quote=False))


def sanitize_html(text: str | None) -> str | None:
    """Keep only `p, br, b, i, em, strong`, with no attributes."""
    if not text:
        return None
    parser = _Sanitizer()
    parser.feed(text)
    parser.close()
    clean = "".join(parser.out + [f"</{tag}>" for tag in reversed(parser.open)]).strip()
    return clean or None


# -- Package document --------------------------------------------------------------------------


def _isbn13(value: str) -> str | None:
    digits = re.sub(r"[^0-9Xx]", "", value)
    if len(digits) == 10:
        core = "978" + digits[:9]
        if not core.isdigit():
            return None
        check = (10 - sum(int(d) * (1, 3)[i % 2] for i, d in enumerate(core))) % 10
        return core + str(check)
    if len(digits) == 13 and digits.isdigit() and digits.startswith(("978", "979")):
        valid = sum(int(d) * (1, 3)[i % 2] for i, d in enumerate(digits)) % 10 == 0
        return digits if valid else None
    return None


def _to_position(value: str | None) -> float | None:
    try:
        number = float(value or "")
    except ValueError:
        return None
    return number if 0 <= number < 100_000 else None


def _series(metas: list[Element]) -> tuple[str | None, float | None]:
    old = {m.get("name"): m.get("content") for m in metas if m.get("name")}
    if name := (old.get("calibre:series") or "").strip():
        return name, _to_position(old.get("calibre:series_index"))
    for meta in metas:
        if meta.get("property") != "belongs-to-collection" or not _text(meta):
            continue
        refined = {
            m.get("property"): _text(m)
            for m in metas
            if meta.get("id") and m.get("refines") == f"#{meta.get('id')}"
        }
        if refined.get("collection-type", "series") == "series":
            return _text(meta), _to_position(refined.get("group-position"))
    return None, None


def _read_info(root: Element) -> BookInfo:
    metadata = next(_find_all(root, "metadata"), None)
    if metadata is None:
        raise _bad("The book has no metadata.")
    metas = list(_find_all(metadata, "meta"))
    roles = {
        m.get("refines"): _text(m) for m in metas if m.get("property") == "role" and _text(m)
    }

    def values(name: str) -> list[str]:
        return [text for node in _find_all(metadata, name) if (text := _text(node))]

    authors: list[str] = []
    for node in _find_all(metadata, "creator"):
        role = next((v for k, v in node.attrib.items() if _local(k) == "role"), None)
        role = role or roles.get(f"#{node.get('id')}") or "aut"
        name = _text(node)
        if name and role == "aut" and name not in authors:
            authors.append(name)
    series_name, series_position = _series(metas)
    language = (values("language") or ["en"])[0].replace("_", "-").lower()
    isbns = [isbn for v in values("identifier") if "isbn" in v.lower() or len(v) < 20
             if (isbn := _isbn13(v))]
    layouts = [_text(m) for m in metas if m.get("property") == "rendition:layout"]
    return BookInfo(
        title=(values("title") or ["Untitled"])[0],
        authors=authors or values("creator")[:1],
        language=language if re.fullmatch(r"[a-z]{2,3}(-[a-z0-9]+)*", language) else "en",
        description=sanitize_html((values("description") or [None])[0]),
        publisher=(values("publisher") or [None])[0],
        published=(values("date") or [None])[0],
        series_name=series_name,
        series_position=series_position,
        isbn13=list(dict.fromkeys(isbns)),
        fixed_layout="pre-paginated" in layouts,
    )


def _read_cover(archive: zipfile.ZipFile, root: Element, base: str) -> bytes | None:
    items = list(_find_all(root, "item"))
    cover_id = next(
        (m.get("content") for m in _find_all(root, "meta") if m.get("name") == "cover"), None
    )
    ranked = [i for i in items if "cover-image" in (i.get("properties") or "").split()]
    ranked += [i for i in items if cover_id and cover_id in (i.get("id"), i.get("href"))]
    for item in ranked:
        kind = item.get("media-type") or ""
        if not kind.startswith("image/") or "svg" in kind:
            continue
        try:
            entry = archive.getinfo(_resolve(base, item.get("href") or ""))
        except (KeyError, InvalidBook):
            continue
        if entry.file_size <= MAX_COVER:
            return archive.read(entry)
    return None


def _read_spine(archive: zipfile.ZipFile, root: Element, base: str) -> list[str]:
    manifest = {i.get("id"): i.get("href") for i in _find_all(root, "item")}
    names = set(archive.namelist())
    spine: list[str] = []
    for itemref in _find_all(root, "itemref"):
        href = manifest.get(itemref.get("idref"))
        if not href or (name := _resolve(base, href)) not in names:
            raise _bad("A chapter is missing from the file.")
        spine.append(name)
    if not spine:
        raise _bad("The book has no chapters.")
    return spine


def validate_epub(path: Path, expected: Expected | None = None) -> BookInfo:
    """Check a file and read its metadata. Raises `InvalidBook`.

    `path` must be a private working copy: a wrong `mimetype` entry is repaired in place.
    """
    try:
        _ensure_mimetype(path)
        with _open_zip(path) as archive:
            return _validate_book(archive, expected)
    except (zipfile.BadZipFile, zlib.error, EOFError, NotImplementedError, RecursionError) as error:
        raise _bad("The file is damaged or incomplete.") from error


def _validate_book(archive: zipfile.ZipFile, expected: Expected | None) -> BookInfo:
    container = _parse(archive, "META-INF/container.xml")
    package = next(
        (r.get("full-path") for r in _find_all(container, "rootfile") if r.get("full-path")), None
    )
    if not package:
        raise _bad("The file does not name a book inside it.")
    package = _resolve("", package)
    root = _parse(archive, package)
    if _local(root.tag) != "package":
        raise _bad("The book description cannot be read.")
    base = posixpath.dirname(package)

    # Before the text check, because locked text is noise.
    _check_drm(archive)

    info = _read_info(root)
    has_image = False
    for name in dict.fromkeys(_read_spine(archive, root, base)):
        entry = archive.getinfo(name)
        if entry.file_size > MAX_SPINE_BYTES:
            raise _bad("A chapter in this file is too large.")
        raw = archive.read(entry)
        info.text_chars += _count_text(raw)
        info.is_kepub = info.is_kepub or bool(_KOBO_SPAN.search(raw))
        has_image = has_image or bool(_IMAGE.search(raw))
    if info.text_chars == 0 and not (info.fixed_layout and has_image):
        raise _bad("The book has no text.")

    if expected is not None:
        _check_identity(info, expected)
    if info.text_chars < SAMPLE_CHARS and not info.fixed_layout:
        info.warnings.append(SAMPLE_WARNING)
    info.cover = _read_cover(archive, root, base)
    return info
