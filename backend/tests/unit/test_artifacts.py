"""Validation, conversion, and storage. All books are made here, so the tests work offline."""

from __future__ import annotations

import io
import os
import shutil
import stat
import struct
import time
import zipfile
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from app.artifacts import validate
from app.artifacts.convert import ConversionError, convert_to_kepub, kepubify_version
from app.artifacts.store import NO_KEPUB_WARNING, ArtifactStore, hash_file
from app.artifacts.validate import (
    SAMPLE_WARNING,
    Expected,
    InvalidBook,
    same_author,
    sanitize_html,
    title_similarity,
    validate_epub,
)
from app.auth import Auth
from app.config import Settings
from app.db import Database

KEPUBIFY = next(
    (
        path
        for path in (
            os.environ.get("KEPUBIFY_PATH"),
            "/tmp/kobo-precheck/kepubify",
            shutil.which("kepubify"),
        )
        if path and Path(path).is_file()
    ),
    None,
)
needs_kepubify = pytest.mark.skipif(KEPUBIFY is None, reason="kepubify is not installed")
REAL_BOOK = Path("/tmp/kobo-precheck/pride.epub")

CONTAINER = (
    '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container" version="1.0"><rootfiles>'
    '<rootfile full-path="OEBPS/book.opf" media-type="application/oebps-package+xml"/>'
    "</rootfiles></container>"
)
LONG_TEXT = "<p>It is a truth universally acknowledged, that a test needs words.</p>" * 400


def jpeg() -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (400, 600), "#884422").save(out, "JPEG")
    return out.getvalue()


def opf(title: str = "Fourth Wing", author: str = "Rebecca Yarros", extra: str = "") -> str:
    return (
        '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="id">'
        '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
        f'<dc:identifier id="id">9781649374042</dc:identifier><dc:title>{title}</dc:title>'
        f"<dc:creator>{author}</dc:creator><dc:language>en-US</dc:language>{extra}</metadata>"
        '<manifest><item id="c1" href="ch%201.xhtml" media-type="application/xhtml+xml"/>'
        '<item id="cov" href="cover.jpg" media-type="image/jpeg" properties="cover-image"/>'
        '</manifest><spine><itemref idref="c1"/></spine></package>'
    )


def entries(body: str = LONG_TEXT, **opf_args: str) -> dict[str, bytes | str]:
    return {
        "mimetype": "application/epub+zip",
        "META-INF/container.xml": CONTAINER,
        "OEBPS/book.opf": opf(**opf_args),
        "OEBPS/ch 1.xhtml": (
            '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>1</title></head>'
            f"<body>{body}</body></html>"
        ),
        "OEBPS/cover.jpg": jpeg(),
    }


def write(path: Path, files: dict[str, Any], *, stored_mimetype: bool = True) -> Path:
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in files.items():
            stored = name == "mimetype" and stored_mimetype
            archive.writestr(name, data, zipfile.ZIP_STORED if stored else zipfile.ZIP_DEFLATED)
    return path


@pytest.fixture
def book(tmp_path: Path) -> Path:
    return write(tmp_path / "book.epub", entries())


def refused(path: Path, code: str, expected: Expected | None = None) -> str:
    with pytest.raises(InvalidBook) as caught:
        validate_epub(path, expected)
    assert caught.value.code == code
    return caught.value.message


# -- Validation --------------------------------------------------------------------------------


def test_good_epub(book: Path) -> None:
    before = book.read_bytes()
    info = validate_epub(book, Expected("Fourth Wing", ["Rebecca Yarros"]))
    assert (info.title, info.authors, info.language) == ("Fourth Wing", ["Rebecca Yarros"], "en-us")
    assert info.isbn13 == ["9781649374042"]
    assert info.warnings == []
    assert info.cover == jpeg()
    assert not info.fixed_layout
    assert not info.is_kepub
    assert book.read_bytes() == before


@pytest.mark.parametrize(
    "data", [b"", b"<!DOCTYPE html><html>Thank you for your download</html>", b"PK", b"%PDF-1.7"]
)
def test_not_a_zip(tmp_path: Path, data: bytes) -> None:
    path = tmp_path / "book.epub"
    path.write_bytes(data)
    refused(path, "BAD_FILE")


