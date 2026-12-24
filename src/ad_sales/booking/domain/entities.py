"""What the use cases work with. Plain data, read under row locks."""

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from uuid import UUID


@dataclass(frozen=True, slots=True)
class Line:
    """An order line with the terms its spots copy."""

    id: UUID
    daypart_id: UUID
    flight_start: date
    flight_end: date  # inclusive
    length_seconds: int
    spots_per_week: int
    rate_cents: int
    advertiser_id: UUID
    product_category_id: UUID
    class_rank: int
    class_kind: str
    notice: timedelta


@dataclass(frozen=True, slots=True)
class Break:
    id: UUID
    daypart_id: UUID
    airs_at: datetime
    broadcast_date: date
    capacity_seconds: int
    booked_seconds: int

    @property
    def remaining_seconds(self) -> int:
        return self.capacity_seconds - self.booked_seconds

    @property
    def broadcast_week(self) -> date:
        """The Monday its broadcast week starts on."""
        return self.broadcast_date - timedelta(days=self.broadcast_date.weekday())


@dataclass(frozen=True, slots=True)
class Hold:
    id: UUID
    order_line_id: UUID
    purpose: str
    status: str
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class Spot:
    id: UUID
    order_line_id: UUID
    break_id: UUID
    hold_id: UUID | None
    status: str
    position: str
    length_seconds: int
    airs_at: datetime
    created_at: datetime
    advertiser_id: UUID
    product_category_id: UUID
    rate_cents: int
    class_rank: int
    class_kind: str
    notice: timedelta
    preempted_by_spot_id: UUID | None


@dataclass(frozen=True, slots=True)
class NewSpot:
    id: UUID
    break_id: UUID
    airs_at: datetime
    position: str = "any"


@dataclass(frozen=True, slots=True)
class Offer:
    id: UUID
    preempted_spot_id: UUID
    hold_id: UUID
    status: str
