"""Book covers as plain baseline JPEG files (section 5.7)."""

from __future__ import annotations

import io
import sqlite3
import textwrap
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from app.artifacts.store import ArtifactStore, write_atomic

MAX_PX = 2000
QUALITY = 85
_PALETTE = ("#1f4e5f", "#6b3a3a", "#3f5132", "#4a3f63", "#7a5a24", "#2f3e55")


def book_id_of(image_id: str) -> str:
    """`<uuid>-<cover_rev>` to `<uuid>`."""
    head, _, revision = image_id.rpartition("-")
    return head if len(image_id) > 36 and revision.isdigit() else image_id


def find_item(conn: sqlite3.Connection, user_id: int, image_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM library_items WHERE user_id = ? AND kobo_uuid = ? AND deleted_at IS NULL",
        (user_id, book_id_of(image_id)),
    ).fetchone()


def typographic_cover(title: str, author: str) -> Image.Image:
    """For a book with no cover image."""
    color = _PALETTE[sum(title.encode()) % len(_PALETTE)]
    image = Image.new("RGB", (1200, 1800), color)
    draw = ImageDraw.Draw(image)
    draw.rectangle((70, 70, 1130, 1730), outline="#f4efe6", width=4)
    title_font = ImageFont.load_default(104)
    lines = textwrap.wrap(title, 18)[:8] or ["Untitled"]
    draw.multiline_text(
        (600, 720), "\n".join(lines), fill="#f4efe6", font=title_font, anchor="mm",
        align="center", spacing=24,
    )  # fmt: skip
    names = "\n".join(textwrap.wrap(author, 32)[:3])
    draw.multiline_text(
        (600, 1560), names, fill="#f4efe6", font=ImageFont.load_default(56), anchor="mm",
        align="center", spacing=14,
    )  # fmt: skip
    return image


def _source(store: ArtifactStore, item: sqlite3.Row) -> Image.Image:
    if item["cover_path"]:
        try:
            with Image.open(store.root / item["cover_path"]) as image:
                return image.convert("RGB")
        except OSError:
            pass
    return typographic_cover(item["title"], item["author"])


def render(store: ArtifactStore, item: sqlite3.Row, width: int, height: int, grey: bool) -> bytes:
    """Fit inside the box, never enlarge, and keep the result on disk."""
    width, height = (min(max(size, 1), MAX_PX) for size in (width, height))
    name = f"{item['cover_rev']}-{width}x{height}-{'grey' if grey else 'rgb'}.jpg"
    cached: Path = store.covers / "kobo" / item["kobo_uuid"] / name
    try:
        return cached.read_bytes()
    except FileNotFoundError:
        pass
    image = _source(store, item)
    image.thumbnail((width, height), Image.Resampling.LANCZOS)
    if grey:
        image = image.convert("L")
    out = io.BytesIO()
    image.save(out, "JPEG", quality=QUALITY, progressive=False)
    write_atomic(cached, out.getvalue())
    for old in cached.parent.glob("*.jpg"):
        if not old.name.startswith(f"{item['cover_rev']}-"):
            old.unlink(missing_ok=True)
    return out.getvalue()
