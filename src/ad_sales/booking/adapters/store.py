"""The booking tables in Postgres. Set-based SQL, one round trip per step."""

import json
import time
from collections.abc import AsyncGenerator, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import UTC, date, datetime
from functools import lru_cache
from typing import Any
from uuid import UUID, uuid7

from opentelemetry import trace
from sqlalchemy import TextClause
from sqlalchemy import text as parse
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from ad_sales.booking.adapters import locks
from ad_sales.booking.domain.entities import (
    Break,
    Hold,
    Line,
    NewSpot,
    Offer,
    Spot,
)
from ad_sales.booking.domain.errors import BookingError, Code
from ad_sales.booking.public import (
    AVAILS,
    AvailsQuery,
    AvailView,
    CloudEvent,
    CreateLine,
    CreateOrder,
    EventData,
    LineView,
    OrderView,
)
from ad_sales.booking.services.metrics import lock_wait
from ad_sales.booking.services.ports import StoredResponse
from ad_sales.platform.config import Settings
from ad_sales.platform.db import transaction
from ad_sales.platform.tracing import current_traceparent

# Parsing a statement's text costs about as much as sending it. The set of texts
# is fixed: values are always parameters.
text = lru_cache(maxsize=256)(parse)

HOLD_COLUMNS = "id, order_line_id, purpose, status, expires_at"
OFFER_COLUMNS = "id, preempted_spot_id, hold_id, status"


