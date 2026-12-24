"""The interface other modules may use: service Protocol, DTOs, event models."""

from datetime import date, datetime
from typing import Annotated, Literal, Protocol, Self
from uuid import UUID

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    TypeAdapter,
    model_validator,
)

MAX_SPOTS = 100
Position = Literal["any", "first", "last"]


class Command(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class View(BaseModel):
    model_config = ConfigDict(from_attributes=True, frozen=True)


class Caller(BaseModel):
    """Who asks, and the key that makes a retried write return the first result."""

    client_id: UUID
    name: str
    role: str
    idempotency_key: str | None = None


# --- commands ----------------------------------------------------------------


class CreateOrder(Command):
    advertiser_id: UUID
    product_category_id: UUID
    agency: str | None = Field(default=None, max_length=200)
    estimate_number: str | None = Field(default=None, max_length=100)


class CreateLine(Command):
    daypart_id: UUID
    class_id: UUID
    flight_start: date
    flight_end: date = Field(description="Inclusive")
    length_seconds: Literal[15, 30, 60]
    spots_per_week: int = Field(gt=0, le=1_000)
    rate_cents: int = Field(ge=0, le=10**12)

    @model_validator(mode="after")
    def _flight_not_empty(self) -> Self:
        if self.flight_end < self.flight_start:
            raise ValueError("flight_end is before flight_start")
        return self


class SpotRequest(Command):
    break_id: UUID
    position: Position = "any"


class PlaceHold(Command):
    order_line_id: UUID
    spots: Annotated[list[SpotRequest], Field(min_length=1, max_length=MAX_SPOTS)]
    ttl_seconds: int = Field(default=900, ge=60, le=86_400)


class Preempt(Command):
    order_line_id: UUID
    break_ids: Annotated[list[UUID], Field(min_length=1, max_length=MAX_SPOTS)]

    @model_validator(mode="after")
    def _one_spot_per_break(self) -> Self:
        if len(set(self.break_ids)) != len(self.break_ids):
            raise ValueError("a break may be named only once")
        return self


class CreateOffer(Command):
    break_id: UUID
    ttl_seconds: int = Field(default=72 * 3_600, ge=60, le=7 * 86_400)


class AvailsQuery(Command):
    model_config = ConfigDict(populate_by_name=True, extra="forbid", frozen=True)

    daypart_id: UUID
    start: AwareDatetime = Field(alias="from")
    end: AwareDatetime = Field(alias="to")
    length: Literal[15, 30, 60] = 30
    product_category_id: UUID | None = None
    advertiser_id: UUID | None = None
    class_id: UUID | None = None
    rate_cents: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def _range_and_pairs(self) -> Self:
        days = (self.end - self.start).total_seconds() / 86_400
        if not 0 < days <= 35:
            raise ValueError("the range must be longer than 0 and at most 35 days")
        if (self.product_category_id is None) != (self.advertiser_id is None):
            raise ValueError("pass product_category_id and advertiser_id together")
        if (self.class_id is None) != (self.rate_cents is None):
            raise ValueError("pass class_id and rate_cents together")
        return self


# --- views -------------------------------------------------------------------


class OrderView(View):
    id: UUID
    advertiser_id: UUID
    product_category_id: UUID
    agency: str | None
    estimate_number: str | None


class LineView(View):
    id: UUID
    order_id: UUID
    daypart_id: UUID
    class_id: UUID
    flight_start: date
    flight_end: date
    length_seconds: int
    spots_per_week: int
    rate_cents: int


class SpotView(View):
    id: UUID
    order_line_id: UUID
    break_id: UUID
    hold_id: UUID | None
    status: str
    position: str
    length_seconds: int
    airs_at: datetime
    rate_cents: int
    preempted_by_spot_id: UUID | None


class HoldView(View):
    id: UUID
    order_line_id: UUID
    purpose: str
    status: str
    expires_at: datetime
    spots: list[SpotView]


class PreemptionView(View):
    spots: list[SpotView]
    preempted: list[SpotView]


class OfferView(View):
    id: UUID
    preempted_spot_id: UUID
    status: str
    hold: HoldView = Field(description="The replacement, held until it expires")


class HistoryEntry(View):
    at: datetime
    from_status: str | None
    to_status: str
    actor: str
    reason: str | None
    trace_id: str | None


class AvailView(View):
    break_id: UUID
    program: str
    airs_at: datetime
    broadcast_date: date
    capacity_seconds: int
    remaining_seconds: int
    separation_conflict: bool
    fits: bool = Field(description="Has the seconds, and no competitor is in it")
    winnable_seconds: int = Field(
        description="Seconds the given class and rate could preempt"
    )


AVAILS = TypeAdapter(list[AvailView])


class Page[T](BaseModel):
    items: list[T]
    next_cursor: str | None = None


# --- events --------------------------------------------------------------------


class EventData(BaseModel):
    """What happened. Consumers must ignore fields they don't know."""

    model_config = ConfigDict(frozen=True)


class SpotRef(EventData):
    spot_id: UUID
    break_id: UUID


class HoldPlaced(EventData):
    hold_id: UUID
    order_line_id: UUID
    purpose: str
    expires_at: AwareDatetime
    spots: list[SpotRef]


class HoldEnded(EventData):
    hold_id: UUID
    order_line_id: UUID
    purpose: str


class SpotsConfirmed(EventData):
    order_line_id: UUID
    hold_id: UUID | None = Field(description="None when booked by preempting")
    spots: list[SpotRef]


class SpotPreempted(EventData):
    spot_id: UUID
    break_id: UUID
    order_line_id: UUID
    preempted_by_spot_id: UUID


class SpotCancelled(EventData):
    spot_id: UUID
    break_id: UUID
    order_line_id: UUID


class OfferChanged(EventData):
    offer_id: UUID
    preempted_spot_id: UUID
    hold_id: UUID


EVENTS: dict[str, type[EventData]] = {
    "booking.hold.placed.v1": HoldPlaced,
    "booking.hold.released.v1": HoldEnded,
    "booking.hold.expired.v1": HoldEnded,
    "booking.spots.confirmed.v1": SpotsConfirmed,
    "booking.spot.preempted.v1": SpotPreempted,
    "booking.spot.cancelled.v1": SpotCancelled,
    "booking.makegood.offered.v1": OfferChanged,
    "booking.makegood.accepted.v1": OfferChanged,
    "booking.makegood.rejected.v1": OfferChanged,
    "booking.makegood.expired.v1": OfferChanged,
}


class CloudEvent[T: EventData](BaseModel):
    """The CloudEvents 1.0 envelope, with its distributed tracing extension."""

    specversion: Literal["1.0"] = "1.0"
    id: UUID
    source: str = "ad-sales/booking"
    type: str
    time: AwareDatetime
    datacontenttype: Literal["application/json"] = "application/json"
    traceparent: str | None = None
    data: T


# --- the service -------------------------------------------------------------


class BookingService(Protocol):
    async def create_order(self, caller: Caller, command: CreateOrder) -> OrderView: ...

    async def create_line(
        self, caller: Caller, order_id: UUID, command: CreateLine
    ) -> LineView: ...

    async def place_hold(self, caller: Caller, command: PlaceHold) -> HoldView: ...

    async def confirm_hold(self, caller: Caller, hold_id: UUID) -> HoldView: ...

    async def release_hold(self, caller: Caller, hold_id: UUID) -> HoldView: ...

    async def cancel_spot(self, caller: Caller, spot_id: UUID) -> SpotView: ...

    async def preempt(self, caller: Caller, command: Preempt) -> PreemptionView: ...

    async def create_offer(
        self, caller: Caller, spot_id: UUID, command: CreateOffer
    ) -> OfferView: ...

    async def accept_offer(self, caller: Caller, offer_id: UUID) -> OfferView: ...

    async def reject_offer(self, caller: Caller, offer_id: UUID) -> OfferView: ...

    async def get_offer(self, offer_id: UUID) -> OfferView: ...

    async def get_hold(self, hold_id: UUID) -> HoldView: ...

    async def avails(self, query: AvailsQuery) -> list[AvailView]: ...
