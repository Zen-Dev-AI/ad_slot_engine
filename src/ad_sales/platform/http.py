"""ASGI middleware every request passes through."""

import asyncio
import re
import time
import uuid
from http import HTTPStatus
from typing import Any

import structlog
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

log = structlog.stdlib.get_logger(__name__)

# Accept a caller's request ID only if it looks sane (no log injection).
_REQUEST_ID = re.compile(r"[A-Za-z0-9._-]{1,64}")
_PROBES = frozenset({"/healthz", "/readyz"})


class RequestContextMiddleware:
    """A request ID on every log line, one access log line, and a time limit.

    Plain ASGI rather than Starlette's ``BaseHTTPMiddleware``, which runs the
    app in another task and so breaks ``contextvars``.
    """

    def __init__(self, app: ASGIApp, *, timeout_s: float) -> None:
        self.app = app
        self.timeout_s = timeout_s

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        incoming = dict(scope["headers"]).get(b"x-request-id", b"").decode("latin-1")
        request_id = incoming if _REQUEST_ID.fullmatch(incoming) else uuid.uuid4().hex
        structlog.contextvars.clear_contextvars()
        structlog.contextvars.bind_contextvars(request_id=request_id)

        status = HTTPStatus.INTERNAL_SERVER_ERROR.value
        started = False
        start = time.perf_counter()

        async def send_with_id(message: Message) -> None:
            nonlocal status, started
            if message["type"] == "http.response.start":
                started = True
                status = message["status"]
                headers = [*message.get("headers", ())]
                headers.append((b"x-request-id", request_id.encode()))
                message = {**message, "headers": headers}
            await send(message)

        limit = asyncio.timeout(self.timeout_s)
        try:
            async with limit:
                await self.app(scope, receive, send_with_id)
        except TimeoutError:
            # Only our own limit, and only while an answer can still be sent.
            if started or not limit.expired():
                raise
            response = problem(
                HTTPStatus.SERVICE_UNAVAILABLE,
                "request_timeout",
                "the request took too long",
                retryable=True,
            )
            await response(scope, receive, send_with_id)
        finally:
            if scope["path"] not in _PROBES:
                log.info(
                    "request",
                    method=scope["method"],
                    path=scope["path"],
                    status=status,
                    duration_ms=round((time.perf_counter() - start) * 1000, 2),
                )
            structlog.contextvars.clear_contextvars()


class _BodyTooLargeError(Exception):
    """Raised from ``receive`` to stop the app reading an oversized body."""


class BodySizeLimitMiddleware:
    """Refuse a request body over the limit while it is received.

    Bytes are counted as they arrive, because a chunked upload declares no
    length. The app may turn our exception into its own answer, so once the
    limit trips, whatever the app sends is dropped and the 413 sent instead.
    """

    def __init__(self, app: ASGIApp, *, limit: int) -> None:
        self.app = app
        self.limit = limit

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        received = 0
        tripped = False

        async def counting_receive() -> Message:
            nonlocal received, tripped
            if tripped:
                return {"type": "http.disconnect"}
            message = await receive()
            received += len(message.get("body", b""))
            if received > self.limit:
                tripped = True
                raise _BodyTooLargeError
            return message

        async def guarded_send(message: Message) -> None:
            if not tripped:
                await send(message)

        try:
            await self.app(scope, counting_receive, guarded_send)
        except Exception:
            if not tripped:
                raise
        if tripped:
            response = problem(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                "request_too_large",
                f"the body is over the limit of {self.limit} bytes",
                headers={"connection": "close"},  # the rest is left unread
            )
            await response(scope, receive, send)


def problem(
    status: int,
    code: str,
    detail: str,
    *,
    retryable: bool = False,
    headers: dict[str, str] | None = None,
    **extra: Any,
) -> JSONResponse:
    """An RFC 9457 problem document with a stable ``code``."""
    return JSONResponse(
        {
            **extra,
            "type": f"/problems/{code}",
            "title": code.replace("_", " ").capitalize(),
            "status": status,
            "detail": detail,
            "code": code,
            "retryable": retryable,
        },
        status,
        headers=({"retry-after": "1"} if retryable else {}) | (headers or {}),
        media_type="application/problem+json",
    )
