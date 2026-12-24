"""What the use cases need from the outside, implemented in ``adapters``."""

from collections.abc import Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Protocol
from uuid import UUID

from ad_sales.booking.domain.entities import (
    Break,
    Hold,
    Line,
    NewSpot,
    Offer,
    Spot,
)
from ad_sales.booking.public import (
    AvailsQuery,
    AvailView,
    CreateLine,
    CreateOrder,
    EventData,
    LineView,
    OrderView,
)


@dataclass(frozen=True, slots=True)
class StoredResponse:
    request_hash: bytes
    response: dict[str, Any]


class Store(Protocol):
    """The booking tables, inside one transaction.

    ``lock_*`` methods take row locks. Call them in the global order:
    order_lines, breaks, holds, spots, makegood_offers.
    """

    def savepoint(self) -> AbstractAsyncContextManager[object]: ...

    async def lock_line(self, line_id: UUID) -> Line | None: ...
    async def lock_breaks(self, break_ids: Sequence[UUID]) -> list[Break]: ...
    async def lock_hold(self, hold_id: UUID) -> Hold | None: ...
    async def lock_spots(self, spot_ids: Sequence[UUID]) -> list[Spot]: ...
    async def lock_live_spots(self, break_ids: Sequence[UUID]) -> list[Spot]: ...
    async def lock_breaks_with_expired_holds(self, limit: int) -> list[UUID]: ...
    async def lock_expired_holds(
        self, break_ids: Sequence[UUID], now: datetime
    ) -> list[UUID]: ...

    async def clock(self, break_ids: Sequence[UUID] = ()) -> tuple[datetime, bool]:
        """The database's time now, and if these breaks have expired holds."""
        ...

    async def add_seconds(self, needs: Sequence[tuple[UUID, int]]) -> set[UUID]:
        """The guarded update. Returns the breaks that had room."""
        ...

    async def live_spots_per_week(self, line_id: UUID) -> dict[date, int]: ...
    async def insert_hold(self, hold: Hold) -> None: ...
    async def insert_spots(
        self, line: Line, spots: Sequence[NewSpot], hold: Hold | None
    ) -> None: ...
    async def confirm_hold(self, hold_id: UUID) -> bool:
        """False when the database clock is past the hold's expiry."""
        ...

    async def end_hold(self, hold_id: UUID, status: str) -> None:
        """Close a hold and its spots; their seconds go back."""
        ...

    async def cancel_spot(self, spot: Spot) -> None: ...
    async def expire_holds(self, hold_ids: Sequence[UUID]) -> list[Hold]:
        """Mark active holds expired. Returns only the ones this call changed."""
        ...

    async def expire_spots(
        self, hold_ids: Sequence[UUID], break_ids: Sequence[UUID]
    ) -> int: ...

    async def get_hold(self, hold_id: UUID) -> Hold | None: ...
    async def get_spot(self, spot_id: UUID) -> Spot | None: ...
    async def replace_spots(
        self,
        line: Line,
        new: Sequence[NewSpot],
        victims: Sequence[UUID],
        now: datetime,
    ) -> None:
        """Insert confirmed spots, and mark the victims preempted by them."""
        ...

    async def get_offer(self, offer_id: UUID) -> Offer | None: ...
    async def has_open_offer(self, spot_id: UUID) -> bool: ...
    async def insert_offer(self, offer: Offer) -> None: ...
    async def close_offer(self, offer_id: UUID, status: str) -> None: ...
    async def expire_offers(self, hold_ids: Sequence[UUID]) -> list[Offer]: ...
    async def mark_made_good(self, spot_id: UUID) -> None: ...
    async def get_spots(self, spot_ids: Sequence[UUID]) -> list[Spot]: ...
    async def spots_of_hold(self, hold_id: UUID) -> list[Spot]: ...
    async def insert_order(self, command: CreateOrder) -> OrderView: ...
    async def insert_line(self, order_id: UUID, command: CreateLine) -> LineView: ...
    async def avails(self, query: AvailsQuery) -> list[AvailView]: ...

    async def had_offer(self, spot_id: UUID) -> bool:
        """Whether the spot has, or ever had, a makegood offer."""
        ...

    async def makegood_candidates(self, spot_id: UUID, limit: int) -> list[UUID]: ...

    async def emit(self, *events: tuple[str, EventData]) -> None:
        """Write events to the outbox, in this transaction."""
        ...

    async def first_receipt(self, consumer: str, message_id: UUID) -> bool:
        """Write the inbox row. False if the consumer already had the message."""
        ...

    async def claim_key(
        self, client_id: UUID, key: str, request_hash: bytes
    ) -> StoredResponse | None:
        """Take the key, or return what the first request with it answered."""
        ...

    async def save_response(
        self, client_id: UUID, key: str, response: dict[str, Any]
    ) -> None: ...


class UnitOfWork(Protocol):
    def begin(
        self, *, actor: str, reason: str
    ) -> AbstractAsyncContextManager[Store]: ...


class MaintenanceQueries(Protocol):
    """Set-based queries of the periodic loops. ``conn``: a database connection."""

    async def check_invariants(self, conn: Any) -> dict[str, int]: ...
    async def purge(self, conn: Any) -> bool:
        """Delete one batch of old rows. True if there may be more."""
        ...

    async def gauges(self, conn: Any) -> dict[str, float]: ...
    async def loop_ages(self, conn: Any) -> dict[str, float]: ...
