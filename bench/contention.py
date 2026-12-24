"""Four ways to protect a break's seconds, on the full booking flow.

    uv run python -m bench.contention

Runs against the Compose database (``just up``, ``just migrate``, ``ads seed``)
on breaks and orders it creates for itself, and removes afterwards. Each option
does the same booking: take the seconds, insert a hold, insert a spot (with the
separation constraint and the history trigger). Only the protection differs:

- A: SELECT ... FOR UPDATE, check in Python, update
- B: read, then UPDATE ... WHERE booked_seconds is unchanged; retry
- C: UPDATE ... WHERE there is room
- D: pg_advisory_xact_lock, read, check in Python, update

The separate pgbench scripts in ``bench/pgbench`` compare the database part of
A and C alone.
"""

import argparse
import asyncio
import json
import random
import statistics
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid7

import psycopg
from psycopg_pool import AsyncConnectionPool

from ad_sales.platform.aio import new_event_loop
from ad_sales.platform.config import get_settings

LENGTH = 30
RESULTS = Path(__file__).parent / "results"
Conn = psycopg.AsyncConnection


class FullError(Exception):
    pass


@dataclass
class Stats:
    latencies_ms: list[float] = field(default_factory=list)
    booked: int = 0
    refused: int = 0
    attempts: int = 0


async def insert_booking(conn: Conn, line: UUID, break_id: UUID) -> None:
    hold = uuid7()
    await conn.execute(
        "INSERT INTO holds (id, order_line_id, purpose, expires_at)"
        " VALUES (%s, %s, 'sale', now() + interval '15 min')",
        (hold, line),
    )
    await conn.execute(
        "INSERT INTO spots (id, order_line_id, break_id, hold_id, status,"
        " length_seconds, advertiser_id, product_category_id, airs_at, rate_cents,"
        " class_rank, class_kind, notice, hold_expires_at)"
        " SELECT %s, l.id, b.id, %s, 'held', %s, o.advertiser_id,"
        " o.product_category_id, b.airs_at, l.rate_cents, 10, 'immediate', '0',"
        " now() + interval '15 min'"
        " FROM order_lines l JOIN orders o ON o.id = l.order_id, breaks b"
        " WHERE l.id = %s AND b.id = %s",
        (uuid7(), hold, LENGTH, line, break_id),
    )


READ = "SELECT capacity_seconds, booked_seconds FROM breaks WHERE id = %s"
ADD = "UPDATE breaks SET booked_seconds = booked_seconds + %s WHERE id = %s"


async def read_and_add(conn: Conn, break_id: UUID, suffix: str) -> None:
    row = await (await conn.execute(READ + suffix, (break_id,))).fetchone()  # ty: ignore
    assert row is not None
    if row[1] + LENGTH > row[0]:
        raise FullError
    await conn.execute(ADD, (LENGTH, break_id))


async def row_lock(conn: Conn, line: UUID, break_id: UUID) -> bool:
    await read_and_add(conn, break_id, " FOR UPDATE")
    await insert_booking(conn, line, break_id)
    return True


async def optimistic(conn: Conn, line: UUID, break_id: UUID) -> bool:
    row = await (await conn.execute(READ, (break_id,))).fetchone()
    assert row is not None
    if row[1] + LENGTH > row[0]:
        raise FullError
    # booked_seconds is the version: a change to it is what matters.
    done = await conn.execute(
        ADD + " AND booked_seconds = %s", (LENGTH, break_id, row[1])
    )
    if done.rowcount == 0:
        return False
    await insert_booking(conn, line, break_id)
    return True


async def conditional(conn: Conn, line: UUID, break_id: UUID) -> bool:
    done = await conn.execute(
        ADD + " AND booked_seconds + %s <= capacity_seconds", (LENGTH, break_id, LENGTH)
    )
    if done.rowcount == 0:
        raise FullError
    await insert_booking(conn, line, break_id)
    return True


async def advisory(conn: Conn, line: UUID, break_id: UUID) -> bool:
    await conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (str(break_id),)
    )
    await read_and_add(conn, break_id, "")
    await insert_booking(conn, line, break_id)
    return True


OPTIONS: dict[str, Callable[[Conn, UUID, UUID], Awaitable[bool]]] = {
    "A row lock": row_lock,
    "B optimistic": optimistic,
    "C conditional update": conditional,
    "D advisory lock": advisory,
}


