"""Reads for the API that no booking decision depends on. No locks."""

from collections import defaultdict
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from ad_sales.booking.adapters.locks import SPOT_COLUMNS
from ad_sales.booking.public import (
    HistoryEntry,
    HoldView,
    LineView,
    OfferView,
    OrderView,
    SpotView,
)

ORDER_COLUMNS = "id, advertiser_id, product_category_id, agency, estimate_number"
LINE_COLUMNS = """
    id, order_id, daypart_id, class_id, lower(flight) AS flight_start,
    upper(flight) - 1 AS flight_end, length_seconds, spots_per_week, rate_cents
"""

# The seeded reference tables, and what the API shows of each.
REFERENCE = {
    "stations": "id, call_sign, time_zone, broadcast_day_start",
    "dayparts": "id, station_id, code",
    "classes_of_time": (
        "id, station_id, code, kind, rank,"
        " extract(epoch FROM notice)::bigint AS notice_seconds"
    ),
    "product_categories": "id, name",
    "advertisers": "id, name",
}


async def reference(conn: AsyncConnection, table: str) -> list[dict[str, Any]]:
    rows = await conn.execute(
        text(f"SELECT {REFERENCE[table]} FROM booking.{table} ORDER BY id")
    )
    return [dict(row) for row in rows.mappings()]


async def list_orders(
    conn: AsyncConnection, *, after: UUID | None, limit: int
) -> list[OrderView]:
    rows = await conn.execute(
        text(f"""
            SELECT {ORDER_COLUMNS} FROM booking.orders
            WHERE CAST(:after AS uuid) IS NULL OR id > :after
            ORDER BY id LIMIT :limit
        """),
        {"after": after, "limit": limit},
    )
    return [OrderView(**row) for row in rows.mappings()]


async def get_order(conn: AsyncConnection, order_id: UUID) -> OrderView | None:
    rows = await conn.execute(
        text(f"SELECT {ORDER_COLUMNS} FROM booking.orders WHERE id = :id"),
        {"id": order_id},
    )
    row = rows.mappings().one_or_none()
    return OrderView(**row) if row else None


async def lines(
    conn: AsyncConnection, *, order_id: UUID | None = None, line_id: UUID | None = None
) -> list[LineView]:
    rows = await conn.execute(
        text(f"""
            SELECT {LINE_COLUMNS} FROM booking.order_lines
            WHERE order_id = CAST(:order_id AS uuid) OR id = CAST(:line_id AS uuid)
            ORDER BY id LIMIT 200
        """),
        {"order_id": order_id, "line_id": line_id},
    )
    return [LineView(**row) for row in rows.mappings()]


async def list_spots(
    conn: AsyncConnection, *, line_id: UUID, after: UUID | None, limit: int
) -> list[SpotView]:
    rows = await conn.execute(
        text(f"""
            SELECT {SPOT_COLUMNS} FROM booking.spots
            WHERE order_line_id = :line_id
              AND (CAST(:after AS uuid) IS NULL OR id > :after)
            ORDER BY id LIMIT :limit
        """),
        {"line_id": line_id, "after": after, "limit": limit},
    )
    return [SpotView.model_validate(dict(row)) for row in rows.mappings()]


async def list_offers(
    conn: AsyncConnection, *, status: str, after: UUID | None, limit: int
) -> list[OfferView]:
    offers = await conn.execute(
        text("""
            SELECT o.id, o.preempted_spot_id, o.status, h.id AS hold_id,
                   h.order_line_id, h.purpose, h.status AS hold_status, h.expires_at
            FROM booking.makegood_offers o JOIN booking.holds h ON h.id = o.hold_id
            WHERE o.status = :status AND (CAST(:after AS uuid) IS NULL OR o.id > :after)
            ORDER BY o.id LIMIT :limit
        """),
        {"status": status, "after": after, "limit": limit},
    )
    found = offers.all()
    spots = await conn.execute(
        text(f"""
            SELECT {SPOT_COLUMNS} FROM booking.spots
            WHERE hold_id = ANY(CAST(:ids AS uuid[])) ORDER BY airs_at, id
        """),
        {"ids": [o.hold_id for o in found]},
    )
    by_hold: dict[UUID, list[SpotView]] = defaultdict(list)
    for row in spots.mappings():
        by_hold[row["hold_id"]].append(SpotView.model_validate(dict(row)))
    return [
        OfferView(
            id=o.id,
            preempted_spot_id=o.preempted_spot_id,
            status=o.status,
            hold=HoldView(
                id=o.hold_id,
                order_line_id=o.order_line_id,
                purpose=o.purpose,
                status=o.hold_status,
                expires_at=o.expires_at,
                spots=by_hold[o.hold_id],
            ),
        )
        for o in found
    ]


async def history(conn: AsyncConnection, spot_id: UUID) -> list[HistoryEntry]:
    rows = await conn.execute(
        text("""
            SELECT at, from_status, to_status, actor, reason, trace_id
            FROM booking.spot_history WHERE spot_id = :id ORDER BY id LIMIT 200
        """),
        {"id": spot_id},
    )
    return [HistoryEntry(**row) for row in rows.mappings()]
