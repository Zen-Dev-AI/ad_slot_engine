"""Every row lock in the module. ``FOR UPDATE`` appears nowhere else (tested).

Global order: order_lines -> breaks -> holds -> spots -> makegood_offers, each
by id. A transaction may skip a table but never goes back to an earlier one.
"""

from sqlalchemy import text

LINE = text("""
    SELECT l.id, l.daypart_id, lower(l.flight) AS flight_start,
           upper(l.flight) - 1 AS flight_end, l.length_seconds, l.spots_per_week,
           l.rate_cents, o.advertiser_id, o.product_category_id,
           c.rank AS class_rank, c.kind AS class_kind, c.notice
    FROM booking.order_lines l
    JOIN booking.orders o ON o.id = l.order_id
    JOIN booking.classes_of_time c ON c.id = l.class_id
    WHERE l.id = :id
    FOR UPDATE OF l
""")

BREAKS = text("""
    SELECT id, daypart_id, airs_at, broadcast_date, capacity_seconds, booked_seconds
    FROM booking.breaks
    WHERE id = ANY(:ids)
    ORDER BY id
    FOR UPDATE
""")

HOLD = text("""
    SELECT id, order_line_id, purpose, status, expires_at
    FROM booking.holds WHERE id = :id FOR UPDATE
""")

SPOT_COLUMNS = """
    id, order_line_id, break_id, hold_id, status, position, length_seconds, airs_at,
    created_at, advertiser_id, product_category_id, rate_cents, class_rank,
    class_kind, notice, preempted_by_spot_id
"""

SPOTS = text(f"""
    SELECT {SPOT_COLUMNS} FROM booking.spots
    WHERE id = ANY(:ids) ORDER BY id FOR UPDATE
""")

LIVE_SPOTS = text(f"""
    SELECT {SPOT_COLUMNS} FROM booking.spots
    WHERE break_id = ANY(:break_ids) AND status IN ('held', 'confirmed')
    ORDER BY id FOR UPDATE
""")

# SKIP LOCKED: the sweeper never queues behind a rush, and breaks that are
# locked don't use up its batch.
BREAKS_WITH_EXPIRED_HOLDS = text("""
    SELECT b.id FROM booking.breaks b
    WHERE EXISTS (
        SELECT FROM booking.spots s
        WHERE s.break_id = b.id AND s.status = 'held'
          AND s.hold_expires_at <= clock_timestamp())
    ORDER BY b.id
    LIMIT :limit
    FOR UPDATE SKIP LOCKED
""")

# Starts from held spots, not from active holds: a hold over two breaks may
# already be expired, by a sweep that couldn't lock the other break.
EXPIRED_HOLDS = text("""
    SELECT id FROM booking.holds
    WHERE id IN (
        SELECT hold_id FROM booking.spots
        WHERE break_id = ANY(:break_ids) AND status = 'held'
          AND hold_expires_at <= :now)
      AND status IN ('active', 'expired')
    ORDER BY id
    FOR UPDATE
""")
