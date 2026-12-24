import asyncio
from typing import Any
from uuid import uuid7

import pytest

from ad_sales.platform.consumer import Consumer, process, retry_delay, run_consumer
from ad_sales.platform.errors import LockTimeoutError
from ad_sales.platform.queue import Message, Received, SqsPublisher, SqsQueues
from tests.fakes import FakeQueue

pytestmark = pytest.mark.anyio


async def handle(event: dict[str, Any]) -> None:
    match event["do"]:
        case "retryable":
            raise LockTimeoutError
        case "slow":
            await asyncio.sleep(5)
        case "bug":
            raise ZeroDivisionError


@pytest.mark.parametrize(
    ("body", "outcome"),
    [
        ('{"do": "fine"}', "deleted"),
        ('{"do": "retryable"}', "retried"),
        ('{"do": "slow"}', "retried"),
        ('{"do": "bug"}', "dead"),
        ("not json", "dead"),
        ("[1]", "dead"),
    ],
)
async def test_what_happens_to_a_message(body: str, outcome: str) -> None:
    queue = FakeQueue()
    consumer = Consumer("test", queue, handle, time_limit_s=0.05)
    await process(consumer, Received("r", body, 1))
    assert queue.log == [(outcome, "r")]


async def test_a_stop_lets_the_message_finish() -> None:
    stop = asyncio.Event()

    async def stopping(event: dict[str, Any]) -> None:
        stop.set()
        await asyncio.sleep(0.05)

    queue = FakeQueue("{}", "{}")
    await run_consumer(Consumer("test", queue, stopping, 5), stop)
    assert queue.log == [("deleted", "0")]
    assert len(queue.waiting) == 1


async def test_a_queue_that_is_down_is_tried_again() -> None:
    stop = asyncio.Event()

    class Flaky(FakeQueue):
        calls = 0

        async def receive(self) -> Received | None:
            self.calls += 1
            if self.calls == 1:
                raise ConnectionRefusedError
            stop.set()
            return await super().receive()

    queue = Flaky('{"do": "fine"}')
    await asyncio.wait_for(run_consumer(Consumer("t", queue, handle, 5), stop), 5)
    assert queue.log == [("deleted", "0")]


def test_retries_wait_longer_and_never_too_long() -> None:
    assert {retry_delay(1) for _ in range(100)} == {1, 2}
    assert max(retry_delay(50) for _ in range(1_000)) <= 60


async def test_events_without_a_subscriber_need_no_queue() -> None:
    publisher = SqsPublisher(SqsQueues(client=None), {})
    message = Message(uuid7(), "nobody.cares.v1", {})
    assert await publisher.publish([message]) == {message.id}
