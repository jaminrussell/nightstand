"""Same-origin covers: fetch from known hosts, resize, keep on disk, or draw a plain cover."""

from __future__ import annotations

import asyncio
import hashlib
import io
import logging
import os
import re
import tempfile
import time
from collections.abc import Callable, Collection
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import httpx
from PIL import Image, ImageDraw, ImageFont, ImageOps

log = logging.getLogger(__name__)

WIDTHS = (160, 320, 640, 1200)
ALLOWED_HOSTS = frozenset(
    {f"is{n}-ssl.mzstatic.com" for n in range(1, 6)}
    | {"covers.openlibrary.org", "books.google.com", "assets.hardcover.app"}
)
MAX_BYTES = 15 * 1024 * 1024
MAX_PIXELS = 40_000_000
MAX_REDIRECTS = 3
FAILURE_SECONDS = 600.0
_FORMATS = ("JPEG", "PNG", "WEBP", "GIF")

PAPER, RULE, INK, INK_2 = "#F1ECE3", "#E4DCD0", "#1C1917", "#57504A"


class CoverRejected(Exception):
    """The URL is not one that this server fetches, or the answer is not a usable picture."""


@dataclass(frozen=True)
class Cover:
    body: bytes
    generated: bool

    @property
    def etag(self) -> str:
        return f'"{hashlib.sha256(self.body).hexdigest()[:32]}"'


def _host_allowed(host: str | None, hosts: Collection[str]) -> bool:
    if not host:
        return False
    if host in hosts:
        return True
    return any(
        rule.startswith(".") and (host == rule[1:] or host.endswith(rule))
        for rule in hosts
    )


def check_cover_url(url: str, hosts: Collection[str] = ALLOWED_HOSTS) -> str:
    """Return the URL if it is plain https to a known host (or explicit dot-suffix rule)."""
    if re.search(r"[\s\\\x00-\x1f]", url):
        raise CoverRejected("bad characters in the URL")
    try:
        parts = urlsplit(url)
        host, port = parts.hostname, parts.port
    except ValueError as error:
        raise CoverRejected("bad URL") from error
    if parts.scheme != "https" or port not in (None, 443) or "@" in parts.netloc:
        raise CoverRejected("only plain https is allowed")
    if not _host_allowed(host, hosts):
        raise CoverRejected(f"host is not allowed: {host}")
    return url


class CoverService:
    """`redirect_hosts` are extra hosts that a known host may redirect to. Empty by default."""

    def __init__(
        self,
        folder: str | Path,
        client: httpx.AsyncClient,
        *,
        redirect_hosts: Collection[str] = (),
        clock: Callable[[], float] = time.monotonic,
    ):
        self._folder, self._client, self._clock = Path(folder), client, clock
        self._redirects = ALLOWED_HOSTS | set(redirect_hosts)
        self._locks: dict[str, tuple[asyncio.Lock, int]] = {}
        self._failed: dict[str, float] = {}
        self._slots = asyncio.Semaphore(8)

    async def get(self, url: str | None, width: int, title: str, author: str) -> Cover:
        """The cover at `width`, or a typeset cover when there is no usable picture."""
        if width not in WIDTHS:
            raise ValueError(f"width must be one of {WIDTHS}")
        if url:
            try:
                return Cover(await self._fetched(url, width), generated=False)
            except (CoverRejected, httpx.HTTPError, TimeoutError, OSError) as error:
                log.info("cover not available (%s): %s", urlsplit(url).hostname, error)
        return Cover(await asyncio.to_thread(draw_cover, title, author, width), generated=True)

    def has(self, url: str) -> bool:
        return self._path(url, "original").is_file()

    def _path(self, url: str, name: str) -> Path:
        digest = hashlib.sha256(url.encode()).hexdigest()
        return self._folder / digest[:2] / f"{digest}-{name}"

    async def _fetched(self, url: str, width: int) -> bytes:
        check_cover_url(url)
        target, original = self._path(url, f"{width}.jpg"), self._path(url, "original")
        cached = await asyncio.to_thread(_read, target)
        if cached is not None:
            return cached
        # One download for one picture, even when a page asks for several sizes at once.
        lock, users = self._locks.get(url, (asyncio.Lock(), 0))
        self._locks[url] = (lock, users + 1)
        try:
            async with lock:
                source = await asyncio.to_thread(_read, original)
                if source is None:
                    source = await self._download(url)
                    await asyncio.to_thread(_write, original, source)
                body = await asyncio.to_thread(resize, source, width)
                await asyncio.to_thread(_write, target, body)
                return body
        finally:
            lock, users = self._locks[url]
            if users <= 1:
                del self._locks[url]
            else:
                self._locks[url] = (lock, users - 1)

    async def _download(self, url: str) -> bytes:
        if self._failed.get(url, 0.0) > self._clock():
            raise CoverRejected("it failed a short time ago")
        try:
            async with self._slots, asyncio.timeout(10):
                body = await self._follow(url)
            await asyncio.to_thread(check_picture, body)
            self._failed.pop(url, None)
            return body
        except (CoverRejected, httpx.HTTPError, TimeoutError):
            if len(self._failed) > 5000:
                self._failed.clear()
            self._failed[url] = self._clock() + FAILURE_SECONDS
            raise

    async def _follow(self, url: str) -> bytes:
        """Follow redirects by hand, because each hop must pass the host check."""
        hosts: Collection[str] = ALLOWED_HOSTS
        for _ in range(MAX_REDIRECTS + 1):
            check_cover_url(url, hosts)
            timeout = httpx.Timeout(8.0, connect=2.0)
            async with self._client.stream(
                "GET", url, follow_redirects=False, timeout=timeout
            ) as response:
                if response.is_redirect:
                    url = urljoin(url, response.headers.get("location", ""))
                    hosts = self._redirects
                    continue
                if response.status_code != 200:
                    raise CoverRejected(f"HTTP {response.status_code}")
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    body += chunk
                    if len(body) > MAX_BYTES:
                        raise CoverRejected("the picture is too large")
                return bytes(body)
        raise CoverRejected("too many redirects")


