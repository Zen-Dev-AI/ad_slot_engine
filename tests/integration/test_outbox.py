import asyncio
from uuid import UUID

import psycopg
import pytest

from ad_sales.booking.adapters.store import PgStore
from ad_sales.booking.consumers import MakegoodPlanner
from ad_sales.booking.domain.errors import BookingError
from ad_sales.entrypoints.generated import envelope
from ad_sales.platform.errors import DependencyUnavailableError
from ad_sales.platform.outbox import OutboxRelay
from tests.fakes import FakePublisher
from tests.integration.world import World

pytestmark = pytest.mark.anyio


@pytest.fixture
def publisher() -> FakePublisher:
    return FakePublisher()


@pytest.fixture
def relay(world: World, publisher: FakePublisher) -> OutboxRelay:
    return OutboxRelay(world.engine, world.settings, publisher)


def emitted(world: World) -> list[str]:
    types = world.sql("SELECT type FROM outbox ORDER BY id")
    world.sql("TRUNCATE outbox")
    return [t.removeprefix("booking.").removesuffix(".v1") for t in types]


def unpublished(world: World) -> int:
    return world.sql("SELECT count(*) FROM outbox WHERE published_at IS NULL")[0]


async def test_every_change_emits_its_events(world: World) -> None:
    line, spot = await world.bumped()
    for type_, body in world.sql("SELECT type, event FROM outbox"):
        envelope(type_).model_validate(body)
    assert emitted(world) == [
        "hold.placed",
        "spots.confirmed",
        "spots.confirmed",
        "spot.preempted",
    ]
    booking, me = world.booking, world.caller
    hold = await world.hold(line, world.new_break())
    await booking.release_hold(me, hold.id)
    assert emitted(world) == ["hold.placed", "hold.released"]
    booked = await world.book(line, world.new_break())
    await booking.cancel_spot(me, booked.spots[0].id)
    assert emitted(world) == ["hold.placed", "spots.confirmed", "spot.cancelled"]

    await booking.reject_offer(me, (await world.offer(spot, world.new_break())).id)
    started = ["hold.placed", "makegood.offered"]
    assert emitted(world) == [*started, "hold.released", "makegood.rejected"]
    world.expire((await world.offer(spot, world.new_break())).hold.id)
    await world.sweep()
    assert emitted(world) == [*started, "hold.expired", "makegood.expired"]
    await booking.accept_offer(me, (await world.offer(spot, world.new_break())).id)
    assert emitted(world) == [*started, "spots.confirmed", "makegood.accepted"]


async def test_a_booking_that_rolls_back_emits_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(BookingError):
        await world.hold(world.new_line(), world.new_break(15))
    real = PgStore.emit

    async def crash(*args: object) -> None:
        await real(*args)  # ty: ignore[invalid-argument-type]
        raise ConnectionResetError

    monkeypatch.setattr(PgStore, "emit", crash)
    with pytest.raises(ConnectionResetError):
        await world.hold(world.new_line(), world.new_break())
    assert emitted(world) == []


async def test_a_hold_freed_in_two_sweeps_expires_once(world: World) -> None:
    first, second = world.new_break(), world.new_break()
    hold = await world.hold(world.new_line(), first, second)
    world.expire(hold.id)
    emitted(world)
    with world.owner.transaction():
        world.sql("SELECT 1 FROM breaks WHERE id = %s FOR UPDATE", second)
        await world.sweep()  # skips the locked break
    assert (world.booked(first), world.booked(second)) == (0, 30)
    await world.sweep()
    assert world.booked(second) == 0
    assert emitted(world) == ["hold.expired"]


async def test_published_once_and_marked(
    world: World, relay: OutboxRelay, publisher: FakePublisher
) -> None:
    await world.bumped()
    assert await relay.run_batch() is False
    assert (len(publisher.sent), unpublished(world)) == (4, 0)
    await relay.run_batch()
    assert len(publisher.sent) == 4


async def test_a_late_commit_with_a_smaller_id_is_still_sent(
    world: World, relay: OutboxRelay, publisher: FakePublisher
) -> None:
    insert = "INSERT INTO booking.outbox (id, type, event) VALUES (%s, 'x', '{}')"
    early, late = UUID(int=1), UUID(int=2)
    dsn = world.settings.database_url.get_secret_value().replace("+psycopg", "")
    with psycopg.connect(dsn) as slow:
        slow.execute(insert, [early])  # took its id first, commits last
        world.sql(insert, late)
        await relay.run_batch()
        assert [m.id for m in publisher.sent] == [late]
    await relay.run_batch()
    assert [m.id for m in publisher.sent] == [late, early]


async def test_events_wait_while_the_queue_is_down(
    world: World, relay: OutboxRelay, publisher: FakePublisher
) -> None:
    await world.bumped()
    publisher.down = True
    with pytest.raises(DependencyUnavailableError):
        await relay.run_batch()
    assert unpublished(world) == 4
    publisher.down = False
    publisher.refuse = {"booking.spot.preempted.v1"}
    with pytest.raises(DependencyUnavailableError):
        await relay.run_batch()  # one refused message doesn't stop the others
    assert unpublished(world) == 1
    publisher.refuse = set()
    await relay.run_batch()
    assert (unpublished(world), len(publisher.sent)) == (0, 4)


async def test_a_crash_before_marking_takes_effect_once(
    world: World,
    relay: OutboxRelay,
    publisher: FakePublisher,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, spot = await world.bumped()
    world.new_break()

    async def published_then_died(*_: object) -> set[UUID]:
        await FakePublisher.publish(publisher, *_)  # ty: ignore[invalid-argument-type]
        raise ConnectionResetError

    with monkeypatch.context() as patch:
        patch.setattr(publisher, "publish", published_then_died)
        with pytest.raises(DependencyUnavailableError):
            await relay.run_batch()
    await relay.run_batch()
    copies = [m for m in publisher.sent if m.type == MakegoodPlanner.event_type]
    assert len(copies) == 2
    assert copies[0] == copies[1]
    planner = MakegoodPlanner(world.uow)
    await asyncio.gather(*(planner.handle(m.body) for m in copies))
    offers = "SELECT status FROM makegood_offers WHERE preempted_spot_id = %s"
    assert world.sql(offers, spot) == ["offered"]
