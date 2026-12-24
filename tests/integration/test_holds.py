import asyncio
import time
from collections import Counter
from collections.abc import Awaitable
from datetime import UTC, datetime, timedelta

import pytest

from ad_sales.booking.domain.errors import BookingError, Code
from ad_sales.booking.public import HoldView, SpotRequest
from tests.integration.world import World

pytestmark = pytest.mark.anyio


async def refusal(awaitable: Awaitable[object]) -> BookingError:
    with pytest.raises(BookingError) as caught:
        await awaitable
    return caught.value


async def test_hold_confirm_cancel(world: World) -> None:
    first, second = world.new_break(), world.new_break()
    hold = await world.hold(world.new_line(), first, second)
    assert hold.status == "active"
    assert {s.status for s in hold.spots} == {"held"}
    assert world.booked(first) == world.booked(second) == 30

    confirmed = await world.booking.confirm_hold(world.caller, hold.id)
    assert confirmed.status == "confirmed"
    assert {s.status for s in confirmed.spots} == {"confirmed"}

    spot = confirmed.spots[0]
    cancelled = await world.booking.cancel_spot(world.caller, spot.id)
    assert cancelled.status == "cancelled"
    assert world.booked(spot.break_id) == 0
    history = world.sql(
        "SELECT from_status, to_status, actor, reason FROM spot_history"
        " WHERE spot_id = %s ORDER BY id",
        spot.id,
    )
    actor = world.caller.name
    assert history == [
        (None, "held", actor, "hold"),
        ("held", "confirmed", actor, "confirm"),
        ("confirmed", "cancelled", actor, "cancel"),
    ]
    await world.assert_invariants()


async def test_release_gives_the_seconds_back(world: World) -> None:
    break_id = world.new_break()
    hold = await world.hold(world.new_line(), break_id)
    released = await world.booking.release_hold(world.caller, hold.id)
    assert released.status == "released"
    assert world.booked(break_id) == 0

    again = await refusal(world.booking.release_hold(world.caller, hold.id))
    assert again.code == Code.INVALID_STATE
    confirm = await refusal(world.booking.confirm_hold(world.caller, hold.id))
    assert confirm.code == Code.INVALID_STATE


async def test_all_or_nothing(world: World) -> None:
    roomy, full = world.new_break(), world.new_break(capacity=15)
    error = await refusal(world.hold(world.new_line(), roomy, full))
    assert error.code == Code.BREAK_FULL
    assert error.details == {
        "breaks": [{"break_id": str(full), "remaining_seconds": 15}]
    }
    assert world.booked(roomy) == 0
    assert world.sql("SELECT count(*) FROM spots") == [0]


async def test_hot_break_100_concurrent_holds(world: World) -> None:
    break_id = world.new_break(capacity=120)
    # Different categories, so only the seconds decide.
    lines = [world.new_line(f"Adv {i}", f"cat {i}") for i in range(100)]
    start = time.perf_counter()
    results = await asyncio.gather(
        *(world.hold(line, break_id) for line in lines), return_exceptions=True
    )
    elapsed = time.perf_counter() - start

    outcomes = Counter(
        r.code if isinstance(r, BookingError) else type(r).__name__ for r in results
    )
    assert outcomes == {"HoldView": 4, Code.BREAK_FULL: 96}
    assert world.booked(break_id) == 120
    assert elapsed < 10  # the 1 s target is measured by the load test
    await world.assert_invariants()


async def test_bookends_fit_and_count_twice(world: World) -> None:
    break_id = world.new_break(capacity=120)
    pair = [
        SpotRequest(break_id=break_id, position="first"),
        SpotRequest(break_id=break_id, position="last"),
    ]
    await world.hold(world.new_line("Ace Autos"), *pair)
    assert world.booked(break_id) == 60

    competitor = await refusal(world.hold(world.new_line("Best Cars"), break_id))
    assert competitor.code == Code.SEPARATION_CONFLICT
    taken = await refusal(world.hold(world.new_line("Lawyer", "law"), pair[0]))
    assert taken.code == Code.POSITION_TAKEN
    assert world.booked(break_id) == 60


async def test_a_pair_needs_room_for_both(world: World) -> None:
    break_id = world.new_break(capacity=45)
    error = await refusal(world.hold(world.new_line(), break_id, break_id))
    assert error.code == Code.BREAK_FULL