class PgStore:
    def __init__(self, conn: AsyncConnection) -> None:
        self.conn = conn

    def savepoint(self) -> AbstractAsyncContextManager[object]:
        return self.conn.begin_nested()

    async def _all[T](self, cls: type[T], sql: TextClause, **params: Any) -> list[T]:
        rows = await self.conn.execute(sql, params)
        return [cls(**row) for row in rows.mappings()]

    async def _one[T](self, cls: type[T], sql: TextClause, **params: Any) -> T | None:
        row = (await self.conn.execute(sql, params)).mappings().one_or_none()
        return cls(**row) if row else None

    # --- locks ---------------------------------------------------------------

    async def lock_line(self, line_id: UUID) -> Line | None:
        return await self._one(Line, locks.LINE, id=line_id)

    async def lock_breaks(self, break_ids: Sequence[UUID]) -> list[Break]:
        start = time.perf_counter()
        try:
            return await self._all(Break, locks.BREAKS, ids=list(break_ids))
        finally:
            lock_wait.record(time.perf_counter() - start)

    async def lock_hold(self, hold_id: UUID) -> Hold | None:
        return await self._one(Hold, locks.HOLD, id=hold_id)

    async def lock_spots(self, spot_ids: Sequence[UUID]) -> list[Spot]:
        return await self._all(Spot, locks.SPOTS, ids=list(spot_ids))

    async def lock_live_spots(self, break_ids: Sequence[UUID]) -> list[Spot]:
        return await self._all(Spot, locks.LIVE_SPOTS, break_ids=list(break_ids))

    async def lock_breaks_with_expired_holds(self, limit: int) -> list[UUID]:
        rows = await self.conn.scalars(
            locks.BREAKS_WITH_EXPIRED_HOLDS, {"limit": limit}
        )
        return list(rows)

    async def lock_expired_holds(
        self, break_ids: Sequence[UUID], now: datetime
    ) -> list[UUID]:
        rows = await self.conn.scalars(
            locks.EXPIRED_HOLDS, {"break_ids": list(break_ids), "now": now}
        )
        return list(rows)

    # --- the write path ------------------------------------------------------

    async def clock(self, break_ids: Sequence[UUID] = ()) -> tuple[datetime, bool]:
        sql = text("""
            SELECT t.now, EXISTS (
                SELECT FROM booking.spots
                WHERE break_id = ANY(CAST(:ids AS uuid[])) AND status = 'held'
                  AND hold_expires_at <= t.now)
            FROM (SELECT clock_timestamp() AS now OFFSET 0) t
        """)
        row = (await self.conn.execute(sql, {"ids": list(break_ids)})).one()
        return row[0], row[1]

    async def add_seconds(self, needs: Sequence[tuple[UUID, int]]) -> set[UUID]:
        # Summed per break first: UPDATE ... FROM applies only one joined row
        # per target row, and a bookend pair names its break twice.
        sql = text("""
            UPDATE booking.breaks b SET booked_seconds = b.booked_seconds + r.need
            FROM (SELECT break_id, sum(seconds)::int AS need
                  FROM unnest(CAST(:ids AS uuid[]), CAST(:seconds AS int[]))
                       AS x(break_id, seconds)
                  GROUP BY break_id) r
            WHERE b.id = r.break_id
              AND b.booked_seconds + r.need <= b.capacity_seconds
            RETURNING b.id
        """)
        params = {"ids": [n[0] for n in needs], "seconds": [n[1] for n in needs]}
        return set(await self.conn.scalars(sql, params))

    async def live_spots_per_week(self, line_id: UUID) -> dict[date, int]:
        # A preempted spot still counts: the buyer is owed a makegood for it.
        # The makegood itself doesn't, or the pair would count twice.
        sql = text("""
            SELECT date_trunc('week', b.broadcast_date)::date AS week, count(*)
            FROM booking.spots s
            JOIN booking.breaks b ON b.id = s.break_id
            LEFT JOIN booking.holds h ON h.id = s.hold_id
            WHERE s.order_line_id = :id
              AND s.status IN ('held', 'confirmed', 'preempted', 'made_good')
              AND (h.purpose IS NULL OR h.purpose = 'sale')
            GROUP BY 1
        """)
        rows = await self.conn.execute(sql, {"id": line_id})
        return {row[0]: row[1] for row in rows}

    async def insert_hold(self, hold: Hold) -> None:
        sql = text(f"""
            INSERT INTO booking.holds ({HOLD_COLUMNS})
            VALUES (:id, :order_line_id, :purpose, :status, :expires_at)
        """)
        await self.conn.execute(
            sql,
            {
                "id": hold.id,
                "order_line_id": hold.order_line_id,
                "purpose": hold.purpose,
                "status": hold.status,
                "expires_at": hold.expires_at,
            },
        )

    async def insert_spots(
        self, line: Line, spots: Sequence[NewSpot], hold: Hold | None
    ) -> None:
        sql = text("""
            INSERT INTO booking.spots (
                id, break_id, airs_at, position, order_line_id, hold_id, status,
                hold_expires_at, length_seconds, advertiser_id, product_category_id,
                rate_cents, class_rank, class_kind, notice)
            SELECT x.id, x.break_id, x.airs_at, x.position, :line_id,
                   CAST(:hold_id AS uuid), :status, CAST(:expires_at AS timestamptz),
                   :length_seconds, :advertiser_id, :product_category_id, :rate_cents,
                   :class_rank, :class_kind, :notice
            FROM unnest(CAST(:ids AS uuid[]), CAST(:break_ids AS uuid[]),
                        CAST(:airs AS timestamptz[]), CAST(:positions AS text[]))
                 AS x(id, break_id, airs_at, position)
        """)
        params = {
            "ids": [s.id for s in spots],
            "break_ids": [s.break_id for s in spots],
            "airs": [s.airs_at for s in spots],
            "positions": [s.position for s in spots],
            "line_id": line.id,
            "hold_id": hold.id if hold else None,
            "status": "held" if hold else "confirmed",
            "expires_at": hold.expires_at if hold else None,
            "length_seconds": line.length_seconds,
            "advertiser_id": line.advertiser_id,
            "product_category_id": line.product_category_id,
            "rate_cents": line.rate_cents,
            "class_rank": line.class_rank,
            "class_kind": line.class_kind,
            "notice": line.notice,
        }
        try:
            await self.conn.execute(sql, params)
        except IntegrityError as exc:
            raise _refusal(exc) from exc

    async def confirm_hold(self, hold_id: UUID) -> bool:
        sql = text("""
            UPDATE booking.holds SET status = 'confirmed'
            WHERE id = :id AND status = 'active' AND expires_at > clock_timestamp()
        """)
        if (await self.conn.execute(sql, {"id": hold_id})).rowcount == 0:
            return False
        await self.conn.execute(
            text("""
                UPDATE booking.spots SET status = 'confirmed', hold_expires_at = NULL
                WHERE hold_id = :id AND status = 'held'
            """),
            {"id": hold_id},
        )
        return True

    async def end_hold(self, hold_id: UUID, status: str) -> None:
        params = {"id": hold_id, "status": status}
        await self.conn.execute(
            text("UPDATE booking.holds SET status = :status WHERE id = :id"), params
        )
        await self._close_spots("hold_id = :id AND status = 'held'", params)

    async def cancel_spot(self, spot: Spot) -> None:
        await self._close_spots("id = :id", {"id": spot.id, "status": "cancelled"})

    async def expire_holds(self, hold_ids: Sequence[UUID]) -> list[Hold]:
        sql = text(f"""
            UPDATE booking.holds SET status = 'expired'
            WHERE id = ANY(:ids) AND status = 'active'
            RETURNING {HOLD_COLUMNS}
        """)
        return await self._all(Hold, sql, ids=list(hold_ids))

    async def expire_spots(
        self, hold_ids: Sequence[UUID], break_ids: Sequence[UUID]
    ) -> int:
        return await self._close_spots(
            "hold_id = ANY(:holds) AND break_id = ANY(:breaks) AND status = 'held'",
            {
                "holds": list(hold_ids),
                "breaks": list(break_ids),
                "status": "expired",
            },
        )

    async def _close_spots(self, where: str, params: dict[str, Any]) -> int:
        """Take spots off the air and give their seconds back, in one statement."""
        sql = text(f"""
            WITH closed AS (
                UPDATE booking.spots SET status = :status, hold_expires_at = NULL
                WHERE {where}
                RETURNING break_id, length_seconds
            ), freed AS (
                UPDATE booking.breaks b
                SET booked_seconds = b.booked_seconds - c.seconds
                FROM (SELECT break_id, sum(length_seconds)::int AS seconds
                      FROM closed GROUP BY break_id) c
                WHERE b.id = c.break_id
            )
            SELECT count(*) FROM closed
        """)
        return await self.conn.scalar(sql, params) or 0

    async def replace_spots(
        self,
        line: Line,
        new: Sequence[NewSpot],
        victims: Sequence[UUID],
        now: datetime,
    ) -> None:
        # The victims point to the new spots, so those must exist first, and for
        # a moment two competitors share a break. Hence the deferred constraint.
        await self.conn.execute(
            text("SET CONSTRAINTS booking.spots_separation DEFERRED")
        )
        await self.insert_spots(line, new, None)
        await self.conn.execute(
            text("""
                UPDATE booking.spots v
                SET status = 'preempted', preempted_at = :now,
                    preempted_by_spot_id = b.id,
                    preempted_by_class_rank = b.class_rank,
                    preempted_by_rate_cents = b.rate_cents
                FROM booking.spots b
                WHERE v.id = ANY(CAST(:victims AS uuid[])) AND b.id = ANY(:new)
                  AND b.break_id = v.break_id
            """),
            {"now": now, "victims": list(victims), "new": [s.id for s in new]},
        )
        try:  # checked here, not at COMMIT, where nobody could answer for it
            await self.conn.execute(
                text("SET CONSTRAINTS booking.spots_separation IMMEDIATE")
            )
        except IntegrityError as exc:
            raise _refusal(exc) from exc

    # --- makegood offers -----------------------------------------------------

    async def get_offer(self, offer_id: UUID) -> Offer | None:
        sql = text(
            f"SELECT {OFFER_COLUMNS} FROM booking.makegood_offers WHERE id = :id"
        )
        return await self._one(Offer, sql, id=offer_id)

    async def has_open_offer(self, spot_id: UUID) -> bool:
        sql = text("""
            SELECT EXISTS (SELECT FROM booking.makegood_offers
                           WHERE preempted_spot_id = :id AND status = 'offered')
        """)
        return bool(await self.conn.scalar(sql, {"id": spot_id}))

    async def had_offer(self, spot_id: UUID) -> bool:
        sql = text("""
            SELECT EXISTS (SELECT FROM booking.makegood_offers
                           WHERE preempted_spot_id = :id)
        """)
        return bool(await self.conn.scalar(sql, {"id": spot_id}))

    async def insert_offer(self, offer: Offer) -> None:
        sql = text(f"""
            INSERT INTO booking.makegood_offers ({OFFER_COLUMNS})
            VALUES (:id, :spot_id, :hold_id, :status)
        """)
        params = {
            "id": offer.id,
            "spot_id": offer.preempted_spot_id,
            "hold_id": offer.hold_id,
            "status": offer.status,
        }
        try:
            await self.conn.execute(sql, params)
        except IntegrityError as exc:
            raise _refusal(exc) from exc

    async def close_offer(self, offer_id: UUID, status: str) -> None:
        # Its hold is locked and was active, so the offer is still open.
        sql = text("""
            UPDATE booking.makegood_offers SET status = :status
            WHERE id = :id AND status = 'offered'
        """)
        await self.conn.execute(sql, {"id": offer_id, "status": status})

    async def expire_offers(self, hold_ids: Sequence[UUID]) -> list[Offer]:
        sql = text(f"""
            UPDATE booking.makegood_offers SET status = 'expired'
            WHERE hold_id = ANY(:ids) AND status = 'offered'
            RETURNING {OFFER_COLUMNS}
        """)
        return await self._all(Offer, sql, ids=list(hold_ids))

    async def mark_made_good(self, spot_id: UUID) -> None:
        sql = text("""
            UPDATE booking.spots SET status = 'made_good'
            WHERE id = :id AND status = 'preempted'
        """)
        await self.conn.execute(sql, {"id": spot_id})

    # --- reads ---------------------------------------------------------------

    async def get_hold(self, hold_id: UUID) -> Hold | None:
        sql = text(f"SELECT {HOLD_COLUMNS} FROM booking.holds WHERE id = :id")
        return await self._one(Hold, sql, id=hold_id)

    async def get_spot(self, spot_id: UUID) -> Spot | None:
        sql = text(f"SELECT {locks.SPOT_COLUMNS} FROM booking.spots WHERE id = :id")
        return await self._one(Spot, sql, id=spot_id)

    async def get_spots(self, spot_ids: Sequence[UUID]) -> list[Spot]:
        sql = text(f"""
            SELECT {locks.SPOT_COLUMNS} FROM booking.spots
            WHERE id = ANY(:ids) ORDER BY airs_at, id
        """)
        return await self._all(Spot, sql, ids=list(spot_ids))

    async def spots_of_hold(self, hold_id: UUID) -> list[Spot]:
        sql = text(f"""
            SELECT {locks.SPOT_COLUMNS} FROM booking.spots
            WHERE hold_id = :id ORDER BY airs_at, id
        """)
        return await self._all(Spot, sql, id=hold_id)

    async def insert_order(self, command: CreateOrder) -> OrderView:
        sql = text("""
            INSERT INTO booking.orders
                (advertiser_id, product_category_id, agency, estimate_number)
            VALUES (:advertiser_id, :product_category_id, :agency, :estimate_number)
            RETURNING id, advertiser_id, product_category_id, agency, estimate_number
        """)
        try:
            order = await self._one(OrderView, sql, **command.model_dump())
        except IntegrityError as exc:
            raise _refusal(exc) from exc
        assert order is not None
        return order

    async def insert_line(self, order_id: UUID, command: CreateLine) -> LineView:
        # Inserts nothing unless the class belongs to the daypart's station.
        sql = text("""
            INSERT INTO booking.order_lines (order_id, daypart_id, class_id, flight,
                length_seconds, spots_per_week, rate_cents)
            SELECT o.id, d.id, c.id, daterange(:flight_start, :flight_end, '[]'),
                   :length_seconds, :spots_per_week, :rate_cents
            FROM booking.orders o, booking.dayparts d, booking.classes_of_time c
            WHERE o.id = :order_id AND d.id = :daypart_id AND c.id = :class_id
              AND c.station_id = d.station_id
            RETURNING id, order_id, daypart_id, class_id,
                      lower(flight) AS flight_start, upper(flight) - 1 AS flight_end,
                      length_seconds, spots_per_week, rate_cents
        """)
        line = await self._one(LineView, sql, order_id=order_id, **command.model_dump())
        if line is None:
            raise BookingError(
                Code.NOT_FOUND,
                "the order, the daypart, or a class of time on the daypart's station "
                "doesn't exist",
            )
        return line

    async def avails(self, query: AvailsQuery) -> list[AvailView]:
        sql = text("""
            SELECT b.id AS break_id, b.program, b.airs_at, b.broadcast_date,
                   b.capacity_seconds,
                   b.capacity_seconds - b.booked_seconds AS remaining_seconds,
                   coalesce(s.conflict, false) AS separation_conflict,
                   b.capacity_seconds - b.booked_seconds >= :length
                       AND NOT coalesce(s.conflict, false) AS fits,
                   coalesce(s.winnable, 0) AS winnable_seconds
            FROM booking.breaks b
            LEFT JOIN booking.classes_of_time c ON c.id = CAST(:class_id AS uuid)
            LEFT JOIN LATERAL (
                SELECT bool_or(product_category_id = CAST(:category_id AS uuid)
                               AND advertiser_id <> CAST(:advertiser_id AS uuid))
                           AS conflict,
                       sum(length_seconds) FILTER (
                           WHERE status = 'confirmed' AND class_kind <> 'fixed'
                             AND (class_rank, rate_cents)
                                 < (c.rank, CAST(:rate_cents AS bigint))
                             AND (class_kind <> 'with_notice'
                                  OR now() <= airs_at - notice)) AS winnable
                FROM booking.spots
                WHERE break_id = b.id AND status IN ('held', 'confirmed')
            ) s ON true
            WHERE b.daypart_id = :daypart_id
              AND b.airs_at >= greatest(CAST(:start AS timestamptz), now())
              AND b.airs_at < :end
            ORDER BY b.airs_at, b.id
        """)
        params = {
            "daypart_id": query.daypart_id,
            "start": query.start,
            "end": query.end,
            "length": query.length,
            "category_id": query.product_category_id,
            "advertiser_id": query.advertiser_id,
            "class_id": query.class_id,
            "rate_cents": query.rate_cents,
        }
        rows = await self.conn.execute(sql, params)
        # All at once: hundreds of rows, on the most frequent request.
        names = tuple(rows.keys())
        return AVAILS.validate_python(
            [dict(zip(names, row, strict=True)) for row in rows]
        )

    async def makegood_candidates(self, spot_id: UUID, limit: int) -> list[UUID]:
        # The buyer needs time to answer, so not the next few hours.
        sql = text("""
            SELECT found.id
            FROM booking.spots s
            JOIN booking.order_lines l ON l.id = s.order_line_id
            -- LATERAL: walks the daypart's breaks in order and stops at the
            -- limit. A plain join reads and sorts all of them first.
            CROSS JOIN LATERAL (
                SELECT b.id, b.airs_at FROM booking.breaks b
                WHERE b.daypart_id = l.daypart_id AND l.flight @> b.broadcast_date
                  AND b.airs_at > now() + interval '24 hours'
                  AND b.booked_seconds + s.length_seconds <= b.capacity_seconds
                  AND NOT EXISTS (
                    SELECT FROM booking.spots x
                    WHERE x.break_id = b.id AND x.status IN ('held', 'confirmed')
                      AND x.product_category_id = s.product_category_id
                      AND x.advertiser_id <> s.advertiser_id)
                ORDER BY b.airs_at, b.id LIMIT :limit) found
            WHERE s.id = :spot_id
            ORDER BY found.airs_at, found.id
        """)
        rows = await self.conn.scalars(sql, {"spot_id": spot_id, "limit": limit})
        return list(rows)

    # --- events --------------------------------------------------------------

    async def emit(self, *events: tuple[str, EventData]) -> None:
        if not events:
            return
        traceparent = current_traceparent()
        now = datetime.now(UTC)
        bodies = [
            CloudEvent(
                id=uuid7(), type=type_, time=now, traceparent=traceparent, data=data
            )
            for type_, data in events
        ]
        await self.conn.execute(
            text("""
                INSERT INTO booking.outbox (id, type, event)
                SELECT * FROM unnest(CAST(:ids AS uuid[]), CAST(:types AS text[]),
                                     CAST(:events AS jsonb[]))
            """),
            {
                "ids": [b.id for b in bodies],
                "types": [b.type for b in bodies],
                "events": [b.model_dump_json(serialize_as_any=True) for b in bodies],
            },
        )

    async def first_receipt(self, consumer: str, message_id: UUID) -> bool:
        # A concurrent duplicate waits here until the first one is decided.
        sql = text("""
            INSERT INTO booking.inbox (consumer, message_id) VALUES (:consumer, :id)
            ON CONFLICT DO NOTHING
        """)
        result = await self.conn.execute(sql, {"consumer": consumer, "id": message_id})
        return result.rowcount == 1

    # --- idempotency keys ----------------------------------------------------

    async def claim_key(
        self, client_id: UUID, key: str, request_hash: bytes
    ) -> StoredResponse | None:
        # A concurrent duplicate waits here until the first request commits.
        # An expired key is taken over as if it were new.
        claim = text("""
            INSERT INTO booking.idempotency_keys AS k
                (client_id, key, request_hash, expires_at)
            VALUES (:client_id, :key, :hash, clock_timestamp() + interval '24 hours')
            ON CONFLICT (client_id, key) DO UPDATE
            SET request_hash = excluded.request_hash, response = NULL,
                expires_at = excluded.expires_at
            WHERE k.expires_at <= clock_timestamp()
            RETURNING true
        """)
        params = {"client_id": client_id, "key": key}
        if await self.conn.scalar(claim, {**params, "hash": request_hash}):
            return None
        stored = text("""
            SELECT request_hash, response FROM booking.idempotency_keys
            WHERE client_id = :client_id AND key = :key
        """)
        return await self._one(StoredResponse, stored, **params)

    async def save_response(
        self, client_id: UUID, key: str, response: dict[str, Any]
    ) -> None:
        sql = text("""
            UPDATE booking.idempotency_keys SET response = CAST(:response AS jsonb)
            WHERE client_id = :client_id AND key = :key
        """)
        await self.conn.execute(
            sql, {"client_id": client_id, "key": key, "response": json.dumps(response)}
        )


