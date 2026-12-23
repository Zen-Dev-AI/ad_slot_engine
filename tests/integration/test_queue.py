"""Through a real ElasticMQ, and through the whole worker."""

import asyncio
import json
import os
import subprocess
import sys
import time
from collections.abc import AsyncIterator, Callable
from typing import Any
from uuid import uuid7

import pytest

from ad_sales.entrypoints import worker
from ad_sales.platform.config import Settings
from ad_sales.platform.consumer import Consumer, process
from ad_sales.platform.errors import LockTimeoutError
from ad_sales.platform.queue import (
    Message,
    SqsPublisher,
    SqsQueue,
    SqsQueues,
    sqs_client,
)
from ad_sales.platform.telemetry import Telemetry
from tests.integration.world import World

pytestmark = pytest.mark.anyio

OFFERS = "SELECT count(*) FROM makegood_offers"


@pytest.fixture
async def queues(queue_settings: Settings) -> AsyncIterator[SqsQueues]:
    async with sqs_client(queue_settings) as client:
        yield SqsQueues(client)


async def until(condition: Callable[[], object], seconds: float = 15) -> None:
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        await asyncio.sleep(0.05)


async def test_send_receive_delete(queues: SqsQueues, queue_settings: Settings) -> None:
    queue = SqsQueue(queues, queue_settings.queue_name, queue_settings)
    publisher = SqsPublisher(queues, {"a.v1": queue.name})
    messages = [Message(uuid7(), "a.v1", {"n": n}) for n in range(10)]
    assert await publisher.publish(messages) == {m.id for m in messages}
    seen = []
    while message := await queue.receive():
        seen.append(json.loads(message.body)["n"])
        await queue.delete(message)
    assert sorted(seen) == list(range(10))


async def test_failing_messages_end_in_the_dead_letter_queue(
    queues: SqsQueues, queue_settings: Settings
) -> None:
    queue = SqsQueue(queues, queue_settings.queue_name, queue_settings)
    publisher = SqsPublisher(queues, {"a.v1": queue.name})

    async def handle(event: dict[str, Any]) -> None:
        raise LockTimeoutError if event["retryable"] else ValueError

    async def one() -> int:
        message = await queue.receive()
        assert message is not None
        await process(Consumer("test", queue, handle, 5), message)
        return message.receives

    await publisher.publish([Message(uuid7(), "a.v1", {"retryable": False})])
    assert await one() == 1
    assert await queue.dlq_depth() == 1  # straight away
    await publisher.publish([Message(uuid7(), "a.v1", {"retryable": True})])
    assert await one() == 1
    message = None
    for _ in range(5):  # back after a jittered 1 or 2 seconds
        if message := await queue.receive():
            break
    assert message is not None
    assert message.receives == 2
    await queue.retry_in(message, 0)
    assert await queue.receive() is None  # 2 receives were the limit
    assert await queue.dlq_depth() == 2


async def run_worker(settings: Settings, stop: asyncio.Event) -> None:
    await worker.run(settings, Telemetry(settings, service_name="test"), stop)


async def test_a_preemption_becomes_an_offer(
    world: World, queue_settings: Settings
) -> None:
    stop = asyncio.Event()
    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(run_worker(queue_settings, stop))
        expected = world.new_break()
        _, spot = await world.bumped()
        await until(lambda: world.sql(OFFERS) == [1])
        stop.set()
    assert world.sql(
        "SELECT o.preempted_spot_id, s.break_id FROM makegood_offers o"
        " JOIN spots s ON s.hold_id = o.hold_id"
    ) == [(spot, expected)]
    await world.assert_invariants()


def waiting_for_a_lock(world: World) -> bool:
    return world.sql(
        "SELECT count(*) > 0 FROM pg_locks WHERE NOT granted AND locktype IN"
        " ('transactionid', 'tuple')"
    )[0]


async def test_a_stopped_worker_finishes_its_message(
    world: World, queue_settings: Settings
) -> None:
    expected = world.new_break()
    await world.bumped()
    stop = asyncio.Event()
    async with asyncio.TaskGroup() as tasks:
        with world.owner.transaction():
            world.sql("SELECT 1 FROM breaks WHERE id = %s FOR UPDATE", expected)
            tasks.create_task(run_worker(queue_settings, stop))
            await until(lambda: waiting_for_a_lock(world))
            stop.set()
            await asyncio.sleep(0.2)
    assert world.sql(OFFERS) == [1]


async def test_a_killed_worker_loses_nothing(
    world: World, queue_settings: Settings
) -> None:
    expected = world.new_break()
    await world.bumped()
    settings = queue_settings.model_copy(
        update={"queue_visibility_timeout_s": 3, "consumer_time_limit_s": 2.5}
    )
    environment = {
        **os.environ,
        "ADS_DATABASE_URL": settings.database_url.get_secret_value(),
        "ADS_QUEUE_ENDPOINT_URL": str(settings.queue_endpoint_url),
        "ADS_QUEUE_NAME": settings.queue_name,
        "ADS_QUEUE_VISIBILITY_TIMEOUT_S": "3",
        "ADS_CONSUMER_TIME_LIMIT_S": "2.5",
    }
    with world.owner.transaction():
        world.sql("SELECT 1 FROM breaks WHERE id = %s FOR UPDATE", expected)
        process = subprocess.Popen(  # noqa: ASYNC220
            [sys.executable, "-m", "ad_sales.entrypoints.cli", "worker"],
            env=environment,
            stdout=subprocess.DEVNULL,
        )
        try:
            await until(lambda: waiting_for_a_lock(world))
        finally:
            process.kill()  # no clean-up of any kind
            process.wait()
    assert world.sql(OFFERS) == [0]

    stop = asyncio.Event()
    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(run_worker(settings, stop))
        await until(lambda: world.sql(OFFERS) == [1])
        stop.set()
    assert world.sql("SELECT count(*) FROM inbox") == [1]
    await world.assert_invariants()
