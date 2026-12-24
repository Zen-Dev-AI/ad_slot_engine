"""Gauges read from the database, by every worker process.

Not a guarded loop: if the process running the loops hangs, another one still
reports how old their last success is. Each gauge is set on every collection,
also when it's 0.
"""

import asyncio

import structlog
from sqlalchemy.ext.asyncio import AsyncEngine

from ad_sales.booking.services import metrics
from ad_sales.booking.services.ports import MaintenanceQueries
from ad_sales.platform.config import Settings
from ad_sales.platform.db import transaction
from ad_sales.platform.loops import wait
from ad_sales.platform.queue import Queue

log = structlog.stdlib.get_logger(__name__)


async def collect(
    engine: AsyncEngine, settings: Settings, queries: MaintenanceQueries
) -> None:
    async with transaction(engine, settings) as conn:
        values = await queries.gauges(conn)
        ages = await queries.loop_ages(conn)
    for name, gauge in metrics.DATABASE_GAUGES.items():
        gauge.set(values[name])
    for loop, age in ages.items():
        metrics.loop_age.set(age, {"loop": loop})


async def collect_until(
    stop: asyncio.Event,
    engine: AsyncEngine,
    settings: Settings,
    queries: MaintenanceQueries,
    queue: Queue,
) -> None:
    while not stop.is_set():
        try:
            await collect(engine, settings, queries)
        except Exception:
            log.exception("gauges_failed")
        try:
            metrics.dlq_depth.set(await queue.dlq_depth())
        except Exception as exc:
            log.warning("dlq_depth_unknown", error=type(exc).__name__)
        await wait(stop, settings.metrics_interval_s)
