"""EPUB to KEPUB with the `kepubify` binary."""

from __future__ import annotations

import logging
import re
import shutil
import subprocess
from functools import lru_cache
from pathlib import Path

log = logging.getLogger(__name__)

TIMEOUT_SECONDS = 120.0


class ConversionError(Exception):
    """The KEPUB could not be made. The EPUB is still good."""


@lru_cache(maxsize=8)
def _version(path: str, _mtime: int) -> str | None:
    try:
        result = subprocess.run(
            [path, "--version"],
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    match = re.search(rb"kepubify v?([\w.-]+)", result.stdout + result.stderr)
    return f"kepubify {match[1].decode()}" if match else None


def kepubify_version(kepubify_path: str) -> str | None:
    """For example `kepubify 5.1.0`, or None when the binary is missing or does not run."""
    found = shutil.which(kepubify_path)
    return _version(found, Path(found).stat().st_mtime_ns) if found else None


def convert_to_kepub(
    source: Path, target: Path, kepubify_path: str, timeout: float = TIMEOUT_SECONDS
) -> str:
    """Convert `source` (`.epub`) to `target` (`.kepub.epub`). Returns the tool version.

    The output depends only on the input bytes and the tool version.
    """
    if not target.name.endswith(".kepub.epub") or not source.name.endswith(".epub"):
        raise ValueError("kepubify needs .epub and .kepub.epub names")
    version = kepubify_version(kepubify_path)
    if version is None:
        raise ConversionError("kepubify is not installed")
    target.unlink(missing_ok=True)
    try:
        result = subprocess.run(
            [shutil.which(kepubify_path) or kepubify_path, "-o", str(target), str(source)],
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as error:
        target.unlink(missing_ok=True)
        raise ConversionError(f"kepubify took longer than {timeout:g} seconds") from error
    except OSError as error:
        raise ConversionError(f"kepubify did not start: {error}") from error
    if result.returncode != 0 or not target.is_file() or target.stat().st_size == 0:
        detail = result.stderr.decode("utf-8", "replace").strip()[-500:]
        log.warning("kepubify failed (%s): %s", result.returncode, detail)
        target.unlink(missing_ok=True)
        raise ConversionError(f"kepubify stopped with code {result.returncode}")
    return version
