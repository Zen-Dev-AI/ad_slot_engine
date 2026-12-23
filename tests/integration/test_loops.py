import asyncio
from collections.abc import AsyncIterator

import pytest
from structlog.testing import capture_logs

from ad_sales.booking.adapters.maintenance import PgMaintenance
from ad_sales.booking.loops import BookingLoops
from ad_sales.booking.loops.gauges import collect
from ad_sales.booking.services import metrics
from ad_sales.platform.loops import LockSession, Loop, lock_key, run_loop
from tests.integration.world import World

pytestmark = pytest.mark.anyio


@pytest.fixture
def loops(world: World) -> BookingLoops:
    return BookingLoops(world.engine, world.settings, world.uow, PgMaintenance())


@pytest.fixture
async def sessions(world: World) -> AsyncIterator[tuple[LockSession, LockSession]]:
    pair = LockSession(world.settings), LockSession(world.settings)
    yield pair
    for session in pair:
        await session.close()


async def test_one_process_holds_a_loop_and_another_takes_over(
    world: World, sessions: tuple[LockSession, LockSession]
) -> None:
    first, second = sessions
    assert await first.holds("sweeper")
    assert await first.holds("sweeper")
    assert not await second.holds("sweeper")
    assert await second.holds("purge")

    # The first process dies: Postgres ends its session.
    world.sql(
        "SELECT pg_terminate_backend(pid) FROM pg_locks"
        " WHERE locktype = 'advisory' AND objid = %s",
        lock_key("sweeper"),
    )
    assert not await first.holds("sweeper")  # notices, instead of running on
    assert await second.holds("sweeper")
    assert not await first.holds("sweeper")


async def test_the_runner_survives_errors_and_records_success(
    world: World, sessions: tuple[LockSession, LockSession]
) -> None:
    stop = asyncio.Event()
    runs = 0

    async def flaky() -> bool:
        nonlocal runs
        runs += 1
        if runs == 1:
            raise RuntimeError
        if runs == 2:
            await asyncio.sleep(5)  # over the time limit
        if runs == 4:
            stop.set()
        return runs == 3  # more to do: no sleep before the next run

    loop = Loop("flaky", interval_s=0.01, time_limit_s=0.1, run=flaky)
    with capture_logs() as logs:
        await asyncio.wait_for(run_loop(loop, sessions[0], world.engine, stop), 10)
    failures = [entry for entry in logs if entry["event"] == "loop_failed"]
    assert (runs, len(failures)) == (4, 2)
    assert world.sql("SELECT name FROM worker_loops") == ["flaky"]


async def test_two_copies_of_the_sweeper_may_overlap(
    world: World, loops: BookingLoops
) -> None:
    line = world.new_line()
    holds = [await world.hold(line, world.new_break()) for _ in range(20)]
    world.expire(*(h.id for h in holds))
    await asyncio.gather(*(loops.sweep_holds() for _ in range(4)))
    await loops.sweep_holds()
    assert set(world.statuses("holds", *(h.id for h in holds))) == {"expired"}
    await world.assert_invariants()


async def test_invariant_check_sees_each_violation(
    world: World, loops: BookingLoops
) -> None:
    async def violations() -> dict[str, int]:
        with capture_logs() as logs:
            await loops.check_invariants()
        found = [entry for entry in logs if entry["event"] == "invariant_violated"]
        names = ("capacity", "drift", "separation")
        return {n: found[0][n] for n in names} if found else {}

    await world.book(world.new_line(), world.new_break())
    assert await violations() == {}

    drifted, crowded = world.new_break(), world.new_break(capacity=30)
    world.sql("UPDATE breaks SET booked_seconds = 15 WHERE id = %s", drifted)
    assert await violations() == {"capacity": 0, "drift": 1, "separation": 0}

    world.raw_spot(world.new_line(length=60), crowded)
    assert await violations() == {"capacity": 1, "drift": 2, "separation": 0}

    world.sql("ALTER TABLE spots DROP CONSTRAINT spots_separation")
    try:
        rivals = world.new_break()
        world.raw_spot(world.new_line("Ace Autos"), rivals)
        world.raw_spot(world.new_line("Best Cars"), rivals)
        assert await violations() == {"capacity": 1, "drift": 3, "separation": 1}
    finally:
        world.sql("TRUNCATE spots, spot_history CASCADE")
        world.sql(
            "ALTER TABLE spots ADD CONSTRAINT spots_separation EXCLUDE USING gist"
            " (break_id WITH =, product_category_id WITH =, advertiser_id WITH <>)"
            " WHERE (status IN ('held', 'confirmed')) DEFERRABLE INITIALLY IMMEDIATE"
        )


async def test_purge_deletes_only_expired_keys(
    world: World, loops: BookingLoops
) -> None:
    for key in ("key-0001", "key-0002"):
        with pytest.raises(Exception, match="no such hold"):
            await world.booking.confirm_hold(world.keyed(key), world.station)
    world.sql("UPDATE idempotency_keys SET expires_at = now() WHERE key = 'key-0001'")
    assert await loops.purge() is False
    assert world.sql("SELECT key FROM idempotency_keys") == ["key-0002"]


async def test_gauges_are_set_also_when_empty(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, float] = {}
    for name, gauge in metrics.DATABASE_GAUGES.items():
        monkeypatch.setattr(gauge, "set", lambda v, name=name: seen.update({name: v}))
    await collect(world.engine, world.settings, PgMaintenance())
    assert set(seen) == set(metrics.DATABASE_GAUGES)
    assert set(seen.values()) == {0}

    hold = await world.hold(world.new_line(), world.new_break())
    world.expire(hold.id)
    await collect(world.engine, world.settings, PgMaintenance())
    assert seen["hold_expiry_lag"] >= 1
