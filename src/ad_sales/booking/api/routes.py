"""Routes under ``/v1/booking``. Thin: parse, call the service, answer."""

import base64
import binascii
from collections.abc import AsyncGenerator, Sequence
from typing import Annotated, Any, Literal, Protocol
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response
from sqlalchemy.ext.asyncio import AsyncConnection

from ad_sales.booking.api.auth import (
    BookerDep,
    CancellerDep,
    OffererDep,
    PreempterDep,
    authenticate,
)
from ad_sales.booking.api.errors import ApiError
from ad_sales.booking.public import (
    AVAILS,
    AvailsQuery,
    AvailView,
    BookingService,
    CreateLine,
    CreateOffer,
    CreateOrder,
    HistoryEntry,
    HoldView,
    LineView,
    OfferView,
    OrderView,
    Page,
    PlaceHold,
    Preempt,
    PreemptionView,
    SpotView,
)
from ad_sales.platform.db import transaction

PROBLEMS: dict[int | str, dict[str, Any]] = {
    status: {"description": description, "content": {"application/problem+json": {}}}
    for status, description in {
        401: "unauthenticated",
        403: "forbidden",
        404: "not_found",
        409: "Refused: break_full, separation_conflict, position_taken, break_aired, "
        "break_outside_line, spots_per_week_exceeded, preemption_not_possible, "
        "offer_exists, invalid_state",
        410: "hold_expired",
        413: "request_too_large",
        422: "validation_failed, idempotency_key_reused",
        503: "Retryable: lock_timeout, dependency_unavailable, request_timeout",
    }.items()
}

router = APIRouter(
    prefix="/v1/booking",
    tags=["booking"],
    dependencies=[Depends(authenticate)],
    responses=PROBLEMS,
)


async def _service(request: Request) -> BookingService:
    return request.app.state.booking


async def _connection(request: Request) -> AsyncGenerator[AsyncConnection]:
    async with transaction(request.app.state.engine, request.app.state.settings) as c:
        yield c


async def _queries(request: Request) -> Any:
    return request.app.state.queries


Service = Annotated[BookingService, Depends(_service)]
# "function": the connection is back in the pool before the answer is sent.
Conn = Annotated[AsyncConnection, Depends(_connection, scope="function")]
# The query functions live in adapters, which api can't import: wiring sets them.
Queries = Annotated[Any, Depends(_queries)]
Limit = Annotated[int, Query(ge=1, le=200)]


class _HasId(Protocol):
    @property
    def id(self) -> UUID: ...


def _after(cursor: str | None) -> UUID | None:
    if cursor is None:
        return None
    try:
        return UUID(bytes=base64.urlsafe_b64decode(cursor + "=="))
    except (ValueError, binascii.Error) as exc:
        raise ApiError(422, "validation_failed", "invalid cursor") from exc


def _page[T: _HasId](items: Sequence[T], limit: int) -> Page[T]:
    """``items`` has one more row than ``limit`` when there is a next page."""
    kept = list(items[:limit])
    if len(items) <= limit:
        return Page(items=kept)
    cursor = base64.urlsafe_b64encode(kept[-1].id.bytes).decode().rstrip("=")
    return Page(items=kept, next_cursor=cursor)


# --- reference data ------------------------------------------------------------


def _reference(path: str, table: str) -> None:
    async def read(conn: Conn, queries: Queries) -> list[dict[str, Any]]:
        return await queries.reference(conn, table)

    router.add_api_route(path, read, methods=["GET"], name=f"list_{table}")


_reference("/stations", "stations")
_reference("/dayparts", "dayparts")
_reference("/classes-of-time", "classes_of_time")
_reference("/product-categories", "product_categories")
_reference("/advertisers", "advertisers")


@router.get("/avails", response_model=list[AvailView])
async def avails(service: Service, query: Annotated[AvailsQuery, Query()]) -> Response:
    # Written out here: FastAPI would check and convert every row again.
    found = await service.avails(query)
    return Response(AVAILS.dump_json(found), media_type="application/json")


# --- orders and lines ----------------------------------------------------------


@router.post("/orders", status_code=201)
async def create_order(
    command: CreateOrder, caller: BookerDep, service: Service
) -> OrderView:
    return await service.create_order(caller, command)


