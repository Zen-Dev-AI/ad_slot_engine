"""The consumer runner: one message at a time from a queue to a handler.

A handler applies the message's effect and its inbox row in one transaction, so
a message that arrives twice takes effect once.
"""

import asyncio
import json
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import structlog
from opentelemetry import trace
from opentelemetry.context import Context

from ad_sales.platform.errors import is_retryable
from ad_sales.platform.loops import backoff, wait
from ad_sales.platform.queue import Queue, Received
from ad_sales.platform.tracing import context_from

log = structlog.stdlib.get_logger(__name__)
tracer = trace.get_tracer(__name__)

MAX_RETRY_S = 60


@dataclass(frozen=True, slots=True)
class Consumer:
    name: str
    queue: Queue
    handle: Callable[[dict[str, Any]], Awaitable[None]]
    time_limit_s: float


async def run_consumer(consumer: Consumer, stop: asyncio.Event) -> None:
    """Until ``stop``. The message being handled is finished first."""
    failures = 0
    while not stop.is_set():
        try:
            message = await consumer.queue.receive()
            if message is not None:
                await process(consumer, message)
            failures = 0
        except Exception as exc:
            # The queue itself failed. An unfinished message comes back later.
            failures += 1
            log.warning(
                "queue_unavailable", consumer=consumer.name, error=type(exc).__name__
            )
            await wait(stop, backoff(failures))


async def process(consumer: Consumer, message: Received) -> None:
    event, parent = _read(message.body)
    with tracer.start_as_current_span(
        f"process {consumer.name}", context=parent, kind=trace.SpanKind.CONSUMER
    ):
        try:
            async with asyncio.timeout(consumer.time_limit_s):
                await consumer.handle(event)
        except Exception as exc:
            if is_retryable(exc) or isinstance(exc, TimeoutError):
                seconds = retry_delay(message.receives)
                log.warning(
                    "message_retried",
                    consumer=consumer.name,
                    error=type(exc).__name__,
                    receives=message.receives,
                    retry_in_s=seconds,
                )
                # After 5 receives the queue itself moves it to the DLQ.
                await consumer.queue.retry_in(message, seconds)
            else:
                log.exception("message_dead_lettered", consumer=consumer.name)
                await consumer.queue.dead_letter(message)
        else:
            await consumer.queue.delete(message)


def _read(body: str) -> tuple[dict[str, Any], Context]:
    """An unreadable body becomes an empty event, which every handler refuses."""
    try:
        event = json.loads(body)
        return event, context_from(event.get("traceparent"))
    except ValueError, AttributeError:
        return {}, Context()


def retry_delay(receives: int) -> int:
    """Whole seconds, growing, with jitter so that failures don't come back together."""
    longest = min(MAX_RETRY_S, 2**receives)
    return random.randint(1, longest)  # noqa: S311
