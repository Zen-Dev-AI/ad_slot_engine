"""Liveness and readiness probes."""

import asyncio
from http import HTTPStatus

import structlog
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from opentelemetry.instrumentation.utils import suppress_instrumentation
from sqlalchemy import text

from ad_sales.platform.db import transaction

log = structlog.stdlib.get_logger(__name__)
router = APIRouter(tags=["health"])

READY_TIMEOUT_S = 3


@router.get("/healthz")
async def healthz() -> dict[str, str]:
    """The process is up. Checks no dependency: a restart wouldn't fix Postgres."""
    return {"status": "ok"}


@router.get("/readyz", responses={503: {"description": "Postgres is unreachable"}})
async def readyz(request: Request) -> JSONResponse:
    """Postgres answers. A load balancer stops routing here when it doesn't."""
    state = request.app.state
    try:
        # No spans: a probe every few seconds would bury the real traces.
        with suppress_instrumentation():
            async with (
                asyncio.timeout(READY_TIMEOUT_S),
                transaction(state.engine, state.settings) as conn,
            ):
                await conn.execute(text("SELECT 1"))
    except Exception as exc:  # any failure means "not ready", never a 500
        log.warning("not_ready", dependency="database", error=type(exc).__name__)
        return JSONResponse(
            {"status": "unavailable", "database": "error"},
            HTTPStatus.SERVICE_UNAVAILABLE,
        )
    return JSONResponse({"status": "ok", "database": "ok"})