def test_truncated(book: Path) -> None:
    book.write_bytes(book.read_bytes()[:-400])
    refused(book, "BAD_FILE")


def test_bad_crc(tmp_path: Path) -> None:
    path = tmp_path / "book.epub"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_STORED) as archive:
        for name, data in entries().items():
            archive.writestr(name, data)
    raw = path.read_bytes()
    assert raw.count(b"truth universally") == 400
    path.write_bytes(raw.replace(b"truth universally", b"truth universalli", 1))
    assert "checksum" in refused(path, "BAD_FILE")


@pytest.mark.parametrize(
    "missing", ["META-INF/container.xml", "OEBPS/book.opf", "OEBPS/ch 1.xhtml"]
)
def test_missing_part(tmp_path: Path, missing: str) -> None:
    files = entries()
    del files[missing]
    refused(write(tmp_path / "book.epub", files), "BAD_FILE")


@pytest.mark.parametrize("problem", ["compressed", "missing", "spaces", "last"])
def test_mimetype_is_repaired(tmp_path: Path, problem: str) -> None:
    files = entries()
    if problem == "missing":
        del files["mimetype"]
    elif problem == "spaces":
        files["mimetype"] = " application/epub+zip\r\n"
    elif problem == "last":
        files["mimetype"] = files.pop("mimetype")
    path = write(tmp_path / "book.epub", files, stored_mimetype=problem != "compressed")
    copy = Path(shutil.copy(path, tmp_path / "copy.epub"))
    assert validate_epub(path).title == "Fourth Wing"
    raw = path.read_bytes()
    assert raw[30:58] == b"mimetypeapplication/epub+zip"
    with zipfile.ZipFile(path) as archive:
        assert archive.testzip() is None
        assert archive.read("OEBPS/cover.jpg") == jpeg()
    validate_epub(path)
    assert path.read_bytes() == raw, "repaired only once"
    validate_epub(copy)
    assert copy.read_bytes() == raw, "the repair is deterministic"


def test_other_zip_is_refused(tmp_path: Path) -> None:
    files = {**entries(), "mimetype": "application/vnd.oasis.opendocument.text"}
    refused(write(tmp_path / "book.epub", files), "BAD_FILE")


def encryption(algorithm: str) -> str:
    return (
        '<encryption xmlns="urn:oasis:names:tc:opendocument:xmlns:container"'
        ' xmlns:enc="http://www.w3.org/2001/04/xmlenc#"><enc:EncryptedData>'
        f'<enc:EncryptionMethod Algorithm="{algorithm}"/><enc:CipherData>'
        '<enc:CipherReference URI="OEBPS/font.otf"/></enc:CipherData></enc:EncryptedData>'
        "</encryption>"
    )


@pytest.mark.parametrize(
    ("name", "data"),
    [
        ("META-INF/rights.xml", "<rights/>"),
        ("META-INF/sinf.xml", "<sinf/>"),
        ("META-INF/encryption.xml", encryption("http://www.w3.org/2001/04/xmlenc#aes128-cbc")),
    ],
)
def test_drm(tmp_path: Path, name: str, data: str) -> None:
    refused(write(tmp_path / "book.epub", {**entries(), name: data}), "DRM")


def test_drm_wins_over_unreadable_text(tmp_path: Path) -> None:
    files = {**entries(body=""), "META-INF/rights.xml": "<rights/>"}
    refused(write(tmp_path / "book.epub", files), "DRM")


@pytest.mark.parametrize(
    "algorithm", ["http://www.idpf.org/2008/embedding", "http://ns.adobe.com/pdf/enc#RC"]
)
def test_font_obfuscation_is_fine(tmp_path: Path, algorithm: str) -> None:
    files = {**entries(), "META-INF/encryption.xml": encryption(algorithm)}
    validate_epub(write(tmp_path / "book.epub", files))


@pytest.mark.parametrize("name", ["../evil.txt", "/etc/passwd", "a/../../b", "C:\\x", "..\\x"])
def test_path_traversal(tmp_path: Path, name: str) -> None:
    path = write(tmp_path / "book.epub", {**entries(), name: "x"})
    assert "unsafe" in refused(path, "BAD_FILE")


