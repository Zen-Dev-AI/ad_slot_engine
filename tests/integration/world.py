"""A small station to book on, and shortcuts to set up and inspect it."""

from datetime import UTC, date, datetime, timedelta
from typing import Any, LiteralString, cast
from uuid import UUID, uuid4, uuid7

import psycopg

from ad_sales.booking.adapters.maintenance import PgMaintenance
from ad_sales.booking.adapters.store import PgUnitOfWork
from ad_sales.booking.api.auth import hash_key
from ad_sales.booking.public import (
    Caller,
    CreateOffer,
    HoldView,
    OfferView,
    PlaceHold,
    Preempt,
    PreemptionView,
    SpotRequest,
)
from ad_sales.booking.services import holds
from ad_sales.booking.services.booking import Booking
from ad_sales.platform.config import Settings
from ad_sales.platform.db import create_engine, transaction

CLASSES = {
    "FIXED": ("fixed", 40, timedelta(0)),
    "P1": ("with_notice", 30, timedelta(days=14)),
    "P2": ("with_notice", 20, timedelta(days=7)),
    "IP": ("immediate", 10, timedelta(0)),
}


class World:
    def __init__(self, settings: Settings, owner: psycopg.Connection) -> None:
        self.settings = settings
        self.owner = owner
        self.engine = create_engine(settings, service_name="test", pool_size=30)
        self.uow = PgUnitOfWork(self.engine, settings)
        self.booking = Booking(self.uow)
        self.station = self.insert(
            "stations",
            call_sign="WTST",
            time_zone="America/New_York",
            broadcast_day_start="05:00",
        )
        self.daypart = self.insert("dayparts", station_id=self.station, code="NEWS")
        self.classes = {
            code: self.insert(
                "classes_of_time",
                station_id=self.station,
                code=code,
                kind=kind,
                rank=rank,
                notice=notice,
            )
            for code, (kind, rank, notice) in CLASSES.items()
        }
        self.caller = self.new_caller("ae")
        self._names: dict[tuple[str, str], UUID] = {}
        self._minutes = 0

    def sql(self, query: str, *params: Any) -> list[Any]:
        """Rows, or plain values when the query returns one column."""
        cursor = self.owner.execute(cast("LiteralString", query), params)
        if cursor.description is None:
            return []
        rows = cursor.fetchall()
        return [row[0] for row in rows] if len(cursor.description) == 1 else rows

    def insert(self, table: str, **values: Any) -> UUID:
        columns = ", ".join(values)
        marks = ", ".join(["%s"] * len(values))
        query = f"INSERT INTO {table} ({columns}) VALUES ({marks}) RETURNING id"
        return self.sql(query, *values.values())[0]

    def named(self, table: str, name: str) -> UUID:
        if (table, name) not in self._names:
            self._names[table, name] = self.insert(table, name=name)
        return self._names[table, name]

    def new_caller(self, role: str) -> Caller:
        name = f"{role}-{uuid4().hex[:8]}"
        key_hash = hash_key(f"key-{name}")
        id_ = self.insert("api_clients", name=name, role=role, key_hash=key_hash)
        return Caller(client_id=id_, name=name, role=role)

    def keyed(self, key: str) -> Caller:
        return self.caller.model_copy(update={"idempotency_key": key})

    def new_break(
        self, capacity: int = 120, airs_in: timedelta = timedelta(days=30)
    ) -> UUID:
        self._minutes += 1  # one break per station per moment
        airs_at = datetime.now(UTC) + airs_in + timedelta(microseconds=self._minutes)
        return self.insert(
            "breaks",
            station_id=self.station,
            daypart_id=self.daypart,
            program="News",
            airs_at=airs_at,
            broadcast_date=airs_at.date(),
            capacity_seconds=capacity,
        )

    def new_line(
        self,
        advertiser: str = "Ace Autos",
        category: str = "cars",
        *,
        cls: str = "IP",
        rate: int = 10_000,
        length: int = 30,
        per_week: int = 1_000,
        flight: tuple[date, date] = (date(2020, 1, 1), date(2100, 1, 1)),
    ) -> UUID:
        order = self.insert(
            "orders",
            advertiser_id=self.named("advertisers", advertiser),
            product_category_id=self.named("product_categories", category),
        )
        return self.insert(
            "order_lines",
            order_id=order,
            daypart_id=self.daypart,
            class_id=self.classes[cls],
            flight=f"[{flight[0]},{flight[1]}]",
            length_seconds=length,
            spots_per_week=per_week,
            rate_cents=rate,
        )

    async def hold(
        self, line: UUID, *breaks: UUID | SpotRequest, ttl: int = 900
    ) -> HoldView:
        spots = [
            b if isinstance(b, SpotRequest) else SpotRequest(break_id=b) for b in breaks
        ]
        command = PlaceHold(order_line_id=line, spots=spots, ttl_seconds=ttl)
        return await self.booking.place_hold(self.caller, command)

    async def book(self, line: UUID, *breaks: UUID | SpotRequest) -> HoldView:
        hold = await self.hold(line, *breaks)
        return await self.booking.confirm_hold(self.caller, hold.id)

    async def preempt(self, line: UUID, *breaks: UUID) -> PreemptionView:
        command = Preempt(order_line_id=line, break_ids=list(breaks))
        return await self.booking.preempt(self.caller, command)

    async def bumped(self) -> tuple[UUID, UUID]:
        """A line, and its spot that was just preempted."""
        line, break_id = self.new_line(), self.new_break(30)
        await self.book(line, break_id)
        bumper = self.new_line("Law", "law", rate=20_000)
        view = await self.preempt(bumper, break_id)
        return line, view.preempted[0].id

    async def offer(self, spot: UUID, break_id: UUID, ttl: int = 3_600) -> OfferView:
        command = CreateOffer(break_id=break_id, ttl_seconds=ttl)
        return await self.booking.create_offer(self.caller, spot, command)

    def expire(self, *holds: UUID) -> None:
        """Move holds into the past: the database clock can't be set forward.

        By an hour, because Docker Desktop's clock can jump back by seconds.
        """
        ids = list(holds)
        self.sql(
            "UPDATE holds SET expires_at = now() - interval '1 h' WHERE id = ANY(%s)",
            ids,
        )
        self.sql(
            "UPDATE spots SET hold_expires_at = now() - interval '1 h'"
            " WHERE hold_id = ANY(%s) AND status = 'held'",
            ids,
        )

    def air(self, break_id: UUID) -> None:
        """Move a break, and its spots, into the past."""
        past = datetime.now(UTC) - timedelta(minutes=5)
        self.sql("UPDATE breaks SET airs_at = %s WHERE id = %s", past, break_id)
        self.sql(
            "UPDATE spots SET airs_at = %s, hold_expires_at = CASE status"
            " WHEN 'held' THEN least(hold_expires_at, %s) END WHERE break_id = %s",
            past,
            past,
            break_id,
        )

    async def sweep(self, limit: int = 500) -> int:
        async with self.uow.begin(actor="sweeper", reason="test") as store:
            return await holds.sweep(store, limit)

    def booked(self, break_id: UUID) -> int:
        return self.sql("SELECT booked_seconds FROM breaks WHERE id = %s", break_id)[0]

    def statuses(self, table: str, *ids: UUID) -> list[str]:
        found = dict(
            self.sql(f"SELECT id, status FROM {table} WHERE id = ANY(%s)", list(ids))
        )
        return [found[i] for i in ids]

    async def assert_invariants(self) -> None:
        async with transaction(self.engine, self.settings) as conn:
            found = await PgMaintenance(self.settings).check_invariants(conn)
        assert found == {"capacity": 0, "drift": 0, "separation": 0}

    def raw_spot(self, line: UUID, break_id: UUID, **overrides: Any) -> UUID:
        """Write a spot directly, bypassing the service and its counter."""
        row = self.sql(
            "SELECT l.length_seconds, o.advertiser_id, o.product_category_id,"
            " l.rate_cents, c.rank, c.kind, c.notice, b.airs_at"
            " FROM order_lines l JOIN orders o ON o.id = l.order_id"
            " JOIN classes_of_time c ON c.id = l.class_id, breaks b"
            " WHERE l.id = %s AND b.id = %s",
            line,
            break_id,
        )[0]
        columns = [
            "length_seconds",
            "advertiser_id",
            "product_category_id",
            "rate_cents",
            "class_rank",
            "class_kind",
            "notice",
            "airs_at",
        ]
        values = {
            "id": uuid7(),
            "order_line_id": line,
            "break_id": break_id,
            "status": "confirmed",
            **dict(zip(columns, row, strict=True)),
            **overrides,
        }
        return self.insert("spots", **values)
