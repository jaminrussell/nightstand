"""Import files that appear in the drop folder.

It polls, because inotify does not work on network mounts. A file is complete when its size and
time are the same in two polls. The job ID comes from the file itself, so a restart never imports
the same file twice.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import shutil
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from .base import MAX_FILE_BYTES, AcquireError
from .jobs import ACTIVE, AcquisitionService
from .upload import check_epub_file

log = logging.getLogger(__name__)

POLL_SECONDS = 10.0
MAX_ACTIVE = 4  # a folder with 200 books must not fill the job queue
_PARTIAL = (".part", ".partial", ".tmp", ".crdownload", ".download", ".filepart")

Signature = tuple[int, int, int, int]


@dataclass(frozen=True)
class _Found:
    path: Path
    signature: Signature


def drop_job_id(name: str, signature: Sequence[int]) -> str:
    """The same file always gives the same job, also after a restart."""
    text = "|".join([name, *map(str, signature)])
    return "d_" + hashlib.sha256(text.encode("utf-8", "surrogateescape")).hexdigest()[:32]


class DropFolder:
    def __init__(
        self, service: AcquisitionService, folder: Path, *, poll_seconds: float = POLL_SECONDS
    ) -> None:
        self._service, self._folder, self._poll = service, Path(folder), poll_seconds
        self._seen: dict[str, Signature] = {}
        self._stuck: set[str] = set()
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            await asyncio.wait({self._task}, timeout=5)

    async def _loop(self) -> None:
        while True:
            try:
                await self.tick()
            except Exception:
                log.exception("drop folder check failed; it runs again")
            await asyncio.sleep(self._poll)

    def _scan(self) -> list[_Found]:
        if not self._folder.is_dir():
            return []
        found = []
        for entry in sorted(self._folder.iterdir()):
            name = entry.name
            if name.startswith(".") or name.casefold().endswith(_PARTIAL):
                continue
            try:
                if entry.is_symlink() or not entry.is_file():
                    continue
                info = entry.stat()
            except OSError:
                continue  # it was moved away just now
            signature = (info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_ino)
            found.append(_Found(entry, signature))
        return found

    async def tick(self) -> None:
        """One poll."""
        found = await asyncio.to_thread(self._scan)
        before, self._seen = self._seen, {f.path.name: f.signature for f in found}
        # Size and time must match. The other two values only identify the file.
        stable = [f for f in found if before.get(f.path.name, ())[:2] == f.signature[:2]]
        waiting = []
        active = 0
        for file in stable:
            state = await self._service.job_state(drop_job_id(file.path.name, file.signature))
            if state is None:
                waiting.append(file)
            elif state[0] in ACTIVE:
                active += 1
            elif state[0] in ("READY_TO_SYNC", "SYNCED_TO_KOBO"):
                await self._finish(file.path, ".done", None)
            else:
                await self._finish(file.path, ".rejected", state[1] or "The import was cancelled.")
        for file in waiting:
            if active >= MAX_ACTIVE:
                return
            active += await self._import(file)

    async def _import(self, file: _Found) -> bool:
        size = file.signature[0]
        if size == 0:
            return False  # often a copy that has not started; a real file grows later
        user_id = await self._service.first_user()
        if user_id is None:
            return False  # nobody finished the setup yet, so the file waits
        copy = self._service.upload_dir / f"{uuid.uuid4().hex}.epub"
        try:
            if size > MAX_FILE_BYTES:
                raise AcquireError(413, "TOO_LARGE", "That file is over 200 MB.")
            await asyncio.to_thread(check_epub_file, file.path, file.path.name)
            await asyncio.to_thread(self._copy, file.path, copy)
        except AcquireError as error:
            await self._finish(file.path, ".rejected", error.message)
            return False
        except OSError as error:
            copy.unlink(missing_ok=True)
            log.warning("drop folder: cannot read %s: %s", file.path.name, error.strerror)
            return False
        await self._service.add_upload(
            user_id,
            copy,
            file.path.name,
            origin="drop",
            job_id=drop_job_id(file.path.name, file.signature),
        )
        return True

    @staticmethod
    def _copy(source: Path, target: Path) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)

    async def _finish(self, path: Path, folder: str, reason: str | None) -> None:
        try:
            await asyncio.to_thread(self._move, path, self._folder / folder, reason)
            self._stuck.discard(path.name)
        except OSError as error:
            if path.name not in self._stuck:  # once, not every ten seconds
                log.warning("drop folder: cannot move %s: %s", path.name, error.strerror)
                self._stuck.add(path.name)

    @staticmethod
    def _move(path: Path, folder: Path, reason: str | None) -> None:
        folder.mkdir(exist_ok=True)
        target, number = folder / path.name, 2
        while target.exists():
            target = folder / f"{path.stem} ({number}){path.suffix}"
            number += 1
        os.rename(path, target)
        if reason is not None:
            target.with_name(target.name + ".txt").write_text(reason + "\n", encoding="utf-8")
