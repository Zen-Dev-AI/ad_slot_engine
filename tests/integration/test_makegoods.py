import asyncio

import pytest

from ad_sales.booking.adapters.maintenance import PgMaintenance
from ad_sales.booking.domain.errors import BookingError, Code
from ad_sales.booking.public import OfferView
from ad_sales.platform.db import transaction
from tests.integration.world import World

pytestmark = pytest.mark.anyio


async def backlog(world: World) -> float:
    async with transaction(world.engine, world.settings) as conn:
        return (await PgMaintenance(world.settings).gauges(conn))["makegood_backlog"]


async def refused(work: object) -> BookingError:
    with pytest.raises(BookingError) as exc:
        await work  # ty: ignore[invalid-await]
    return exc.value


async def test_accepting_makes_the_spot_good(world: World) -> None:
    _, spot = await world.bumped()
    assert await backlog(world) == 1
    break_id = world.new_break()
    offer = await world.offer(spot, break_id)
    assert (offer.status, offer.hold.purpose) == ("offered", "makegood")
    assert (world.booked(break_id), await backlog(world)) == (30, 0)

    accepted = await world.booking.accept_offer(world.caller, offer.id)
    assert (accepted.status, accepted.hold.status) == ("accepted", "confirmed")
    assert accepted.hold.spots[0].status == "confirmed"
    assert world.statuses("spots", spot) == ["made_good"]
    assert await backlog(world) == 0
    again = await refused(world.booking.accept_offer(world.caller, offer.id))
    assert again.code == Code.INVALID_STATE
    await world.assert_invariants()


async def test_rejecting_gives_the_seconds_back(world: World) -> None:
    _, spot = await world.bumped()
    break_id = world.new_break()
    offer = await world.offer(spot, break_id)
    rejected = await world.booking.reject_offer(world.caller, offer.id)
    assert (rejected.status, rejected.hold.status) == ("rejected", "released")
    assert world.booked(break_id) == 0
    assert world.statuses("spots", spot) == ["preempted"]
    assert await backlog(world) == 0  # the buyer said no: not work any more
    assert (await world.offer(spot, break_id)).status == "offered"  # but may be asked


@pytest.mark.parametrize("swept", [True, False])
async def test_a_late_answer_is_refused(world: World, swept: bool) -> None:
    _, spot = await world.bumped()
    break_id = world.new_break()
    offer = await world.offer(spot, break_id)
    world.expire(offer.hold.id)
    if swept:
        await world.sweep()
    for answer in (world.booking.accept_offer, world.booking.reject_offer):
        assert (await refused(answer(world.caller, offer.id))).code == Code.HOLD_EXPIRED
    await world.sweep()
    assert (await world.booking.get_offer(offer.id)).status == "expired"
    assert (world.booked(break_id), await backlog(world)) == (0, 1)
    assert (await world.offer(spot, break_id)).status == "offered"


async def test_one_open_offer_under_concurrent_creation(world: World) -> None:
    _, spot = await world.bumped()
    results = await asyncio.gather(
        *(world.offer(spot, world.new_break()) for _ in range(8)),
        return_exceptions=True,
    )
    assert sum(isinstance(r, OfferView) for r in results) == 1
    codes = {r.code for r in results if isinstance(r, BookingError)}
    assert codes == {Code.OFFER_EXISTS}
    await world.assert_invariants()


async def test_what_cannot_be_offered(world: World) -> None:
    line, spot = await world.bumped()
    aired = world.new_break()
    world.air(aired)
    assert (await refused(world.offer(spot, aired))).code == Code.BREAK_AIRED
    full = world.new_break(15)
    assert (await refused(world.offer(spot, full))).code == Code.BREAK_FULL
    rival = world.new_break()
    await world.book(world.new_line("Best"), rival)
    conflict = await refused(world.offer(spot, rival))
    assert conflict.code == Code.SEPARATION_CONFLICT
    fine = (await world.book(line, world.new_break())).spots[0]
    code = (await refused(world.offer(fine.id, world.new_break()))).code
    assert code == Code.INVALID_STATE


async def test_the_offers_hold_is_answered_through_the_offer(world: World) -> None:
    _, spot = await world.bumped()
    offer = await world.offer(spot, world.new_break())
    for end in (world.booking.confirm_hold, world.booking.release_hold):
        error = await refused(end(world.caller, offer.hold.id))
        assert error.code == Code.INVALID_STATE


async def test_accept_and_reject_racing(world: World) -> None:
    _, spot = await world.bumped()
    offer = await world.offer(spot, world.new_break())
    results = await asyncio.gather(
        *(world.booking.accept_offer(world.caller, offer.id) for _ in range(4)),
        *(world.booking.reject_offer(world.caller, offer.id) for _ in range(4)),
        return_exceptions=True,
    )
    assert sum(isinstance(r, OfferView) for r in results) == 1
    await world.assert_invariants()