async def test_the_line_limits_daypart_flight_and_week(world: World) -> None:
    break_id = world.new_break()
    past = (datetime.now(UTC) - timedelta(days=9)).date()
    old_flight = world.new_line(flight=(past, past))
    error = await refusal(world.hold(old_flight, break_id))
    assert error.code == Code.BREAK_OUTSIDE_LINE

    other = world.insert("dayparts", station_id=world.station, code="PRIME")
    world.sql("UPDATE breaks SET daypart_id = %s WHERE id = %s", other, break_id)
    error = await refusal(world.hold(world.new_line(), break_id))
    assert error.code == Code.BREAK_OUTSIDE_LINE

    twice = world.new_line(per_week=2)
    day = timedelta(days=30)
    breaks = [world.new_break(airs_in=day) for _ in range(3)]
    await world.hold(twice, *breaks[:2])
    error = await refusal(world.hold(twice, breaks[2]))
    assert error.code == Code.SPOTS_PER_WEEK_EXCEEDED
    assert (error.details["booked"], error.details["requested"]) == (2, 1)
    await world.hold(twice, world.new_break(airs_in=day + timedelta(days=7)))


async def test_concurrent_holds_cannot_exceed_the_weekly_limit(world: World) -> None:
    line = world.new_line(per_week=3)
    breaks = [world.new_break() for _ in range(12)]
    results = await asyncio.gather(
        *(world.hold(line, b) for b in breaks), return_exceptions=True
    )
    assert sum(isinstance(r, HoldView) for r in results) == 3


async def test_unknown_rows(world: World) -> None:
    line, break_id = world.new_line(), world.new_break()
    for call in (
        world.hold(break_id, break_id),
        world.hold(line, line),
        world.booking.confirm_hold(world.caller, line),
        world.booking.release_hold(world.caller, line),
        world.booking.cancel_spot(world.caller, line),
        world.booking.get_hold(line),
    ):
        assert (await refusal(call)).code == Code.NOT_FOUND


# --- expiry --------------------------------------------------------------------


async def test_an_expired_hold_cannot_be_used_before_any_sweep(world: World) -> None:
    hold = await world.hold(world.new_line(), world.new_break())
    world.expire(hold.id)
    for call in (world.booking.confirm_hold, world.booking.release_hold):
        assert (await refusal(call(world.caller, hold.id))).code == Code.HOLD_EXPIRED
    await world.sweep()
    assert world.statuses("holds", hold.id) == ["expired"]
    for call in (world.booking.confirm_hold, world.booking.release_hold):
        assert (await refusal(call(world.caller, hold.id))).code == Code.HOLD_EXPIRED


async def test_the_sweep_leaves_live_and_confirmed_holds_alone(world: World) -> None:
    break_id = world.new_break(capacity=120)
    line = world.new_line()
    live = await world.hold(line, break_id)
    confirmed = await world.book(line, break_id)
    expired = await world.hold(line, break_id)
    world.expire(expired.id)
    assert await world.sweep() == 1
    assert world.statuses("holds", live.id, confirmed.id, expired.id) == [
        "active",
        "confirmed",
        "expired",
    ]
    assert world.booked(break_id) == 60
    assert await world.sweep() == 0


async def test_a_booking_reclaims_expired_seconds_itself(world: World) -> None:
    break_id = world.new_break(capacity=30)
    old = await world.hold(world.new_line(), break_id)
    world.expire(old.id)
    await world.hold(world.new_line("Best Cars"), break_id)
    assert world.statuses("holds", old.id) == ["expired"]
    await world.assert_invariants()


@pytest.mark.parametrize("second_caller", ["sweep", "reclaim"])
async def test_a_hold_over_a_locked_break_returns_all_its_seconds(
    world: World, second_caller: str
) -> None:
    first, second = world.new_break(capacity=30), world.new_break(capacity=30)
    hold = await world.hold(world.new_line(), first, second)
    world.expire(hold.id)

    with world.owner.transaction():
        world.sql("SELECT 1 FROM breaks WHERE id = %s FOR UPDATE", second)
        assert await world.sweep() == 1
        # Expired once, but the second break's seconds are still taken.
        assert (world.booked(first), world.booked(second)) == (0, 30)
        assert world.statuses("holds", hold.id) == ["expired"]

    if second_caller == "sweep":
        assert await world.sweep() == 1
        assert world.booked(second) == 0
    else:
        await world.hold(world.new_line("Best Cars"), second)
        assert world.booked(second) == 30
    assert world.statuses("spots", *(s.id for s in hold.spots)) == ["expired"] * 2
    await world.assert_invariants()


