"""The outbox relay: publishes events that were committed with their change.

At least once. A crash after publishing and before marking sends an event
again; the consumer's inbox drops the duplicate.
"""

import asyncio
from collections.abc import Sequence
from datetime import datetime
from typing import Any

import structlog
from opentelemetry import trace
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from ad_sales.platform.config import Settings
from ad_sales.platform.db import transaction
from ad_sales.platform.errors import DependencyUnavailableError
from ad_sales.platform.queue import BATCH, Message, Publisher
from ad_sales.platform.tracing import context_from

log = structlog.stdlib.get_logger(__name__)
tracer = trace.get_tracer(__name__)

LIMIT = 500
IN_FLIGHT = 8

# No cursor: an event that commits late, with a smaller id, is still found.
UNPUBLISHED = text("""
    SELECT id, type, event, created_at FROM booking.outbox
    WHERE published_at IS NULL ORDER BY id LIMIT :limit
""")
MARK = text("""
    UPDATE booking.outbox SET published_at = clock_timestamp()
    WHERE id = ANY(:ids) AND published_at IS NULL
""")


class OutboxRelay:
    def __init__(
        self, engine: AsyncEngine, settings: Settings, publisher: Publisher
    ) -> None:
        self.engine = engine
        self.settings = settings
        self.publisher = publisher

    async def run_batch(self) -> bool:
        """Publish what is waiting. True if there may be more."""
        async with transaction(self.engine, self.settings) as conn:
            rows = (await conn.execute(UNPUBLISHED, {"limit": LIMIT})).all()
        if not rows:
            return False

        # No transaction is open while we talk to the queue.
        slots = asyncio.Semaphore(IN_FLIGHT)
        batches = [rows[i : i + BATCH] for i in range(0, len(rows), BATCH)]
        results = await asyncio.gather(
            *(self._publish(slots, batch) for batch in batches), return_exceptions=True
        )
        failures = [r for r in results if isinstance(r, BaseException)]
        sent = [id_ for r in results if not isinstance(r, BaseException) for id_ in r]
        if sent:
            async with transaction(self.engine, self.settings) as conn:
                await conn.execute(MARK, {"ids": sent})
        if len(sent) < len(rows):
            # They stay in the outbox. The loop runner slows down and tries again.
            raise DependencyUnavailableError(
                f"{len(rows) - len(sent)} of {len(rows)} events were not accepted"
            ) from (failures[0] if failures else None)
        return len(rows) == LIMIT

    async def _publish(self, slots: asyncio.Semaphore, rows: Sequence[Any]) -> list:
        messages = [Message(row.id, row.type, row.event) for row in rows]
        async with slots:
            sent = await self.publisher.publish(messages)
        for row in rows:
            if row.id in sent:
                _trace_wait(row.type, row.event, row.created_at)
        return list(sent)


def _trace_wait(type_: str, event: dict[str, Any], created_at: datetime) -> None:
    """A span for the event's time in the outbox, inside its request's trace."""
    tracer.start_span(
        f"outbox {type_}",
        context=context_from(event.get("traceparent")),
        kind=trace.SpanKind.PRODUCER,
        start_time=int(created_at.timestamp() * 1e9),
    ).end()
