import asyncio
from datetime import timedelta

import pytest

from ad_sales.booking.adapters.store import PgStore
from ad_sales.booking.domain.errors import BookingError, Code
from ad_sales.booking.public import SpotRequest
from tests.integration.world import World

pytestmark = pytest.mark.anyio

ORPHANS = """
    SELECT count(*) FROM spots v LEFT JOIN spots b ON b.id = v.preempted_by_spot_id
    WHERE v.status = 'preempted' AND b.status IS DISTINCT FROM 'confirmed'
"""


async def test_a_higher_rate_takes_a_full_break(world: World) -> None:
    break_id = world.new_break(30)
    cheap = await world.book(world.new_line("Law", "law"), break_id)
    dear = world.new_line(rate=20_000)
    with pytest.raises(BookingError) as full:  # a plain hold bumps nobody
        await world.hold(dear, break_id)
    assert full.value.code == Code.BREAK_FULL

    view = await world.preempt(dear, break_id)
    assert [s.status for s in view.spots] == ["confirmed"]
    assert [(s.id, s.preempted_by_spot_id) for s in view.preempted] == [
        (cheap.spots[0].id, view.spots[0].id)
    ]
    assert world.booked(break_id) == 30
    snapshot = world.sql(
        "SELECT preempted_by_class_rank, preempted_by_rate_cents FROM spots"
        " WHERE id = %s",
        cheap.spots[0].id,
    )
    assert snapshot == [(10, 20_000)]
    await world.assert_invariants()


async def test_equal_terms_are_not_enough(world: World) -> None:
    break_id = world.new_break(30)
    await world.book(world.new_line("Law", "law"), break_id)
    with pytest.raises(BookingError) as refused:
        await world.preempt(world.new_line(), break_id)
    assert refused.value.code == Code.PREEMPTION_NOT_POSSIBLE


@pytest.mark.parametrize("capacity", [60, 300])
async def test_a_competitors_bookend_pair_goes(world: World, capacity: int) -> None:
    break_id = world.new_break(capacity)
    pair = [
        SpotRequest(break_id=break_id, position="first"),
        SpotRequest(break_id=break_id, position="last"),
    ]
    rival = await world.book(world.new_line("Best"), *pair)
    view = await world.preempt(world.new_line("Ace", cls="P2"), break_id)
    assert {s.id for s in view.preempted} == {s.id for s in rival.spots}
    assert world.booked(break_id) == 30
    await world.assert_invariants()


async def test_one_break_that_cannot_be_won_changes_nothing(world: World) -> None:
    easy, hard = world.new_break(30), world.new_break(30)
    cheap = await world.book(world.new_line("Law", "law"), easy)
    fixed = await world.book(world.new_line("Law", "law", cls="FIXED"), hard)
    with pytest.raises(BookingError) as refused:
        await world.preempt(world.new_line(cls="P1"), easy, hard)
    assert refused.value.details["break_id"] == str(hard)
    ids = [cheap.spots[0].id, fixed.spots[0].id]
    assert world.statuses("spots", *ids) == ["confirmed", "confirmed"]
    assert (world.booked(easy), world.booked(hard)) == (30, 30)


async def test_an_expired_hold_makes_room_first(world: World) -> None:
    break_id = world.new_break(60)
    kept = await world.book(world.new_line("Law", "law"), break_id)
    stale = await world.hold(world.new_line("Food", "food"), break_id)
    world.expire(stale.id)
    view = await world.preempt(world.new_line(rate=20_000), break_id)
    assert view.preempted == []
    assert world.statuses("spots", kept.spots[0].id) == ["confirmed"]
    await world.assert_invariants()


async def test_an_aired_break_is_refused(world: World) -> None:
    break_id = world.new_break(30)
    await world.book(world.new_line("Law", "law"), break_id)
    world.air(break_id)
    with pytest.raises(BookingError) as refused:
        await world.preempt(world.new_line(rate=20_000), break_id)
    assert refused.value.code == Code.BREAK_AIRED


async def test_inside_the_notice_window_is_refused(world: World) -> None:
    break_id = world.new_break(30, airs_in=timedelta(days=13))
    await world.book(world.new_line("Law", "law", cls="P1"), break_id)
    with pytest.raises(BookingError) as refused:
        await world.preempt(world.new_line(cls="FIXED"), break_id)
    assert refused.value.details["blocked_by"][0]["reason"] == "inside_notice"


@pytest.mark.parametrize("step", ["add_seconds", "replace_spots", "save_response"])
async def test_a_crash_halfway_leaves_the_victim_alone(
    world: World, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    break_id = world.new_break(30)
    cheap = await world.book(world.new_line("Law", "law"), break_id)
    dear = world.new_line(rate=20_000)
    real = getattr(PgStore, step)

    async def crash(*args: object) -> None:
        await real(*args)
        raise ConnectionResetError("the process died here")

    with monkeypatch.context() as patch:
        patch.setattr(PgStore, step, crash)
        world.caller = world.keyed("crash-key")
        with pytest.raises(ConnectionResetError):
            await world.preempt(dear, break_id)
    assert world.statuses("spots", cheap.spots[0].id) == ["confirmed"]
    assert world.booked(break_id) == 30
    # The key wasn't kept either, so the client's retry does the work.
    assert len((await world.preempt(dear, break_id)).preempted) == 1
    assert world.sql(ORPHANS) == [0]


async def test_racing_holds_cancels_and_preemptions(world: World) -> None:
    breaks = [world.new_break(60) for _ in range(3)]
    lines = [world.new_line(f"A{i}", f"c{i}", rate=1_000 * (i + 1)) for i in range(12)]
    booked = [await world.book(line, *breaks) for line in lines[:2]]
    refusals: set[str] = set()

    async def attempt(work: object) -> None:
        try:
            await work  # ty: ignore[invalid-await]
        except BookingError as exc:
            refusals.add(exc.code)

    await asyncio.gather(
        *(attempt(world.preempt(line, *reversed(breaks))) for line in lines[2:]),
        *(attempt(world.book(line, *breaks)) for line in lines[2:]),
        *(
            attempt(world.booking.cancel_spot(world.caller, spot.id))
            for hold in booked
            for spot in hold.spots
        ),
    )
    allowed = {Code.BREAK_FULL, Code.PREEMPTION_NOT_POSSIBLE, Code.INVALID_STATE}
    assert refusals <= allowed
    assert [world.booked(b) for b in breaks] == [60] * 3
    # Every bumped spot was outranked, and points to a spot that was confirmed.
    # That one may have been bumped itself since, so follow the history.
    assert world.sql("""
        SELECT count(*) FROM spots v WHERE v.status = 'preempted' AND NOT EXISTS (
            SELECT FROM spot_history h WHERE h.spot_id = v.preempted_by_spot_id
            AND h.to_status = 'confirmed')
    """) == [0]
    await world.assert_invariants()
