import asyncio
import random
from collections.abc import Sequence
from pathlib import Path
from uuid import UUID

import pytest
from sqlalchemy import text

import ad_sales
from ad_sales.booking.adapters import locks
from ad_sales.booking.domain.errors import BookingError
from ad_sales.booking.public import HoldView
from ad_sales.platform import db
from ad_sales.platform.errors import (
    DependencyUnavailableError,
    LockTimeoutError,
    PlatformError,
)
from tests.integration.world import World


def test_row_locks_are_only_taken_in_locks_py() -> None:
    package = Path(ad_sales.__file__).parent
    users = [
        path.name
        for path in package.rglob("*.py")
        if "FOR UPDATE" in path.read_text(encoding="utf-8")
    ]
    assert users == ["locks.py"]


async def overlapping_holds(world: World) -> list[HoldView | BaseException]:
    """40 holds of 8 breaks each, from the same 10, in random orders."""
    breaks = [world.new_break(capacity=2_400) for _ in range(10)]
    rng = random.Random(7)
    calls = [
        world.hold(world.new_line(f"Adv {i}", f"cat {i}"), *rng.sample(breaks, 8))
        for i in range(40)
    ]
    return await asyncio.gather(*calls, return_exceptions=True)


@pytest.fixture
def deadlocks(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Counts deadlocks, which are otherwise retried out of sight."""
    seen: list[int] = []
    monkeypatch.setattr(
        db.log, "exception", lambda event, attempt: seen.append(attempt), raising=False
    )
    return seen


@pytest.mark.anyio
async def test_overlapping_holds_do_not_deadlock(
    world: World, deadlocks: list[int]
) -> None:
    results = await overlapping_holds(world)
    assert all(isinstance(r, HoldView) for r in results), results
    assert deadlocks == []
    await world.assert_invariants()


@pytest.mark.anyio
async def test_without_the_lock_order_they_do(
    world: World, deadlocks: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Shows that the test above can fail: lock in each request's own order."""
    unordered = text(str(locks.BREAKS).replace("ORDER BY id", "ORDER BY random()"))
    monkeypatch.setattr(locks, "BREAKS", unordered)
    results = await overlapping_holds(world)
    assert deadlocks, "expected 40P01 at least once"
    # Some still fail after 3 attempts, or time out behind the others.
    failures = [r for r in results if isinstance(r, BaseException)]
    assert all(isinstance(f, PlatformError) and f.retryable for f in failures)
    await world.assert_invariants()


@pytest.mark.anyio
async def test_a_long_lock_wait_is_a_retryable_error(world: World) -> None:
    break_id, line = world.new_break(), world.new_line()
    impatient = world.settings.model_copy(update={"lock_timeout_ms": 50})
    world.uow.settings = impatient
    with world.owner.transaction():
        world.sql("SELECT 1 FROM breaks WHERE id = %s FOR UPDATE", break_id)
        with pytest.raises(LockTimeoutError) as caught:
            await world.hold(line, break_id)
    assert caught.value.retryable


@pytest.mark.anyio
async def test_a_slow_statement_is_a_retryable_error(world: World) -> None:
    impatient = world.settings.model_copy(update={"statement_timeout_ms": 50})
    with pytest.raises(DependencyUnavailableError):
        async with db.transaction(world.engine, impatient) as conn:
            await conn.execute(text("SELECT pg_sleep(1)"))


@pytest.mark.anyio
async def test_holds_races_with_release_and_cancel(world: World) -> None:
    breaks = [world.new_break(capacity=60) for _ in range(4)]
    rng = random.Random(3)
    refusals: set[str] = set()

    async def buyer(number: int) -> None:
        line = world.new_line(f"Adv {number}", f"cat {number}")
        for _ in range(6):
            chosen: Sequence[UUID] = rng.sample(breaks, 2)
            try:
                hold = await world.hold(line, *chosen)
                if rng.random() < 0.5:
                    await world.booking.release_hold(world.caller, hold.id)
                    continue
                hold = await world.booking.confirm_hold(world.caller, hold.id)
                for spot in hold.spots:
                    await world.booking.cancel_spot(world.caller, spot.id)
            except BookingError as exc:
                refusals.add(exc.code)

    await asyncio.gather(*(buyer(i) for i in range(12)))
    await world.assert_invariants()
    assert [world.booked(b) for b in breaks] == [0] * 4
    assert refusals <= {"break_full"}
