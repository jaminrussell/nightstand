"""Jobs, activity, uploads, and file replacement (section 6.4)."""

from collections.abc import Callable
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, ValidationError

from app.acquire.base import AcquireError
from app.acquire.jobs import AcquisitionService
from app.acquire.upload import MAX_UPLOAD_BYTES, receive_upload

Mode = Literal["auto", "pick"]


class NewJob(BaseModel):
    work_id: str
    mode: Mode = "auto"


class Pick(BaseModel):
    candidate_id: int


class KeepLooking(BaseModel):
    enabled: bool


class Replace(BaseModel):
    mode: Mode = "pick"


def _error(error: AcquireError) -> JSONResponse:
    body = {
        "code": error.code,
        "message": error.message,
        "retryable": error.retryable,
        "details": error.details,
    }
    return JSONResponse({"error": body}, error.status)


class _Route(APIRoute):
    """Give every error the shape of section 6.1, without a handler in the app."""

    def get_route_handler(self) -> Callable[[Request], Any]:
        handler = super().get_route_handler()

        async def handle(request: Request) -> Response:
            try:
                return await handler(request)
            except AcquireError as error:
                return _error(error)
            except RequestValidationError as error:
                fields = [".".join(str(p) for p in e["loc"]) for e in error.errors()]
                return _error(
                    AcquireError(422, "INVALID_REQUEST", "The request is not valid.",
                                 details={"fields": fields})
                )  # fmt: skip

        return handle


def create_acquire_router(
    get_service: Callable[..., AcquisitionService],
    get_current_user: Callable[..., Any],
    *,
    max_upload_bytes: int = MAX_UPLOAD_BYTES,
) -> APIRouter:
    """Both arguments are FastAPI dependencies. The user needs only an `id`."""
    router = APIRouter(prefix="/api", route_class=_Route, tags=["acquire"])

    def user_id(user: Annotated[Any, Depends(get_current_user)]) -> int:
        return user["id"] if isinstance(user, dict) else user.id

    User = Annotated[int, Depends(user_id)]
    Service = Annotated[AcquisitionService, Depends(get_service)]

    @router.post("/jobs", status_code=201)
    async def create_job(
        body: NewJob,
        response: Response,
        user: User,
        service: Service,
    ) -> dict[str, Any]:
        job, created = await service.create_job(user, body.work_id, body.mode)
        response.status_code = 201 if created else 200
        return job

    @router.get("/jobs")
    async def list_jobs(
        user: User,
        service: Service,
        active: bool = False,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        return await service.list_jobs(user, active=active, cursor=cursor)

    @router.get("/jobs/{job_id}")
    async def get_job(
        job_id: str,
        user: User,
        service: Service,
    ) -> dict[str, Any]:
        return await service.get_job(user, job_id)

    @router.get("/jobs/{job_id}/candidates")
    async def list_candidates(
        job_id: str,
        user: User,
        service: Service,
    ) -> dict[str, Any]:
        return await service.list_candidates(user, job_id)

    @router.post("/jobs/{job_id}/pick")
    async def pick(
        job_id: str,
        body: Pick,
        user: User,
        service: Service,
    ) -> dict[str, Any]:
        return await service.pick(user, job_id, body.candidate_id)

    @router.post("/jobs/{job_id}/retry")
    async def retry(
        job_id: str,
        user: User,
        service: Service,
    ) -> dict[str, Any]:
        return await service.retry(user, job_id)

    @router.post("/jobs/{job_id}/use-anyway")
    async def use_anyway(
        job_id: str,
        user: User,
        service: Service,
    ) -> dict[str, Any]:
        return await service.use_anyway(user, job_id)

    @router.post("/jobs/{job_id}/cancel")
    async def cancel(
        job_id: str,
        user: User,
        service: Service,
    ) -> dict[str, Any]:
        return await service.cancel(user, job_id)

    @router.put("/jobs/{job_id}/keep-looking")
    async def keep_looking(
        job_id: str,
        body: KeepLooking,
        user: User,
        service: Service,
    ) -> dict[str, Any]:
        return await service.set_keep_looking(user, job_id, body.enabled)

    @router.get("/activity")
    async def activity(
        user: User,
        service: Service,
    ) -> dict[str, Any]:
        return await service.activity(user)

    @router.post("/uploads", status_code=202)
    async def upload(
        request: Request,
        user: User,
        service: Service,
    ) -> dict[str, Any]:
        file = await receive_upload(request, service.upload_dir, max_upload_bytes)
        work_id = file.fields.get("work_id")
        return await service.add_upload(user, file.path, file.filename, work_id=work_id)

    @router.post("/library/{item_id}/replace", status_code=202)
    async def replace(
        item_id: int,
        request: Request,
        user: User,
        service: Service,
    ) -> dict[str, Any]:
        """JSON `{mode}` searches for another copy. A multipart `file` is the new copy."""
        if request.headers.get("content-type", "").startswith("multipart/form-data"):
            file = await receive_upload(request, service.upload_dir, max_upload_bytes)
            return await service.add_upload(
                user, file.path, file.filename, replaces_item_id=item_id
            )
        try:
            body = Replace.model_validate_json(await request.body() or b"{}")
        except ValidationError:
            raise AcquireError(422, "INVALID_REQUEST", "The request is not valid.") from None
        return await service.replace_by_search(user, item_id, body.mode)

    return router