def _refusal(exc: IntegrityError) -> Exception:
    """Constraint violations that are a normal answer, not a bug."""
    diag = getattr(exc.orig, "diag", None)
    constraint = getattr(diag, "constraint_name", None)
    if constraint == "spots_separation":
        return BookingError(
            Code.SEPARATION_CONFLICT,
            "a competitor in the same product category is already in the break",
        )
    if constraint == "spots_bookend":
        return BookingError(
            Code.POSITION_TAKEN, "the first or last position is already taken"
        )
    if constraint == "makegood_offers_open":
        return BookingError(Code.OFFER_EXISTS, "the spot already has an open offer")
    if getattr(exc.orig, "sqlstate", None) == "23503":
        return BookingError(
            Code.NOT_FOUND, "a referenced row doesn't exist", constraint=constraint
        )
    return exc


class PgUnitOfWork:
    def __init__(self, engine: AsyncEngine, settings: Settings) -> None:
        self.engine = engine
        self.settings = settings

    @asynccontextmanager
    async def begin(self, *, actor: str, reason: str) -> AsyncGenerator[PgStore]:
        """One transaction. The history triggers read who and why from it."""
        span = trace.get_current_span().get_span_context()
        context = {
            "ads.actor": actor,
            "ads.reason": reason,
            "ads.trace_id": format(span.trace_id, "032x") if span.is_valid else "",
        }
        async with transaction(self.engine, self.settings, context) as conn:
            yield PgStore(conn)
