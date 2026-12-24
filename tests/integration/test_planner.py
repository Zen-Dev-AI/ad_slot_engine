import asyncio
from datetime import date, timedelta
from typing import Any
from uuid import UUID, uuid7

import pytest

from ad_sales.booking.adapters.store import PgStore
from ad_sales.booking.consumers import MakegoodPlanner
from tests.integration.world import World

pytestmark = pytest.mark.anyio


async def plan(world: World, *, times: int = 1) -> list[Any]:
    """Handle the last preemption event. Returns the breaks that were offered."""
    (event,) = world.sql(
        "SELECT event FROM outbox WHERE type = 'booking.spot.preempted.v1'"
        " ORDER BY id DESC LIMIT 1"
    )
    planner = MakegoodPlanner(world.uow)
    await asyncio.gather(*(planner.handle(event) for _ in range(times)))
    return world.sql(
        "SELECT s.break_id FROM makegood_offers o JOIN spots s ON s.hold_id = o.hold_id"
        " ORDER BY o.id"
    )


async def test_concurrent_duplicates_make_one_offer(world: World) -> None:
    await world.bumped()
    expected = world.new_break()
    world.new_break()
    assert await plan(world, times=8) == [expected]
    assert world.sql("SELECT consumer FROM inbox") == ["makegood_planner"]
    actors = "SELECT DISTINCT actor FROM spot_history WHERE to_status = 'held'"
    assert "makegood_planner" in world.sql(actors)
    await world.assert_invariants()


async def test_it_skips_every_break_that_would_not_do(world: World) -> None:
    await world.bumped()
    days = (timedelta(days=d) for d in range(2, 30))
    world.new_break(airs_in=timedelta(hours=20))  # too soon to ask the buyer
    world.new_break(15, airs_in=next(days))  # too full
    rival = world.new_break(airs_in=next(days))
    await world.book(world.new_line("Best"), rival)
    other = world.insert("dayparts", station_id=world.station, code="PRIME")
    wrong_daypart = world.new_break(airs_in=next(days))
    world.sql("UPDATE breaks SET daypart_id = %s WHERE id = %s", other, wrong_daypart)
    outside = world.new_break(airs_in=next(days))
    world.sql(
        "UPDATE breaks SET broadcast_date = %s WHERE id = %s", date(2101, 1, 1), outside
    )
    good = world.new_break(airs_in=next(days))
    world.new_break(airs_in=next(days))
    assert await plan(world) == [good]


async def test_nothing_fits(world: World) -> None:
    _, spot = await world.bumped()
    assert await plan(world) == []
    assert world.statuses("spots", spot) == ["preempted"]  # stays on the backlog
    assert world.sql("SELECT count(*) FROM inbox") == [1]


async def test_a_break_that_filled_up_meanwhile_is_passed_over(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    await world.bumped()
    full, good = world.new_break(15), world.new_break()

    async def stale(*_: object) -> list[UUID]:
        return [full, good]

    monkeypatch.setattr(PgStore, "makegood_candidates", stale)
    assert await plan(world) == [good]
    assert world.sql("SELECT count(*) FROM holds WHERE status = 'active'") == [1]


async def test_an_offer_made_by_hand_wins(world: World) -> None:
    _, spot = await world.bumped()
    by_hand = world.new_break()
    world.new_break(airs_in=timedelta(days=3))
    await world.offer(spot, by_hand)
    assert await plan(world) == [by_hand]


async def test_an_event_for_an_unknown_spot_is_harmless(world: World) -> None:
    await world.bumped()
    world.sql(
        "UPDATE outbox SET event = jsonb_set(event, '{data,spot_id}', to_jsonb(%s::text))",
        str(uuid7()),
    )
    assert await plan(world) == []