async def book(
    pool: AsyncConnectionPool,
    option: Callable[[Conn, UUID, UUID], Awaitable[bool]],
    line: UUID,
    break_id: UUID,
    stats: Stats,
) -> None:
    async with pool.connection() as conn:
        start = time.perf_counter()
        while True:
            stats.attempts += 1
            try:
                async with conn.transaction():
                    done = await option(conn, line, break_id)
            except FullError:
                stats.refused += 1
                break
            if done:
                stats.booked += 1
                break
            await asyncio.sleep(random.uniform(0, 0.005))
        stats.latencies_ms.append((time.perf_counter() - start) * 1000)


class Bench:
    def __init__(self, dsn: str, pool: AsyncConnectionPool, clients: int) -> None:
        self.dsn = dsn
        self.pool = pool
        self.clients = clients
        self.breaks: list[UUID] = []
        self.marker = f"bench-{uuid7()}"

    def set_up(self) -> None:
        """One advertiser per client, each in its own category: no conflicts."""
        with psycopg.connect(self.dsn) as conn:
            conn.execute("SET search_path = booking, public")
            self.lines = [
                row[0]
                for row in conn.execute(
                    """
                    WITH a AS (INSERT INTO advertisers (name)
                        SELECT %(m)s || i FROM generate_series(1, %(n)s) i RETURNING id),
                    c AS (INSERT INTO product_categories (name)
                        SELECT %(m)s || i FROM generate_series(1, %(n)s) i RETURNING id),
                    o AS (INSERT INTO orders (advertiser_id, product_category_id)
                        SELECT a.id, c.id
                        FROM (SELECT id, row_number() OVER () i FROM a) a
                        JOIN (SELECT id, row_number() OVER () i FROM c) c USING (i)
                        RETURNING id),
                    k AS (SELECT c.id AS class_id, d.id AS daypart_id
                        FROM classes_of_time c JOIN dayparts d USING (station_id)
                        LIMIT 1)
                    INSERT INTO order_lines (order_id, daypart_id, class_id, flight,
                        length_seconds, spots_per_week, rate_cents)
                    SELECT o.id, daypart_id, class_id, '[2020-01-01,2100-01-01)',
                        30, 1000, 100 FROM o, k RETURNING id
                    """,
                    {"m": self.marker, "n": self.clients},
                )
            ]

    def new_break(self, capacity: int) -> UUID:
        airs_at = datetime.now(UTC) + timedelta(days=3650, seconds=len(self.breaks))
        with psycopg.connect(self.dsn) as conn:
            row = conn.execute(
                "INSERT INTO booking.breaks (station_id, daypart_id, program, airs_at,"
                " broadcast_date, capacity_seconds) SELECT station_id, id, 'bench', %s,"
                " %s, %s FROM booking.dayparts LIMIT 1 RETURNING id",
                (airs_at, airs_at.date(), capacity),
            ).fetchone()
        assert row is not None
        self.breaks.append(row[0])
        return row[0]

    def booked(self, break_id: UUID) -> tuple[int, int]:
        """The counter, and the seconds really in the break."""
        with psycopg.connect(self.dsn) as conn:
            row = conn.execute(
                "SELECT booked_seconds, (SELECT coalesce(sum(length_seconds), 0)::int"
                " FROM booking.spots WHERE break_id = b.id AND status = 'held')"
                " FROM booking.breaks b WHERE id = %s",
                (break_id,),
            ).fetchone()
        assert row is not None
        return row[0], row[1]

    def tear_down(self) -> None:
        with psycopg.connect(self.dsn) as conn:
            conn.execute("SET search_path = booking, public")
            # Owner only: history is append-only for everyone else.
            conn.execute("ALTER TABLE spot_history DISABLE TRIGGER USER")
            params = {"b": self.breaks, "l": self.lines, "m": f"{self.marker}%"}
            for sql in (
                "DELETE FROM spot_history WHERE spot_id IN"
                " (SELECT id FROM spots WHERE break_id = ANY(%(b)s))",
                "DELETE FROM spots WHERE break_id = ANY(%(b)s)",
                "DELETE FROM holds WHERE order_line_id = ANY(%(l)s)",
                "DELETE FROM order_lines WHERE id = ANY(%(l)s)",
                "DELETE FROM breaks WHERE id = ANY(%(b)s)",
                "DELETE FROM orders WHERE advertiser_id IN"
                " (SELECT id FROM advertisers WHERE name LIKE %(m)s)",
                "DELETE FROM advertisers WHERE name LIKE %(m)s",
                "DELETE FROM product_categories WHERE name LIKE %(m)s",
            ):
                conn.execute(sql, params)
            conn.execute("ALTER TABLE spot_history ENABLE TRIGGER USER")

    async def burst(self, option: str) -> dict[str, object]:
        """Everyone wants the last 30 seconds of a 120-second break at once."""
        break_id = self.new_break(120)
        stats = Stats()
        await book(self.pool, OPTIONS[option], self.lines[0], break_id, stats)
        self.fill(break_id, 90)
        stats = Stats()
        start = time.perf_counter()
        await asyncio.gather(
            *(
                book(self.pool, OPTIONS[option], line, break_id, stats)
                for line in self.lines
            )
        )
        elapsed = time.perf_counter() - start
        return self.report("burst", option, stats, elapsed, self.booked(break_id)[0])

    def fill(self, break_id: UUID, seconds: int) -> None:
        with psycopg.connect(self.dsn) as conn:
            conn.execute(
                "UPDATE booking.breaks SET booked_seconds = %s WHERE id = %s",
                (seconds, break_id),
            )

    async def sustained(self, option: str, seconds: float) -> dict[str, object]:
        """Everyone keeps booking one break that never fills up."""
        break_id = self.new_break(2_000_000_000)
        stats = Stats()
        deadline = time.perf_counter() + seconds

        async def client(line: UUID) -> None:
            while time.perf_counter() < deadline:
                await book(self.pool, OPTIONS[option], line, break_id, stats)

        start = time.perf_counter()
        await asyncio.gather(*(client(line) for line in self.lines))
        elapsed = time.perf_counter() - start
        counter, real = self.booked(break_id)
        assert counter == real == stats.booked * LENGTH, "lost or double booking"
        return self.report("sustained", option, stats, elapsed, counter)

    def report(
        self, test: str, option: str, stats: Stats, elapsed: float, booked_seconds: int
    ) -> dict[str, object]:
        cuts = statistics.quantiles(stats.latencies_ms, n=100)
        return {
            "test": test,
            "option": option,
            "clients": self.clients,
            "booked": stats.booked,
            "refused": stats.refused,
            "attempts": stats.attempts,
            "elapsed_s": round(elapsed, 3),
            "bookings_per_s": round(stats.booked / elapsed, 1),
            "p50_ms": round(cuts[49], 1),
            "p99_ms": round(cuts[98], 1),
            "booked_seconds": booked_seconds,
        }