@router.get("/orders")
async def list_orders(
    conn: Conn, queries: Queries, cursor: str | None = None, limit: Limit = 50
) -> Page[OrderView]:
    found = await queries.list_orders(conn, after=_after(cursor), limit=limit + 1)
    return _page(found, limit)


@router.get("/orders/{order_id}")
async def get_order(order_id: UUID, conn: Conn, queries: Queries) -> OrderView:
    order = await queries.get_order(conn, order_id)
    if order is None:
        raise ApiError(404, "not_found", "no such order")
    return order


@router.post("/orders/{order_id}/lines", status_code=201)
async def create_line(
    order_id: UUID, command: CreateLine, caller: BookerDep, service: Service
) -> LineView:
    return await service.create_line(caller, order_id, command)


@router.get("/orders/{order_id}/lines")
async def list_lines(order_id: UUID, conn: Conn, queries: Queries) -> list[LineView]:
    return await queries.lines(conn, order_id=order_id)


@router.get("/order-lines/{line_id}")
async def get_line(line_id: UUID, conn: Conn, queries: Queries) -> LineView:
    lines = await queries.lines(conn, line_id=line_id)
    if not lines:
        raise ApiError(404, "not_found", "no such order line")
    return lines[0]


# --- holds -----------------------------------------------------------------------


@router.post("/holds", status_code=201)
async def place_hold(
    command: PlaceHold, caller: BookerDep, service: Service
) -> HoldView:
    return await service.place_hold(caller, command)


@router.get("/holds/{hold_id}")
async def get_hold(hold_id: UUID, service: Service) -> HoldView:
    return await service.get_hold(hold_id)


@router.post("/holds/{hold_id}/confirm")
async def confirm_hold(hold_id: UUID, caller: BookerDep, service: Service) -> HoldView:
    return await service.confirm_hold(caller, hold_id)


@router.post("/holds/{hold_id}/release")
async def release_hold(hold_id: UUID, caller: BookerDep, service: Service) -> HoldView:
    return await service.release_hold(caller, hold_id)


# --- spots ----------------------------------------------------------------------


@router.get("/spots")
async def list_spots(
    order_line_id: UUID,
    conn: Conn,
    queries: Queries,
    cursor: str | None = None,
    limit: Limit = 50,
) -> Page[SpotView]:
    found = await queries.list_spots(
        conn, line_id=order_line_id, after=_after(cursor), limit=limit + 1
    )
    return _page(found, limit)


@router.get("/spots/{spot_id}/history")
async def spot_history(
    spot_id: UUID, conn: Conn, queries: Queries
) -> list[HistoryEntry]:
    entries = await queries.history(conn, spot_id)
    if not entries:
        raise ApiError(404, "not_found", "no such spot")
    return entries


@router.post("/spots/{spot_id}/cancel")
async def cancel_spot(
    spot_id: UUID, caller: CancellerDep, service: Service
) -> SpotView:
    return await service.cancel_spot(caller, spot_id)


# --- preemption and makegoods ------------------------------------------------------


@router.post("/preemptions", status_code=201)
async def preempt(
    command: Preempt, caller: PreempterDep, service: Service
) -> PreemptionView:
    return await service.preempt(caller, command)


@router.post("/spots/{spot_id}/makegood-offers", status_code=201)
async def create_offer(
    spot_id: UUID, command: CreateOffer, caller: OffererDep, service: Service
) -> OfferView:
    return await service.create_offer(caller, spot_id, command)


@router.get("/makegood-offers")
async def list_offers(
    conn: Conn,
    queries: Queries,
    status: Literal["offered", "accepted", "rejected", "expired"] = "offered",
    cursor: str | None = None,
    limit: Limit = 50,
) -> Page[OfferView]:
    found = await queries.list_offers(
        conn, status=status, after=_after(cursor), limit=limit + 1
    )
    return _page(found, limit)


@router.get("/makegood-offers/{offer_id}")
async def get_offer(offer_id: UUID, service: Service) -> OfferView:
    return await service.get_offer(offer_id)


@router.post("/makegood-offers/{offer_id}/accept")
async def accept_offer(
    offer_id: UUID, caller: BookerDep, service: Service
) -> OfferView:
    return await service.accept_offer(caller, offer_id)


@router.post("/makegood-offers/{offer_id}/reject")
async def reject_offer(
    offer_id: UUID, caller: BookerDep, service: Service
) -> OfferView:
    return await service.reject_offer(caller, offer_id)
