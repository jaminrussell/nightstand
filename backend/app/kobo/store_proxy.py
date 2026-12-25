"""The connection to the real Kobo Store (section 5.8).

The host is a constant. The device's own store credentials pass through; ours never do.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass
from typing import Any

import httpx
from fastapi import Request
from fastapi.responses import JSONResponse, RedirectResponse, Response

from app.auth import ApiError
from app.config import Settings

log = logging.getLogger(__name__)

STORE = "https://storeapi.kobo.com"
ALLOWED = ("/v1/", "/v2/", "/api/")
BODY_LIMIT = 1024 * 1024
CONNECT_SECONDS, TOTAL_SECONDS = 2.0, 10.0

_HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "proxy-connection",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
}
_DROP_REQUEST = _HOP_BY_HOP | {
    "host",
    "cookie",
    "content-length",
    "accept-encoding",
    "forwarded",
    "true-client-ip",
    "via",
    "cdn-loop",
    "x-real-ip",
    "x-kobo-synctoken",  # ours; the store gets its own token
}
_DROP_PREFIX = ("cf-", "x-forwarded-")
_DROP_RESPONSE = _HOP_BY_HOP | {
    "content-encoding",
    "content-length",
    "date",
    "server",
    "set-cookie",
    "x-kobo-sync",
    "x-kobo-synctoken",
}


class KoboJSON(JSONResponse):
    media_type = "application/json; charset=utf-8"


@dataclass(frozen=True)
class StoreSync:
    objects: list[dict[str, Any]]
    token: str | None
    headers: dict[str, str]


def _named_by_connection(headers: Mapping[str, str]) -> set[str]:
    """Headers that `Connection` lists are for one hop only, whatever the case of its name."""
    lists = (value for name, value in headers.items() if name.lower() == "connection")
    return {part.strip().lower() for value in lists for part in value.split(",")}


def request_headers(headers: Mapping[str, str]) -> dict[str, str]:
    named = _named_by_connection(headers)
    return {
        name: value
        for name, value in headers.items()
        if (low := name.lower()) not in _DROP_REQUEST
        and low not in named
        and not low.startswith(_DROP_PREFIX)
    }


def response_headers(headers: Mapping[str, str]) -> dict[str, str]:
    drop = _DROP_RESPONSE | _named_by_connection(headers)
    return {name: value for name, value in headers.items() if name.lower() not in drop}


def store_path(request: Request) -> str:
    """The raw path after `/kobo/{token}`, checked, exactly as the device sent it."""
    raw = request.scope.get("raw_path") or request.url.path.encode()
    path = raw.decode("latin-1").split("?", 1)[0]
    path = "/" + path.split("/", 3)[3] if path.count("/") >= 3 else "/"
    low = path.lower()
    if (
        not path.startswith(ALLOWED)
        or "%2f" in low
        or "%5c" in low
        or "%25" in low
        or "\\" in path
        or any(part.replace("%2e", ".") in (".", "..") for part in low.split("/"))
        or not path.isascii()
        or any(ord(c) <= 32 for c in path)
    ):
        raise ApiError(404, "NOT_FOUND", "Not found.")
    return path


async def read_body(request: Request, limit: int = BODY_LIMIT) -> bytes:
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > limit:
            raise ApiError(413, "TOO_LARGE", "The request is too large.")
    return bytes(body)


class StoreProxy:
    def __init__(self, settings: Settings, client: httpx.AsyncClient | None = None) -> None:
        self.settings = settings
        self.client = client or httpx.AsyncClient(
            timeout=httpx.Timeout(TOTAL_SECONDS, connect=CONNECT_SECONDS), follow_redirects=False
        )

    @property
    def enabled(self) -> bool:
        return self.settings.kobo_store_proxy

    async def aclose(self) -> None:
        await self.client.aclose()

    async def call(
        self,
        method: str,
        path: str,
        headers: Mapping[str, str],
        *,
        query: str = "",
        body: bytes | AsyncIterator[bytes] = b"",
        extra: Mapping[str, str] | None = None,
    ) -> httpx.Response | None:
        """One request to the store. None on a timeout or a network error."""
        url = httpx.URL(STORE + path, query=query.encode()) if query else httpx.URL(STORE + path)
        try:
            async with asyncio.timeout(TOTAL_SECONDS):
                return await self.client.request(
                    method,
                    url,
                    headers={**request_headers(headers), **(extra or {})},
                    content=body or None,
                )
        except (httpx.HTTPError, httpx.InvalidURL, TimeoutError) as error:
            log.warning("the Kobo Store did not answer: %s", type(error).__name__)
            return None

    async def forward(self, request: Request, *, body: bytes | None = None) -> Response:
        """Everything that is not ours."""
        path = store_path(request)
        if not self.enabled:
            return KoboJSON({})
        query = request.url.query
        if request.method == "GET":
            # The device calls the store itself. Its answer does not pass through us.
            return RedirectResponse(STORE + path + (f"?{query}" if query else ""), 307)
        body = await read_body(request) if body is None else body
        answer = await self.call(request.method, path, request.headers, query=query, body=body)
        return to_response(answer) if answer is not None else KoboJSON({})

    async def library_sync(
        self, headers: Mapping[str, str], query: str, store_token: str | None
    ) -> StoreSync | None:
        extra = {"x-kobo-synctoken": store_token} if store_token else None
        answer = await self.call("GET", "/v1/library/sync", headers, query=query, extra=extra)
        if answer is None or answer.status_code != 200:
            if answer is not None:
                log.warning("the Kobo Store answered a sync with %s", answer.status_code)
            return None
        objects = json_body(answer)
        if not isinstance(objects, list) or not all(isinstance(o, dict) for o in objects):
            log.warning("the Kobo Store sent a sync that is not a list")
            return None
        # `x-kobo-sync: continue` is dropped on purpose: it makes the firmware loop.
        copied = {
            name: answer.headers[name]
            for name in ("x-kobo-sync-mode", "x-kobo-recent-reads")
            if name in answer.headers
        }
        return StoreSync(objects, answer.headers.get("x-kobo-synctoken"), copied)


def json_body(answer: httpx.Response) -> Any:
    try:
        return json.loads(answer.content)
    except (ValueError, RecursionError):
        return None


def to_response(answer: httpx.Response) -> Response:
    return Response(answer.content, answer.status_code, response_headers(answer.headers))