async def main(clients: int, seconds: float, rounds: int) -> None:
    dsn = get_settings().database_url.get_secret_value().replace("+psycopg", "")
    rows: list[dict[str, object]] = []
    async with AsyncConnectionPool(
        dsn,
        min_size=min(clients, 80),
        max_size=min(clients, 80),
        kwargs={"options": "-c search_path=booking,public"},
        open=False,
    ) as pool:
        await pool.wait()
        bench = Bench(dsn, pool, clients)
        bench.set_up()
        try:
            for round_ in range(rounds):
                # Another order every round, so a warm-up favours nobody.
                names = list(OPTIONS)
                random.Random(round_).shuffle(names)
                for name in names:
                    for result in (
                        await bench.burst(name),
                        await bench.sustained(name, seconds),
                    ):
                        rows.append({"round": round_ + 1, **result})
                        print(json.dumps(rows[-1]))
        finally:
            bench.tear_down()
    RESULTS.mkdir(exist_ok=True)
    out = RESULTS / f"contention-{datetime.now(UTC):%Y%m%dT%H%M%SZ}.jsonl"
    out.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    print(f"wrote {out}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--clients", type=int, default=80)
    parser.add_argument("--seconds", type=float, default=3)
    parser.add_argument("--rounds", type=int, default=3)
    args = parser.parse_args()
    with asyncio.Runner(loop_factory=new_event_loop) as runner:
        runner.run(main(args.clients, args.seconds, args.rounds))
