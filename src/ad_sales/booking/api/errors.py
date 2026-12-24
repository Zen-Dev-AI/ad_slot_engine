"""Turns errors into RFC 9457 problem documents."""

from http import HTTPStatus

import structlog
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException

from ad_sales.booking.domain.errors import BookingError, Code
from ad_sales.platform.errors import PlatformError
from ad_sales.platform.http import problem

log = structlog.stdlib.get_logger(__name__)

STATUS = {
    Code.NOT_FOUND: 404,
    Code.HOLD_EXPIRED: 410,
    Code.VALIDATION_FAILED: 422,
    Code.IDEMPOTENCY_KEY_REUSED: 422,
}  # every other refusal is a 409


class ApiError(Exception):
    """A refusal that belongs to HTTP, not to booking."""

    def __init__(self, status: int, code: str, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.code = code
        self.detail = detail


def install(app: FastAPI) -> None:
    @app.exception_handler(BookingError)
    async def refused(_: Request, exc: BookingError) -> JSONResponse:
        return problem(STATUS.get(exc.code, 409), exc.code, exc.message, **exc.details)

    @app.exception_handler(PlatformError)
    async def unavailable(_: Request, exc: PlatformError) -> JSONResponse:
        log.warning("request_failed", code=exc.code, error=str(exc))
        status = 503 if exc.retryable else 500
        return problem(status, exc.code, "try again", retryable=exc.retryable)

    @app.exception_handler(Exception)
    async def bug(_: Request, __: Exception) -> JSONResponse:
        # Starlette raises it again after this answer, so it's logged in full.
        return problem(500, "internal_error", "something went wrong on our side")

    @app.exception_handler(ApiError)
    async def api_error(_: Request, exc: ApiError) -> JSONResponse:
        return problem(exc.status, exc.code, exc.detail)

    @app.exception_handler(RequestValidationError)
    async def invalid(_: Request, exc: RequestValidationError) -> JSONResponse:
        errors = [
            {"loc": [str(part) for part in e["loc"]], "message": e["msg"]}
            for e in exc.errors()
        ]
        return problem(
            422, Code.VALIDATION_FAILED, "the request is invalid", errors=errors
        )

    @app.exception_handler(HTTPException)
    async def http(_: Request, exc: HTTPException) -> JSONResponse:
        code = HTTPStatus(exc.status_code).phrase.lower().replace(" ", "_")
        return problem(exc.status_code, code, str(exc.detail))
