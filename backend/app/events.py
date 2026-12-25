"""In-process event bus for `GET /api/events` (Server-Sent Events).

Any thread can publish. There is no replay: a client that reconnects loads the current state.

`publish_job(user_id, job_id)`, `publish_library(user_id, item_id)` and `publish_kobo(user_id)`
take only IDs. The module that owns each API type registers a serializer, so the event always
holds the same object as the REST API:

    bus.register("job", lambda user_id, job_id: {...})
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any

from fastapi import Request

from app.db import iso, now_ms

log = logging.getLogger(__name__)

HEARTBEAT_SECONDS = 20.0
QUEUE_LIMIT = 256

Serializer = Callable[..., dict[str, Any] | None]


@dataclass(eq=False)
class _Subscriber:
    user_id: int
    loop: asyncio.AbstractEventLoop
    queue: asyncio.Queue[tuple[str, Any] | None] = field(
        default_factory=lambda: asyncio.Queue(QUEUE_LIMIT)
    )

    def put(self, item: tuple[str, Any] | None) -> None:
        try:
            self.queue.put_nowait(item)
        except asyncio.QueueFull:
            # Too slow. End the stream; the client reconnects and loads the current state.
            while not self.queue.empty():
                self.queue.get_nowait()
            self.queue.put_nowait(None)


def format_sse(event: str, data: Any) -> bytes:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode()


class EventBus:
    def __init__(self, heartbeat: float = HEARTBEAT_SECONDS) -> None:
        self.heartbeat = heartbeat
        self._subscribers: set[_Subscriber] = set()
        self._lock = threading.Lock()
        self._serializers: dict[str, Serializer] = {}

    def register(self, event: str, serializer: Serializer) -> None:
        self._serializers[event] = serializer

    def publish(self, event: str, data: Any, user_id: int | None = None) -> None:
        """Send to one user, or to everyone when `user_id` is None."""
        self._send((event, data), user_id)

    def publish_job(self, user_id: int, job_id: str) -> None:
        self._publish_by_id("job", user_id, job_id)

    def publish_library(self, user_id: int, item_id: int) -> None:
        self._publish_by_id("library", user_id, item_id)

    def publish_kobo(self, user_id: int) -> None:
        self._publish_by_id("kobo", user_id)

    def _publish_by_id(self, event: str, user_id: int, *ids: Any) -> None:
        serializer = self._serializers.get(event)
        with self._lock:
            listening = any(sub.user_id == user_id for sub in self._subscribers)
        if serializer is None or not listening:
            return
        try:
            data = serializer(user_id, *ids)
        except Exception:  # an event is a hint; the action that caused it is already saved
            log.exception("could not build a %s event", event)
            return
        if data is not None:
            self.publish(event, data, user_id)

    def _send(self, item: tuple[str, Any] | None, user_id: int | None) -> None:
        with self._lock:
            targets = [s for s in self._subscribers if user_id is None or s.user_id == user_id]
        for sub in targets:
            try:
                sub.loop.call_soon_threadsafe(sub.put, item)
            except RuntimeError:  # its event loop is closed
                with self._lock:
                    self._subscribers.discard(sub)

    def close(self) -> None:
        """End every stream, so that the server can stop."""
        self._send(None, None)

    async def stream(self, user_id: int) -> AsyncIterator[bytes]:
        sub = _Subscriber(user_id, asyncio.get_running_loop())
        with self._lock:
            self._subscribers.add(sub)
        try:
            yield format_sse("heartbeat", {"now": iso(now_ms())})
            while True:
                try:
                    item = await asyncio.wait_for(sub.queue.get(), self.heartbeat)
                except TimeoutError:
                    yield format_sse("heartbeat", {"now": iso(now_ms())})
                    continue
                if item is None:
                    return
                yield format_sse(*item)
        finally:
            with self._lock:
                self._subscribers.discard(sub)


def get_bus(request: Request) -> EventBus:
    return request.app.state.bus
