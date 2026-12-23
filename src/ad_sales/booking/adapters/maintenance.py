"""Set-based queries of the periodic loops."""

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from ad_sales.platform.config import Settings

PURGE_BATCH = 5_000

# Breaks that aired more than a day ago can't change any more.
INVARIANTS = text("""
    WITH recent AS (
        SELECT id, capacity_seconds, booked_seconds FROM booking.breaks
        WHERE airs_at > now() - interval '1 day'
    ), live AS (
        SELECT break_id, sum(length_seconds) AS seconds FROM booking.spots
        WHERE status IN ('held', 'confirmed') AND airs_at > now() - interval '1 day'
        GROUP BY break_id
    )
    SELECT
        (SELECT count(*) FROM recent r LEFT JOIN live l ON l.break_id = r.id
         WHERE greatest(r.booked_seconds, coalesce(l.seconds, 0))
               > r.capacity_seconds) AS capacity,
        (SELECT count(*) FROM recent r LEFT JOIN live l ON l.break_id = r.id
         WHERE r.booked_seconds <> coalesce(l.seconds, 0)) AS drift,
        (SELECT count(*) FROM (
            SELECT FROM booking.spots
            WHERE status IN ('held', 'confirmed') AND airs_at > now() - interval '1 day'
            GROUP BY break_id, product_category_id
            HAVING count(DISTINCT advertiser_id) > 1) x) AS separation
""")

GAUGES = text("""
    SELECT (SELECT coalesce(extract(epoch FROM
                clock_timestamp() - min(hold_expires_at)), 0)::float8
            FROM booking.spots
            WHERE status = 'held' AND hold_expires_at <= clock_timestamp())
        AS hold_expiry_lag,
           (SELECT count(*) FROM booking.spots s
            WHERE s.status = 'preempted' AND NOT EXISTS (
                SELECT FROM booking.makegood_offers o
                WHERE o.preempted_spot_id = s.id AND o.status <> 'expired'))
        AS makegood_backlog,
           (SELECT coalesce(extract(epoch FROM
                clock_timestamp() - min(created_at)), 0)::float8
            FROM booking.outbox WHERE published_at IS NULL)
        AS outbox_lag
""")

PURGES = [
    text("""
        DELETE FROM booking.idempotency_keys WHERE (client_id, key) IN (
            SELECT client_id, key FROM booking.idempotency_keys
            WHERE expires_at <= now() ORDER BY expires_at LIMIT :batch)
    """),
    text("""
        DELETE FROM booking.outbox WHERE id IN (
            SELECT id FROM booking.outbox
            WHERE published_at < now() - make_interval(days => :outbox_days)
            ORDER BY published_at LIMIT :batch)
    """),
    text("""
        DELETE FROM booking.inbox WHERE (consumer, message_id) IN (
            SELECT consumer, message_id FROM booking.inbox
            WHERE received_at < now() - make_interval(days => :inbox_days)
            ORDER BY received_at LIMIT :batch)
    """),
]

LOOP_AGES = text("""
    SELECT name, extract(epoch FROM clock_timestamp() - last_success_at)::float8
    FROM booking.worker_loops
""")


class PgMaintenance:
    """Implements ``MaintenanceQueries``."""

    def __init__(self, settings: Settings) -> None:
        self.params = {
            "batch": PURGE_BATCH,
            "outbox_days": settings.outbox_retention_days,
            "inbox_days": settings.inbox_retention_days,
        }

    async def check_invariants(self, conn: AsyncConnection) -> dict[str, int]:
        row = (await conn.execute(INVARIANTS)).mappings().one()
        return dict(row)

    async def purge(self, conn: AsyncConnection) -> bool:
        # Each statement binds only the parameters it names.
        deleted = [
            (
                await conn.execute(
                    sql, {name: self.params[name] for name in sql.compile().params}
                )
            ).rowcount
            for sql in PURGES
        ]
        return max(deleted) == PURGE_BATCH

    async def gauges(self, conn: AsyncConnection) -> dict[str, float]:
        return dict((await conn.execute(GAUGES)).mappings().one())

    async def loop_ages(self, conn: AsyncConnection) -> dict[str, float]:
        return {row[0]: row[1] for row in await conn.execute(LOOP_AGES)}