def test_opf_outside_the_book(tmp_path: Path) -> None:
    files = entries()
    files["META-INF/container.xml"] = CONTAINER.replace("OEBPS/book.opf", "../../etc/passwd")
    refused(write(tmp_path / "book.epub", files), "BAD_FILE")


def test_zip_bomb(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = write(tmp_path / "book.epub", {**entries(), "OEBPS/zeros": b"\0" * 5_000_000})
    monkeypatch.setattr(validate, "MAX_UNCOMPRESSED", 4_000_000)
    assert "too large" in refused(path, "BAD_FILE")


def test_zip_that_lies_about_its_size(tmp_path: Path) -> None:
    path = write(tmp_path / "book.epub", {**entries(), "OEBPS/zeros": b"\0" * 5_000_000})
    raw = bytearray(path.read_bytes())
    real, fake = struct.pack("<I", 5_000_000), struct.pack("<I", 10)
    assert raw.count(real) == 2
    path.write_bytes(bytes(raw).replace(real, fake))
    refused(path, "BAD_FILE")


def test_too_many_entries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(validate, "MAX_ENTRIES", 4)
    assert "too many" in refused(write(tmp_path / "book.epub", entries()), "BAD_FILE")


def test_xml_entity_attack(tmp_path: Path) -> None:
    files = entries()
    files["OEBPS/book.opf"] = '<!DOCTYPE p [<!ENTITY a "aaaa">]>' + opf(title="&a;")
    refused(write(tmp_path / "book.epub", files), "BAD_FILE")


def test_no_text_and_sample(tmp_path: Path) -> None:
    assert "no text" in refused(write(tmp_path / "a.epub", entries(body="<br/>")), "BAD_FILE")
    info = validate_epub(write(tmp_path / "b.epub", entries(body="<p>Chapter one.</p>")))
    assert info.warnings == [SAMPLE_WARNING]


def test_fixed_layout_pictures(tmp_path: Path) -> None:
    layout = '<meta property="rendition:layout">pre-paginated</meta>'
    files = entries(body='<img src="cover.jpg"/>', extra=layout)
    info = validate_epub(write(tmp_path / "book.epub", files))
    assert info.fixed_layout
    assert info.warnings == []


@pytest.mark.parametrize(
    ("title", "authors", "ok"),
    [
        ("Fourth Wing", ["Rebecca Yarros"], True),
        ("Fourth Wing (The Empyrean, #1)", ["Yarros, Rebecca"], True),
        ("Fourth Wing: Special Edition", ["R. Yarros"], True),
        ("Fourth Wing", [], True),
        ("Iron Flame", ["Rebecca Yarros"], False),
        ("Fourth Wing", ["Jane Austen"], False),
    ],
)
def test_identity(book: Path, title: str, authors: list[str], ok: bool) -> None:
    if ok:
        validate_epub(book, Expected(title, authors))
    else:
        assert "Rebecca Yarros" in refused(book, "WRONG_BOOK", Expected(title, authors))


def test_name_helpers() -> None:
    assert title_similarity("It", "It Ends with Us") < 60
    assert title_similarity("Les Misérables", "Les Miserables") == 100
    assert same_author("Gabriel García Márquez", "Marquez, Gabriel Garcia")
    assert not same_author("Stephen King", "Tabitha King")


def test_series_and_html(tmp_path: Path) -> None:
    extra = (
        '<meta name="calibre:series" content="The Empyrean"/>'
        '<meta name="calibre:series_index" content="1.5"/>'
        "<dc:description>&lt;p onclick='x'&gt;A &lt;b&gt;war&lt;/b&gt;"
        "&lt;script&gt;alert(1)&lt;/script&gt; college</dc:description>"
    )
    info = validate_epub(write(tmp_path / "book.epub", entries(extra=extra)))
    assert (info.series_name, info.series_position) == ("The Empyrean", 1.5)
    assert info.description == "<p>A <b>war</b> college</p>"
    assert sanitize_html("a < b & <a href='x'>c</a>") == "a &lt; b &amp; c"


# -- Conversion and storage --------------------------------------------------------------------


def make_store(tmp_path: Path, kepubify: str | None) -> tuple[ArtifactStore, Database]:
    settings = Settings(
        _env_file=None,
        data_dir=tmp_path / "data",
        drop_dir=tmp_path / "drop",
        kepubify_path=kepubify or "/nonexistent/kepubify",
    )
    db = Database(settings.db_path)
    db.migrate()
    with db.write() as conn:
        Auth(settings, db).create_user(conn, "Reader")
    return ArtifactStore(settings), db


def fake_tool(tmp_path: Path, script: str) -> str:
    tool = tmp_path / "kepubify"
    tool.write_text(
        f'#!/bin/sh\nif [ "$1" = --version ]; then echo "kepubify v9.9"; exit; fi\n{script}\n'
    )
    tool.chmod(0o755)
    return str(tool)


@needs_kepubify
def test_conversion_is_deterministic(book: Path, tmp_path: Path) -> None:
    assert KEPUBIFY
    one, two = tmp_path / "1.kepub.epub", tmp_path / "2.kepub.epub"
    for target in (one, two):
        assert convert_to_kepub(book, target, KEPUBIFY).startswith("kepubify ")
        time.sleep(1.1)
    assert hash_file(one) == hash_file(two)
    info = validate_epub(one)
    assert info.is_kepub
    assert info.title == "Fourth Wing"


@needs_kepubify
def test_import(book: Path, tmp_path: Path) -> None:
    before = book.read_bytes()
    store, db = make_store(tmp_path, KEPUBIFY)
    imported = store.import_book(book, Expected("Fourth Wing"))
    assert book.read_bytes() == before
    assert (imported.original.format, imported.kobo.format) == ("epub", "kepub")
    assert imported.warning is None
    for file in (imported.original, imported.kobo):
        path = store.root / file.path
        assert hash_file(path) == file.sha256
        assert path.name.startswith(file.sha256)
        assert path.parent.name == file.sha256[:2]
        assert path.stat().st_size == file.size_bytes
        assert stat.S_IMODE(path.stat().st_mode) == 0o444
    assert store.import_book(book) == imported, "importing twice changes nothing"
    assert list(store.incoming.iterdir()) == []

    # An existing KEPUB is stored as it is.
    again = store.import_book(store.root / imported.kobo.path)
    assert again.original == again.kobo
    assert again.kobo.sha256 == imported.kobo.sha256
    with db.write() as conn:
        store.commit_import(conn, 1, again)


@pytest.mark.skipif(not (KEPUBIFY and REAL_BOOK.is_file()), reason="no local Gutenberg book")
def test_import_real_book(tmp_path: Path) -> None:
    store, _ = make_store(tmp_path, KEPUBIFY)
    expected = Expected("Pride and Prejudice", ["Jane Austen"])
    imported = store.import_book(REAL_BOOK, expected)
    assert imported.kobo.format == "kepub"
    assert imported.original.sha256 == hash_file(REAL_BOOK)
    assert imported.cover_path


def test_fixed_layout_is_not_converted(tmp_path: Path) -> None:
    layout = '<meta property="rendition:layout">pre-paginated</meta>'
    path = write(tmp_path / "book.epub", entries(extra=layout))
    store, _ = make_store(tmp_path, KEPUBIFY)
    imported = store.import_book(path)
    assert imported.kobo == imported.original
    assert imported.kobo.fixed_layout
    assert imported.warning is None


@pytest.mark.parametrize("script", [None, "exit 1", 'echo broken > "$2"', "exit 0"])
def test_failed_conversion_serves_the_epub(book: Path, tmp_path: Path, script: str | None) -> None:
    store, _ = make_store(tmp_path, fake_tool(tmp_path, script) if script else None)
    imported = store.import_book(book)
    assert imported.kobo == imported.original
    assert imported.kobo.format == "epub"
    assert imported.warning == NO_KEPUB_WARNING


def test_conversion_timeout(book: Path, tmp_path: Path) -> None:
    tool = fake_tool(tmp_path, "exec sleep 30")
    assert kepubify_version(tool) == "kepubify 9.9"
    started = time.monotonic()
    with pytest.raises(ConversionError, match="longer"):
        convert_to_kepub(book, tmp_path / "x.kepub.epub", tool, timeout=0.3)
    assert time.monotonic() - started < 5


def test_replace_trash_and_purge(book: Path, tmp_path: Path) -> None:
    store, db = make_store(tmp_path, None)
    first = store.import_book(book)
    second = store.import_book(write(tmp_path / "b.epub", entries(title="Iron Flame")))
    file = store.root / first.kobo.path

    def item(item_id: int) -> Any:
        with db.read() as conn:
            return conn.execute("SELECT * FROM library_items WHERE id = ?", (item_id,)).fetchone()

    with db.write() as conn:
        a = store.commit_import(conn, 1, first)
        b = store.commit_import(conn, 1, first, title="Second copy")
    old_id = item(a)["kobo_uuid"]
    with db.write() as conn:
        store.commit_import(conn, 1, second, replaces_item_id=a)
    assert item(a)["title"] == "Fourth Wing"
    assert item(a)["file_generation"] == 2
    assert item(a)["kobo_uuid"] != old_id
    assert file.exists(), "another book still uses it"
    with db.write() as conn:
        store.commit_import(conn, 1, second, replaces_item_id=a)
    assert item(a)["file_generation"] == 2, "the same file again is not a new file"

    with db.write() as conn:
        store.delete_item(conn, item(b))
    assert not file.exists()
    assert (store.trash / file.name).exists()
    with db.write() as conn:
        assert store.purge(conn) == 0
        store.undelete_item(conn, item(b))
    assert hash_file(file) == first.kobo.sha256

    with db.write() as conn:
        store.delete_item(conn, item(b))
        conn.execute("UPDATE library_items SET deleted_at = 1 WHERE id = ?", (b,))
    os.utime(store.trash / file.name, (1, 1))
    with db.write() as conn:
        assert store.purge(conn) == 1
        assert conn.execute("SELECT COUNT(*) FROM kobo_tombstones").fetchone()[0] == 2
    assert not (store.trash / file.name).exists()
    assert (store.root / second.kobo.path).exists()


def test_integrity_check(book: Path, tmp_path: Path) -> None:
    store, db = make_store(tmp_path, None)
    imported = store.import_book(book)
    with db.write() as conn:
        store.commit_import(conn, 1, imported)
    path, sha = store.root / imported.kobo.path, imported.kobo.sha256
    good = path.read_bytes()
    path.chmod(0o644)
    path.write_bytes(good[:-1] + b"X")  # the same size, so only the hash shows it
    assert store.is_intact(imported.kobo.path, len(good))
    with db.write() as conn:
        assert not store.recheck(conn, sha)
        assert conn.execute("SELECT damaged_at FROM library_items").fetchone()[0]
    assert store.import_book(book) == imported, "a new import repairs the file"
    with db.write() as conn:
        assert store.recheck(conn, sha)
        assert conn.execute("SELECT damaged_at FROM library_items").fetchone()[0] is None


def test_unclosed_tags_validate_in_linear_time(tmp_path: Path) -> None:
    """H1 regression: crafted unclosed <head/<style/<!-- markers must not cause quadratic stall."""
    hostile = (
        "<html><body><p>Readable chapter text.</p>"
        + ("<head " * 25_000)
        + ("<!-- " * 10_000)
        + "</body></html>"
    )
    path = write(tmp_path / "hostile.epub", entries(body=hostile))
    started = time.monotonic()
    info = validate_epub(path)
    elapsed = time.monotonic() - started
    assert elapsed < 1.5, f"validation took too long: {elapsed:.2f}s"
    assert info.text_chars > 0


def test_oversized_spine_chapter_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """H1 regression: chapters exceeding MAX_SPINE_BYTES fail cleanly before full read."""
    import app.artifacts.validate as validate_mod

    monkeypatch.setattr(validate_mod, "MAX_SPINE_BYTES", 512)
    big = "<html><body><p>" + ("word " * 400) + "</p></body></html>"
    path = write(tmp_path / "big.epub", entries(body=big))
    with pytest.raises(InvalidBook) as exc:
        validate_epub(path)
    assert exc.value.code == "BAD_FILE"
