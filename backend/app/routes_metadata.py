"""Discover, search, works, authors, series, and covers (specification section 6.4).

    app.include_router(create_metadata_router(get_service, get_current_user))

Both arguments are FastAPI dependencies. Without them, the router reads
`app.state.metadata_service` and `app.state.get_current_user`.
"""

import base64
import binascii
import inspect
from collections.abc import Callable
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict

from app.metadata import SCOPES, MetadataService, SearchUnavailable
from app.metadata.covers import WIDTHS

MAX_QUERY = 200


class MetadataError(Exception):
    def __init__(self, status: int, code: str, message: str, *, retryable: bool = False):
        super().__init__(message)
        self.status, self.code, self.message, self.retryable = status, code, message, retryable

    def response(self) -> JSONResponse:
        error = {
            "code": self.code,
            "message": self.message,
            "retryable": self.retryable,
            "details": {},
        }
        return JSONResponse({"error": error}, self.status)


class _Route(APIRoute):
    """Errors have the shape of section 6.1, also when the app has no handler for them."""

    def get_route_handler(self) -> Callable[..., Any]:
        handle = super().get_route_handler()

        async def wrapped(request: Request) -> Response:
            try:
                return await handle(request)
            except MetadataError as error:
                return error.response()
            except RequestValidationError as error:
                first = error.errors()[0] if error.errors() else {}
                where = ".".join(str(p) for p in first.get("loc", ())[1:])
                message = f"{where}: {first.get('msg', 'not valid')}".lstrip(": ")
                return MetadataError(422, "INVALID_REQUEST", message).response()

        return wrapped


class Feedback(BaseModel):
    model_config = ConfigDict(extra="forbid")
    value: Literal["like", "dismiss"] | None


def service_from_state(request: Request) -> MetadataService:
    return request.app.state.metadata_service


async def user_from_state(request: Request) -> Any:
    user = request.app.state.get_current_user(request)
    return await user if inspect.isawaitable(user) else user


def _user_id(user: Any) -> int:
    """Accept a user object, a mapping, or the ID. No user means no access."""
    if isinstance(user, dict):
        user = user.get("id")
    value = getattr(user, "id", user)
    if not isinstance(value, int) or isinstance(value, bool):
        raise MetadataError(401, "SIGNED_OUT", "Sign in to continue.")
    return value


def encode_cursor(offset: int | None) -> str | None:
    if offset is None:
        return None
    return base64.urlsafe_b64encode(f"o{offset}".encode()).decode().rstrip("=")


def decode_cursor(cursor: str | None) -> int:
    if not cursor:
        return 0
    try:
        text = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode()
        offset = int(text.removeprefix("o")) if text.startswith("o") else -1
    except (binascii.Error, ValueError):
        offset = -1
    if not 0 <= offset <= 10_000:
        raise MetadataError(400, "BAD_CURSOR", "This page link is not valid.")
    return offset


def _found(value: Any, what: str) -> Any:
    if value is None or value is False:
        raise MetadataError(404, "NOT_FOUND", f"We could not find this {what}.")
    return value


def create_metadata_router(
    get_service: Callable[..., Any] = service_from_state,
    get_current_user: Callable[..., Any] = user_from_state,
) -> APIRouter:
    router = APIRouter(prefix="/api", route_class=_Route, tags=["metadata"])

    def current_user_id(user: Annotated[Any, Depends(get_current_user)]) -> int:
        return _user_id(user)

    UserId = Annotated[int, Depends(current_user_id)]
    Service = Annotated[Any, Depends(get_service)]

    @router.get("/home")
    async def home(user_id: UserId, service: Service) -> Any:
        return await service.home(user_id)

    @router.get("/shelves/{key}")
    async def shelf(
        user_id: UserId,
        service: Service,
        key: str,
        cursor: str | None = None,
    ) -> Any:
        page = _found(await service.shelf(user_id, key, decode_cursor(cursor)), "shelf")
        return {**page, "next_cursor": encode_cursor(page["next_cursor"])}

    @router.get("/search")
    async def search(
        user_id: UserId,
        service: Service,
        q: str = "",
        type: str = "all",
        cursor: str | None = None,
        exact: bool = False,
    ) -> Any:
        if type not in SCOPES:
            raise MetadataError(422, "INVALID_REQUEST", f"type must be one of {', '.join(SCOPES)}")
        if len(q) > MAX_QUERY:
            raise MetadataError(422, "INVALID_REQUEST", "The search text is too long.")
        try:
            page = await service.search(user_id, q, type, decode_cursor(cursor), exact=exact)
        except SearchUnavailable as error:
            raise MetadataError(
                503, "SEARCH_UNAVAILABLE", "Search isn't responding.", retryable=True
            ) from error
        return {**page, "next_cursor": encode_cursor(page["next_cursor"])}

    @router.get("/works/{work_id}")
    async def work(work_id: str, user_id: UserId, service: Service) -> Any:
        return _found(await service.work(user_id, work_id), "book")

    @router.get("/works/{work_id}/similar")
    async def similar(work_id: str, user_id: UserId, service: Service) -> Any:
        return _found(await service.similar(user_id, work_id), "book")

    @router.put("/works/{work_id}/feedback", status_code=204)
    async def feedback(
        user_id: UserId,
        service: Service,
        work_id: str,
        body: Feedback,
    ) -> Response:
        _found(await service.set_feedback(user_id, work_id, body.value), "book")
        return Response(status_code=204)

    @router.get("/authors/{author_id}")
    async def author(author_id: str, user_id: UserId, service: Service) -> Any:
        return _found(await service.author(user_id, author_id), "author")

    @router.get("/series/{series_id}")
    async def series(series_id: str, user_id: UserId, service: Service) -> Any:
        return _found(await service.series(user_id, series_id), "series")

    @router.get("/covers/{work_id}")
    async def cover(
        user_id: UserId,
        service: Service,
        request: Request,
        work_id: str,
        w: int = 320,
        v: str | None = None,
    ) -> Response:
        if w not in WIDTHS:
            sizes = ", ".join(map(str, WIDTHS))
            raise MetadataError(422, "INVALID_REQUEST", f"w must be one of {sizes}")
        picture = _found(await service.cover(work_id, w), "cover")
        # A typeset cover can stand in for a source that is down, so do not keep it for long.
        if picture.generated:
            age = "private, max-age=300"
        elif v:
            age = "private, max-age=31536000, immutable"
        else:
            age = "private, max-age=86400"
        headers = {
            "Cache-Control": age,
            "ETag": picture.etag,
            "X-Content-Type-Options": "nosniff",
            "X-Cover-Source": "generated" if picture.generated else "upstream",
        }
        if request.headers.get("if-none-match") == picture.etag:
            return Response(status_code=304, headers=headers)
        return Response(picture.body, media_type="image/jpeg", headers=headers)

    return router
