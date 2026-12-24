"""Two pages to show the booking API to people. Only in development.

The pages use the public API like any client. They need two things more:

- 100 buyers at the same moment. A browser opens about 6 connections to a
  server, so that burst starts here, through the same service the API calls.
- The path of an event through the outbox, the queue and the planner.
"""

import asyncio
import time
from collections.abc import Sequence
from datetime import date, datetime
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel
from sqlalchemy import text

from ad_sales.booking.api.auth import BookerDep, CallerDep
from ad_sales.booking.domain.errors import BookingError
from ad_sales.booking.public import (
    BookingService,
    Caller,
    CreateLine,
    CreateOrder,
    PlaceHold,
    SpotRequest,
)
from ad_sales.entrypoints.demo import timing
from ad_sales.platform.db import transaction
from ad_sales.platform.errors import PlatformError

# Path under /demo: file, media type. Named here, because Windows' registry can
# give .js another type, and browsers then refuse to run it.
FILES = {
    "": ("index.html", "text/html"),
    "/how-it-works": ("how-it-works.html", "text/html"),
    "/shared.js": ("shared.js", "text/javascript"),
    "/shared.css": ("shared.css", "text/css"),
}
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
    # Since the start of the rush. None: it never got that far.
    connected_ms: float | None
    locked_ms: float | None
    unlocked_ms: float | None
    ms: float


class RushResult(BaseModel):
    ms: float
    answers: list[Answer]  # in the order they were given


def install(app: FastAPI) -> None:
    app.include_router(router)


class Event(BaseModel):
    type: str
    created_at: datetime
    published_at: datetime | None
    received_at: datetime | None


def _serve(path: str, name: str, media_type: str) -> None:
    async def read() -> FileResponse:
        return FileResponse(
            Path(__file__).with_name(name),
            media_type=media_type,
            headers={"Cache-Control": "no-store"},
        )

    router.add_api_route(path, read, methods=["GET"], name=name)


for _path, (_name, _media_type) in FILES.items():
    _serve(_path, _name, _media_type)


@router.get("/events/{spot_id}")
async def events(request: Request, spot_id: UUID, _: CallerDep) -> list[Event]:
    """What the outbox and the inbox know about a bumped spot, in order."""
    state = request.app.state
    async with transaction(state.engine, state.settings) as conn:
        rows = await conn.execute(
            text("""
                SELECT o.type, o.created_at, o.published_at, i.received_at
                FROM booking.outbox o
                LEFT JOIN booking.inbox i ON i.message_id = o.id
                WHERE (o.type = 'booking.spot.preempted.v1'
                       AND o.event->'data'->>'spot_id' = :id)
                   OR (o.type LIKE 'booking.makegood.%'
                       AND o.event->'data'->>'preempted_spot_id' = :id)
                ORDER BY o.id
            """),
            {"id": str(spot_id)},
        )
    return [Event(**row) for row in rows.mappings()]


@router.post("/rush")
async def rush(request: Request, command: Rush, caller: BookerDep) -> RushResult:
    """100 buyers ask for 30 seconds of one break at the same moment."""
    state = request.app.state
    async with transaction(state.engine, state.settings) as conn:
        advertisers = await state.queries.reference(conn, "advertisers")
        categories = await state.queries.reference(conn, "product_categories")
    buyers = await _buyers(state.booking, caller, command, advertisers, categories)

    timing.watch(state.engine)
    start = time.perf_counter()
    answers: list[Answer] = []

    def since_start(at: float | None) -> float | None:
        return None if at is None else round((at - start) * 1000, 2)

    async def ask(buyer: Buyer) -> None:
        seen = timing.Timing()
        timing.current.set(seen)  # each buyer is a task, with its own context
        outcome = await _hold(state.booking, caller, buyer.line_id, command.break_id)
        end = time.perf_counter()
        unlocked = seen.unlocked or (end if seen.locked else None)
        answers.append(
            Answer(
                advertiser=buyer.advertiser,
                category=buyer.category,
                outcome=outcome,
                connected_ms=since_start(seen.connected),
                locked_ms=since_start(seen.locked),
                unlocked_ms=since_start(unlocked),
                ms=round((end - start) * 1000, 2),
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