async def test_confirm_racing_expiry_has_one_winner(world: World) -> None:
    seen: set[str] = set()
    for _ in range(5):  # until the race has gone both ways
        seen |= await race_confirms_against_expiry(world)
        if len(seen) == 2:
            break
    assert seen == {"confirmed", Code.HOLD_EXPIRED}
    await world.assert_invariants()


async def race_confirms_against_expiry(world: World) -> set[str]:
    line = world.new_line()
    holds = [await world.hold(line, world.new_break()) for _ in range(30)]
    # They expire while the confirms and sweeps below are running.
    soon = "now() + interval '80 ms' WHERE status"
    world.sql(f"UPDATE spots SET hold_expires_at = {soon} = 'held'")
    world.sql(f"UPDATE holds SET expires_at = {soon} = 'active'")

    async def confirm(index: int, hold: HoldView) -> str:
        await asyncio.sleep(index * 0.006)
        try:
            return (await world.booking.confirm_hold(world.caller, hold.id)).status
        except BookingError as exc:
            return exc.code

    async def sweep_often() -> None:
        for _ in range(20):
            await world.sweep()
            await asyncio.sleep(0.01)

    outcomes, *_ = await asyncio.gather(
        asyncio.gather(*(confirm(i, h) for i, h in enumerate(holds))),
        sweep_often(),
        sweep_often(),
    )
    world.expire(*(h.id for h in holds))
    await world.sweep()
    expected = {"confirmed": "confirmed", Code.HOLD_EXPIRED: "expired"}
    assert world.statuses("holds", *(h.id for h in holds)) == [
        expected[o] for o in outcomes
    ]
    return set(outcomes)


async def test_a_storm_of_10_000_expired_holds(world: World) -> None:
    breaks = [world.new_break(capacity=600) for _ in range(500)]
    line = world.new_line()
    world.sql(
        "WITH h AS (INSERT INTO holds (id, order_line_id, purpose, expires_at)"
        " SELECT uuidv7(), %s, 'sale', now() - interval '1 h'"
        " FROM generate_series(1, 10000) RETURNING id),"
        " n AS (SELECT id, row_number() OVER () AS i FROM h)"
        " INSERT INTO spots (id, order_line_id, break_id, hold_id, status,"
        " length_seconds, advertiser_id, product_category_id, airs_at, rate_cents,"
        " class_rank, class_kind, notice, hold_expires_at)"
        " SELECT uuidv7(), l.id, b.id, n.id, 'held', 30, o.advertiser_id,"
        " o.product_category_id, b.airs_at, 1, 10, 'immediate', '0',"
        " now() - interval '1 h'"
        " FROM n JOIN (SELECT id, airs_at, row_number() OVER () - 1 AS i FROM breaks) b"
        " ON b.i = n.i %% 500, order_lines l JOIN orders o ON o.id = l.order_id"
        " WHERE l.id = %s",
        line,
        line,
    )
    world.sql("UPDATE breaks SET booked_seconds = 600")

    # Overlapping sweeps share the work: the loop's lock isn't needed for this.
    counts = await asyncio.gather(*(world.sweep(100) for _ in range(5)))
    while await world.sweep(100):
        pass

    assert sum(counts) > 100
    assert world.sql("SELECT status, count(*) FROM holds GROUP BY 1") == [
        ("expired", 10_000)
    ]
    assert world.sql("SELECT sum(booked_seconds) FROM breaks") == [0]
    assert len(breaks) == 500


# --- aired breaks ----------------------------------------------------------------


async def test_nothing_happens_to_an_aired_break(world: World) -> None:
    line, break_id = world.new_line(), world.new_break()
    held = await world.hold(line, break_id)
    booked = await world.book(line, break_id)
    world.expire(held.id)
    world.air(break_id)

    assert (await refusal(world.hold(line, break_id))).code == Code.BREAK_AIRED
    confirm = await refusal(world.booking.confirm_hold(world.caller, held.id))
    assert confirm.code == Code.HOLD_EXPIRED
    cancel = await refusal(world.booking.cancel_spot(world.caller, booked.spots[0].id))
    assert cancel.code == Code.BREAK_AIRED


async def test_no_hold_outlives_its_first_break(world: World) -> None:
    soon = world.new_break(airs_in=timedelta(minutes=10))
    later = world.new_break()
    hold = await world.hold(world.new_line(), later, soon, ttl=3_600)
    airs_at = world.sql("SELECT airs_at FROM breaks WHERE id = %s", soon)[0]
    assert hold.expires_at == airs_at
