"""verify.sql must find violations, or a clean load test proves nothing."""

from pathlib import Path
from uuid import uuid7

import pytest

from tests.integration.world import World

pytestmark = pytest.mark.anyio

SQL = (Path(__file__).parents[2] / "loadtest/verify.sql").read_text(encoding="utf-8")


def broken(world: World) -> set[str]:
    return {rule for rule, violations in world.sql(SQL) if violations}


async def test_a_busy_but_correct_database_passes(world: World) -> None:
    _, spot = await world.bumped()
    offer = await world.offer(spot, world.new_break())
    await world.booking.accept_offer(world.caller, offer.id)
    world.expire((await world.hold(world.new_line(), world.new_break())).id)
    assert broken(world) == {
        "events still unpublished",
        "preemptions the planner never handled",
    }
    world.sql("UPDATE outbox SET published_at = now()")
    world.sql("INSERT INTO inbox SELECT 'makegood_planner', id, now() FROM outbox")
    assert broken(world) == set()


async def test_it_finds_every_kind_of_violation(world: World) -> None:
    line, spot = await world.bumped()
    held = await world.hold(line, world.new_break())
    # As the owner, with triggers and constraints out of the way.
    with world.owner.transaction(force_rollback=True):
        for name in ("spots_separation", "spots_preemption_order"):
            world.sql(f"ALTER TABLE spots DROP CONSTRAINT {name}")
        crowded = world.new_break(30)
        world.raw_spot(world.new_line("Ace Autos"), crowded)
        world.raw_spot(world.new_line("Best Cars"), crowded)
        world.sql("UPDATE spots SET rate_cents = 10^9 WHERE id = %s", spot)
        world.sql("UPDATE holds SET status = 'released' WHERE id = %s", held.id)
        limited = world.new_line("Law", "law", per_week=1)
        for _ in range(2):
            world.raw_spot(limited, world.new_break())
        for _ in range(2):
            hold = world.insert(
                "holds",
                order_line_id=line,
                purpose="makegood",
                status="confirmed",
                expires_at="2100-01-01",
                id=uuid7(),
            )
            world.insert(
                "makegood_offers",
                id=uuid7(),
                preempted_spot_id=spot,
                hold_id=hold,
                status="accepted",
            )
        world.sql(
            "INSERT INTO outbox (id, type, event) SELECT uuidv7(), type, event"
            " FROM outbox WHERE type = 'booking.spot.preempted.v1'"
        )
        assert broken(world) == {rule for rule, _ in world.sql(SQL)}
