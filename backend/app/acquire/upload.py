"""Receive one uploaded EPUB as a stream, with a size limit and clear reasons for a refusal."""

from __future__ import annotations

import asyncio
import re
import shutil
import uuid
from collections.abc import AsyncGenerator, AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path

from fastapi import Request
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser

from .base import AcquireError

MAX_UPLOAD_BYTES = 95 * 1024 * 1024  # Cloudflare stops a request at 100 MB
FORM_OVERHEAD = 64 * 1024


@dataclass(frozen=True)
class Upload:
    path: Path
    filename: str
    fields: dict[str, str] = field(default_factory=dict)


def _too_large(limit: int) -> AcquireError:
    size = f"{limit // (1024 * 1024)} MB" if limit >= 1024 * 1024 else f"{limit} bytes"
    return AcquireError(413, "TOO_LARGE", f"That file is over {size}.")


async def _limited(stream: AsyncIterator[bytes], limit: int) -> AsyncGenerator[bytes, None]:
    seen = 0
    async for chunk in stream:
        seen += len(chunk)
        if seen > limit + FORM_OVERHEAD:
            raise _too_large(limit)
        yield chunk


def clean_filename(name: str | None) -> str:
    """Only for display. It never becomes a path."""
    base = re.split(r"[\\/]", name or "")[-1]
    return "".join(c for c in base if c.isprintable()).strip()[:200] or "book.epub"


def title_from_filename(name: str) -> str:
    title = re.sub(r"(?:\.kepub)?\.epub$", "", clean_filename(name), flags=re.IGNORECASE)
    return " ".join(title.replace("_", " ").split()) or "Untitled"


def check_epub_file(path: Path, filename: str) -> None:
    """Fast checks before a job exists. The validator does the full check later."""
    with path.open("rb") as file:
        head = file.read(1024)
    if not head:
        raise AcquireError(422, "EMPTY_FILE", "That file is empty.")
    if head.lstrip().startswith(b"%PDF") or filename.casefold().endswith(".pdf"):
        raise AcquireError(415, "PDF", "That's a PDF. This app sends EPUB books.")
    if head[60:68] in (b"BOOKMOBI", b"TEXtREAd"):
        raise AcquireError(415, "NOT_EPUB", "That's a Kindle file. This app sends EPUB books.")
    if not head.startswith(b"PK\x03\x04"):
        raise AcquireError(415, "NOT_EPUB", "That's not an EPUB book.")


async def receive_upload(request: Request, folder: Path, limit: int = MAX_UPLOAD_BYTES) -> Upload:
    """Save the `file` part below `folder`. The caller owns, and moves or deletes, that file."""
    if not request.headers.get("content-type", "").startswith("multipart/form-data"):
        raise AcquireError(415, "NOT_MULTIPART", "Send the file as multipart/form-data.")
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > limit + FORM_OVERHEAD:
        raise _too_large(limit)
    try:
        form = await MultiPartParser(
            request.headers, _limited(request.stream(), limit), max_files=1, max_fields=8
        ).parse()
    except MultiPartException as error:
        raise AcquireError(
            400, "BAD_UPLOAD", f"The upload was not readable: {error.message}"
        ) from None
    try:
        file = form.get("file")
        if not isinstance(file, UploadFile):
            raise AcquireError(422, "NO_FILE", "Choose an EPUB file first.")
        if file.size is not None and file.size > limit:
            raise _too_large(limit)
        filename = clean_filename(file.filename)
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{uuid.uuid4().hex}.epub"
        try:
            await asyncio.to_thread(_copy, file, path)
            check_epub_file(path, filename)
        except BaseException:
            path.unlink(missing_ok=True)
            raise
        fields = {k: v for k, v in form.items() if isinstance(v, str) and v.strip()}
        return Upload(path, filename, fields)
    finally:
        await form.close()


def _copy(file: UploadFile, path: Path) -> None:
    file.file.seek(0)
    with path.open("wb") as out:
        shutil.copyfileobj(file.file, out, 1 << 20)
