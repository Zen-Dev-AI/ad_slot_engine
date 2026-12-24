import asyncio

import pytest

from ad_sales.booking.domain.errors import BookingError, Code
from ad_sales.booking.public import PlaceHold, SpotRequest
from tests.integration.world import World

pytestmark = pytest.mark.anyio


@pytest.fixture
def command(world: World) -> PlaceHold:
    spots = [SpotRequest(break_id=world.new_break(capacity=30))]
    return PlaceHold(order_line_id=world.new_line(), spots=spots)


async def test_a_replay_returns_the_first_answer(
    world: World, command: PlaceHold
) -> None:
    caller = world.keyed("key-0001")
    first = await world.booking.place_hold(caller, command)
    assert await world.booking.place_hold(caller, command) == first
    assert world.sql("SELECT count(*) FROM holds") == [1]


async def test_a_refusal_is_replayed_too(world: World, command: PlaceHold) -> None:
    holder = await world.booking.place_hold(world.caller, command)
    caller = world.keyed("key-0001")
    with pytest.raises(BookingError) as first:
        await world.booking.place_hold(caller, command)
    # There is room now, but the first answer stands.
    await world.booking.release_hold(world.caller, holder.id)
    with pytest.raises(BookingError) as second:
        await world.booking.place_hold(caller, command)
    assert first.value.code == second.value.code == Code.BREAK_FULL
    assert first.value.details == second.value.details


async def test_the_key_belongs_to_one_request(world: World, command: PlaceHold) -> None:
    caller = world.keyed("key-0001")
    hold = await world.booking.place_hold(caller, command)
    other = command.model_copy(update={"ttl_seconds": 60})
    for call in (
        world.booking.place_hold(caller, other),
        world.booking.confirm_hold(caller, hold.id),
    ):
        with pytest.raises(BookingError) as caught:
            await call
        assert caught.value.code == Code.IDEMPOTENCY_KEY_REUSED


async def test_the_key_belongs_to_one_client(world: World, command: PlaceHold) -> None:
    await world.booking.place_hold(world.keyed("key-0001"), command)
    other = world.new_caller("ae").model_copy(update={"idempotency_key": "key-0001"})
    with pytest.raises(BookingError) as caught:
        await world.booking.place_hold(other, command)
    assert caught.value.code == Code.BREAK_FULL


async def test_20_concurrent_duplicates_book_once(
    world: World, command: PlaceHold
) -> None:
    caller = world.keyed("key-0001")
    answers = await asyncio.gather(
        *(world.booking.place_hold(caller, command) for _ in range(20))
    )
    assert len({a.id for a in answers}) == 1
    assert world.sql("SELECT count(*) FROM holds") == [1]


async def test_an_expired_key_is_new_again(world: World, command: PlaceHold) -> None:
    caller = world.keyed("key-0001")
    first = await world.booking.place_hold(caller, command)
    await world.booking.release_hold(world.caller, first.id)
    world.sql("UPDATE idempotency_keys SET expires_at = now()")
    second = await world.booking.place_hold(caller, command)
    assert second.id != first.id


async def test_a_failure_does_not_use_up_the_key(
    world: World, command: PlaceHold, monkeypatch: pytest.MonkeyPatch
) -> None:
    caller = world.keyed("key-0001")

    async def crash(*_: object) -> None:
        raise RuntimeError

    with monkeypatch.context() as patch:
        patch.setattr("ad_sales.booking.adapters.store.PgStore.insert_spots", crash)
        with pytest.raises(RuntimeError):
            await world.booking.place_hold(caller, command)
    assert (await world.booking.place_hold(caller, command)).status == "active"
