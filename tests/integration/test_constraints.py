"""The database refuses rows that break the rules, written past the service."""

from datetime import timedelta
from typing import Any

import psycopg
import pytest
from psycopg import errors
from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError

from tests.integration.world import World

pytestmark = pytest.mark.anyio


async def test_capacity(world: World) -> None:
    break_id = world.new_break(capacity=60)
    with pytest.raises(errors.CheckViolation, match="breaks_capacity"):
        world.sql("UPDATE breaks SET booked_seconds = 61 WHERE id = %s", break_id)
    with pytest.raises(errors.CheckViolation, match="breaks_capacity"):
        world.sql("UPDATE breaks SET booked_seconds = -1 WHERE id = %s", break_id)


async def test_one_break_per_station_per_moment(world: World) -> None:
    break_id = world.new_break()
    with pytest.raises(errors.UniqueViolation):
        world.sql(
            "INSERT INTO breaks (station_id, daypart_id, program, airs_at,"
            " broadcast_date, capacity_seconds) SELECT station_id, daypart_id,"
            " program, airs_at, broadcast_date, 120 FROM breaks WHERE id = %s",
            break_id,
        )


async def test_separation_allows_one_advertisers_pair_only(world: World) -> None:
    break_id = world.new_break()
    ace = world.new_line("Ace Autos")
    world.raw_spot(ace, break_id)
    world.raw_spot(ace, break_id)
    world.raw_spot(world.new_line("Lawyer", "law"), break_id)
    with pytest.raises(errors.ExclusionViolation, match="spots_separation"):
        world.raw_spot(world.new_line("Best Cars"), break_id)


async def test_one_first_position(world: World) -> None:
    break_id = world.new_break()
    line = world.new_line()
    world.raw_spot(line, break_id, position="first")
    with pytest.raises(errors.UniqueViolation, match="spots_bookend"):
        world.raw_spot(line, break_id, position="first")


@pytest.mark.parametrize(
    ("victim_class", "airs_in_days", "overrides", "constraint"),
    [
        ("IP", 30, {"preempted_by_class_rank": 10}, "spots_preemption_order"),
        ("IP", 30, {"preempted_by_class_rank": 5}, "spots_preemption_order"),
        ("IP", 30, {"preempted_by_spot_id": None}, "spots_preemption_order"),
        ("IP", 30, {"preempted_by_rate_cents": None}, "spots_preemption_order"),
        ("FIXED", 30, {"preempted_by_class_rank": 50}, "spots_fixed"),
        ("P2", 6, {}, "spots_notice"),
        ("IP", -1, {}, "spots_preempted_before_airing"),
        ("IP", 30, {"preempted_at": None}, "spots_preempted_has_time"),
    ],
)
async def test_illegal_preemptions(
    world: World,
    victim_class: str,
    airs_in_days: int,
    overrides: dict[str, Any],
    constraint: str,
) -> None:
    break_id = world.new_break(airs_in=timedelta(days=airs_in_days))
    victim = world.raw_spot(world.new_line(cls=victim_class), break_id)
    bumper = world.raw_spot(world.new_line("Lawyer", "law", cls="P1"), break_id)
    values = {
        "status": "preempted",
        "preempted_at": world.sql("SELECT now()")[0],
        "preempted_by_spot_id": bumper,
        "preempted_by_class_rank": 30,
        "preempted_by_rate_cents": 10_000,
        **overrides,
    }
    assignments = ", ".join(f"{column} = %s" for column in values)
    with pytest.raises(errors.CheckViolation, match=constraint):
        world.sql(
            f"UPDATE spots SET {assignments} WHERE id = %s", *values.values(), victim
        )


async def test_a_legal_preemption_with_the_same_class_and_a_higher_rate(
    world: World,
) -> None:
    break_id = world.new_break()
    victim = world.raw_spot(world.new_line(), break_id)
    bumper = world.raw_spot(world.new_line("Lawyer", "law"), break_id)
    world.sql(
        "UPDATE spots SET status = 'preempted', preempted_at = now(),"
        " preempted_by_spot_id = %s, preempted_by_class_rank = 10,"
        " preempted_by_rate_cents = 10001 WHERE id = %s",
        bumper,
        victim,
    )


async def test_held_spots_expire_before_airing(world: World) -> None:
    break_id = world.new_break(airs_in=timedelta(hours=1))
    hold = await world.hold(world.new_line(), break_id)
    with pytest.raises(errors.CheckViolation, match="spots_hold_before_airing"):
        world.sql("UPDATE spots SET hold_expires_at = airs_at + interval '1 s'")
    with pytest.raises(errors.CheckViolation, match="spots_held_expire"):
        world.sql("UPDATE spots SET hold_expires_at = NULL")
    with pytest.raises(errors.CheckViolation, match="spots_held_has_hold"):
        world.sql("UPDATE spots SET hold_id = NULL WHERE hold_id = %s", hold.id)


async def test_lines(world: World) -> None:
    line = world.new_line()
    for change in (
        "flight = 'empty'",
        "length_seconds = 20",
        "spots_per_week = 0",
        "rate_cents = -1",
    ):
        with pytest.raises(errors.CheckViolation):
            world.sql(f"UPDATE order_lines SET {change} WHERE id = %s", line)


async def test_history_covers_set_based_changes_and_is_append_only(
    world: World,
) -> None:
    break_id = world.new_break()
    line = world.new_line()
    spots = {world.raw_spot(line, break_id) for _ in range(2)}
    world.sql("UPDATE spots SET status = 'cancelled'")
    world.sql("UPDATE spots SET position = 'any'")  # no status change, no row

    rows = world.sql("SELECT spot_id, from_status, to_status FROM spot_history")
    assert sorted(rows, key=str) == sorted(
        [(s, None, "confirmed") for s in spots]
        + [(s, "confirmed", "cancelled") for s in spots],
        key=str,
    )
    for change in ("UPDATE spot_history SET actor = 'x'", "DELETE FROM spot_history"):
        with pytest.raises(psycopg.errors.RaiseException, match="append-only"):
            world.sql(change)


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE booking.orders SET advertiser_id = advertiser_id",
        "UPDATE booking.orders SET product_category_id = product_category_id",
        "UPDATE booking.order_lines SET rate_cents = 0",
        "UPDATE booking.breaks SET airs_at = now()",
        "UPDATE booking.breaks SET capacity_seconds = 600",
        "INSERT INTO booking.spot_history (spot_id, to_status, actor)"
        " VALUES (uuidv7(), 'held', 'me')",
        "DELETE FROM booking.spots",
    ],
)
async def test_the_app_role_may_not(world: World, statement: str) -> None:
    with pytest.raises(ProgrammingError, match="permission denied"):
        async with world.engine.begin() as conn:
            await conn.execute(text(statement))
