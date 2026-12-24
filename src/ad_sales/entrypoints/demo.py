"""A page to show the booking API to people. Only in development.

The page uses the public API like any client. It needs one thing more: 100
buyers at the same moment. A browser opens about 6 connections to a server, so
that burst starts here, through the same service the API calls.
"""

import asyncio
import time
from collections.abc import Sequence
from datetime import date
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel

from ad_sales.booking.api.auth import BookerDep
from ad_sales.booking.domain.errors import BookingError
from ad_sales.booking.public import (
    BookingService,
    Caller,
    CreateLine,
    CreateOrder,
    PlaceHold,
    SpotRequest,
)
from ad_sales.platform.db import transaction
from ad_sales.platform.errors import PlatformError

PAGE = Path(__file__).with_name("demo.html")
BUYERS = 100
HOLD_SECONDS = 60  # the shortest there is, so the seconds come back by themselves

router = APIRouter(prefix="/demo", include_in_schema=False)


class Rush(BaseModel):
    break_id: UUID
    daypart_id: UUID
    class_id: UUID


class Buyer(BaseModel):
    advertiser: str
    category: str
    line_id: UUID


class Answer(BaseModel):
    advertiser: str
    category: str
    outcome: str
    ms: int


class RushResult(BaseModel):
    ms: int
    answers: list[Answer]  # in the order they were given


def install(app: FastAPI) -> None:
    app.include_router(router)


@router.get("")
async def page() -> FileResponse:
    return FileResponse(PAGE, headers={"Cache-Control": "no-store"})


@router.post("/rush")
async def rush(request: Request, command: Rush, caller: BookerDep) -> RushResult:
    """100 buyers ask for 30 seconds of one break at the same moment."""
    state = request.app.state
    async with transaction(state.engine, state.settings) as conn:
        advertisers = await state.queries.reference(conn, "advertisers")
        categories = await state.queries.reference(conn, "product_categories")
    buyers = await _buyers(state.booking, caller, command, advertisers, categories)

    start = time.perf_counter()
    answers: list[Answer] = []

    async def ask(buyer: Buyer) -> None:
        outcome = await _hold(state.booking, caller, buyer.line_id, command.break_id)
        ms = round((time.perf_counter() - start) * 1000)
        answers.append(
            Answer(
                advertiser=buyer.advertiser,
                category=buyer.category,
                outcome=outcome,
                ms=ms,
            )
        )

    await asyncio.gather(*(ask(buyer) for buyer in buyers))
    return RushResult(ms=max(a.ms for a in answers), answers=answers)


async def _hold(
    booking: BookingService, caller: Caller, line_id: UUID, break_id: UUID
) -> str:
    command = PlaceHold(
        order_line_id=line_id,
        spots=[SpotRequest(break_id=break_id)],
        ttl_seconds=HOLD_SECONDS,
    )
    try:
        await booking.place_hold(_with_key(caller, uuid4().hex), command)
    except (BookingError, PlatformError) as exc:
        return str(exc.code)
    return "ok"


async def _buyers(
    booking: BookingService,
    caller: Caller,
    rush: Rush,
    advertisers: Sequence[dict[str, Any]],
    categories: Sequence[dict[str, Any]],
) -> list[Buyer]:
    """An order line per buyer. The fixed keys make a second rush reuse them."""
    few_at_a_time = asyncio.Semaphore(8)

    async def buyer(i: int) -> Buyer:
        advertiser = advertisers[i % len(advertisers)]
        category = categories[i % len(categories)]
        key = f"demo-rush-{rush.daypart_id}-{i}"
        async with few_at_a_time:
            order = await booking.create_order(
                _with_key(caller, f"{key}-order"),
                CreateOrder(
                    advertiser_id=advertiser["id"],
                    product_category_id=category["id"],
                    agency="Demo rush",
                ),
            )
            line = await booking.create_line(
                _with_key(caller, f"{key}-line"),
                order.id,
                CreateLine(
                    daypart_id=rush.daypart_id,
                    class_id=rush.class_id,
                    flight_start=date(2020, 1, 1),
                    flight_end=date(2100, 1, 1),
                    length_seconds=30,
                    spots_per_week=1_000,
                    rate_cents=10_000,
                ),
            )
        return Buyer(
            advertiser=advertiser["name"], category=category["name"], line_id=line.id
        )

    return await asyncio.gather(*(buyer(i) for i in range(BUYERS)))


def _with_key(caller: Caller, key: str) -> Caller:
    return caller.model_copy(update={"idempotency_key": key})