# --------------------------------------------------------------------------- files and pictures


def _read(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _write(path: Path, body: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temp = tempfile.mkstemp(dir=path.parent, prefix=".cover-")
    try:
        with os.fdopen(handle, "wb") as file:
            file.write(body)
        Path(temp).replace(path)
    except BaseException:
        Path(temp).unlink(missing_ok=True)
        raise


def check_picture(body: bytes) -> None:
    """Look at the content, not at the content type. Reject 1x1 "no cover" pictures."""
    try:
        with Image.open(io.BytesIO(body), formats=_FORMATS) as image:
            width, height = image.size
            if width < 40 or height < 40:
                raise CoverRejected("the picture is a placeholder")
            if width * height > MAX_PIXELS:
                raise CoverRejected("the picture has too many pixels")
            image.load()
    except CoverRejected:
        raise
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as error:
        raise CoverRejected("the answer is not a picture") from error


def resize(body: bytes, width: int) -> bytes:
    """An RGB JPEG that is `width` wide. A smaller picture keeps its size."""
    with Image.open(io.BytesIO(body), formats=_FORMATS) as source:
        image = ImageOps.exif_transpose(source)
        if image.mode in ("RGBA", "LA", "P", "PA"):
            image = image.convert("RGBA")
            backing = Image.new("RGBA", image.size, "#FFFFFF")
            image = Image.alpha_composite(backing, image)
        image = image.convert("RGB")
        if image.width > width:
            height = max(1, round(image.height * width / image.width))
            image = image.resize((width, height), Image.Resampling.LANCZOS)
        return _jpeg(image)


def _jpeg(image: Image.Image) -> bytes:
    out = io.BytesIO()
    image.save(out, "JPEG", quality=85, optimize=True, progressive=True)
    return out.getvalue()


# --------------------------------------------------------------------------- typeset cover

_FONT_FOLDERS = ("/usr/share/fonts/truetype", "/usr/share/fonts/TTF", "/usr/share/fonts")
_SERIF = ("DejaVuSerif.ttf", "LiberationSerif-Regular.ttf", "NotoSerif-Regular.ttf")


@lru_cache(maxsize=1)
def _serif_path() -> str | None:
    for folder in map(Path, _FONT_FOLDERS):
        for name in _SERIF:
            found = next(folder.rglob(name), None) if folder.is_dir() else None
            if found:
                return str(found)
    return None


@lru_cache(maxsize=64)
def _font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    path = _serif_path()
    # The Pillow font is the last resort, for a container with no fonts.
    return ImageFont.truetype(path, size) if path else ImageFont.load_default(size)


def _lines(draw: ImageDraw.ImageDraw, text: str, size: int, width: float) -> list[str] | None:
    """Wrap by words. None when one word is wider than the cover."""
    lines: list[str] = []
    for word in text.split():
        if draw.textlength(word, font=_font(size)) > width:
            return None
        joined = f"{lines[-1]} {word}" if lines else word
        if lines and draw.textlength(joined, font=_font(size)) <= width:
            lines[-1] = joined
        else:
            lines.append(word)
    return lines


def _fit(
    draw: ImageDraw.ImageDraw, text: str, sizes: range, width: float, height: float
) -> tuple[list[str], int]:
    """The largest size that fits. At the smallest size, cut the text with an ellipsis."""
    for size in sizes:
        lines = _lines(draw, text, size, width)
        if lines is not None and len(lines) * size * 1.22 <= height:
            return lines, size
    size = sizes[-1]
    lines = _lines(draw, text, size, width)
    if lines is None:  # one very long word: break it where the line is full
        lines = [""]
        for char in text:
            if draw.textlength(lines[-1] + char, font=_font(size)) > width:
                lines.append("")
            lines[-1] = (lines[-1] + char).lstrip()
    room = max(1, int(height // (size * 1.22)))
    if len(lines) > room:
        lines = lines[:room]
        lines[-1] = lines[-1][:-1].rstrip(" ,;:") + "…"
    return lines, size


def draw_cover(title: str, author: str, width: int) -> bytes:
    """The title in a serif face with the author below, on plain paper. No invented artwork."""
    height, margin = width * 3 // 2, round(width * 0.11)
    image = Image.new("RGB", (width, height), PAPER)
    draw = ImageDraw.Draw(image)
    room = width - 2 * margin
    title, author = " ".join(title.split()) or "Untitled", " ".join(author.split())

    sizes = range(max(8, round(width * 0.125)), max(7, round(width * 0.055)) - 1, -1)
    lines, size = _fit(draw, title, sizes, room, height * 0.5)
    y = height * 0.14
    for line in lines:
        draw.text((margin, y), line, font=_font(size), fill=INK)
        y += size * 1.22

    if author:
        y += size * 0.45
        rule = max(1, width // 160)
        draw.rectangle((margin, y, margin + room * 0.22, y + rule - 1), fill=INK_2)
        y += size * 0.5
        small = range(max(8, round(width * 0.068)), max(7, round(width * 0.045)) - 1, -1)
        lines, size = _fit(draw, author, small, room, height * 0.16)
        for line in lines:
            draw.text((margin, y), line, font=_font(size), fill=INK_2)
            y += size * 1.25
    draw.rectangle((0, 0, width - 1, height - 1), outline=RULE, width=max(1, width // 320))
    return _jpeg(image)
