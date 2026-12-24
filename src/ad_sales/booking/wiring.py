"""Builds the booking module from its parts."""

import asyncio

from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncEngine

from ad_sales.booking.adapters import queries
from ad_sales.booking.adapters.maintenance import PgMaintenance
from ad_sales.booking.adapters.store import PgUnitOfWork
from ad_sales.booking.api import errors
from ad_sales.booking.api.routes import router
from ad_sales.booking.consumers import MakegoodPlanner
from ad_sales.booking.loops import BookingLoops
from ad_sales.booking.loops.gauges import collect_until
from ad_sales.booking.services.booking import Booking
from ad_sales.platform.config import Settings
from ad_sales.platform.consumer import Consumer, run_consumer
from ad_sales.platform.loops import LockSession, run_loop
from ad_sales.platform.outbox import OutboxRelay
from ad_sales.platform.queue import SqsPublisher, SqsQueue, SqsQueues, sqs_client


def install_api(app: FastAPI) -> None:
    """Routes and error handlers. ``connect_api`` adds the database at startup."""
    errors.install(app)
    app.include_router(router)


def connect_api(app: FastAPI, engine: AsyncEngine, settings: Settings) -> None:
    app.state.booking = Booking(PgUnitOfWork(engine, settings))
    app.state.queries = queries
    app.state.api_clients = {}


async def run_worker(
    engine: AsyncEngine, settings: Settings, stop: asyncio.Event
) -> None:
    """Loops and consumer, until ``stop``. Each finishes its current batch."""
    maintenance = PgMaintenance(settings)
    uow = PgUnitOfWork(engine, settings)
    planner = MakegoodPlanner(uow)
    locks = LockSession(settings)
    try:
        async with sqs_client(settings) as client, asyncio.TaskGroup() as tasks:
            queues = SqsQueues(client)
            queue = SqsQueue(queues, settings.queue_name, settings)
            publisher = SqsPublisher(queues, {planner.event_type: queue.name})
            relay = OutboxRelay(engine, settings, publisher)
            loops = BookingLoops(engine, settings, uow, maintenance, relay).all()
            consumer = Consumer(
                planner.name, queue, planner.handle, settings.consumer_time_limit_s
            )
            tasks.create_task(run_consumer(consumer, stop))
            for loop in loops:
                tasks.create_task(run_loop(loop, locks, engine, stop))
            tasks.create_task(collect_until(stop, engine, settings, maintenance, queue))
    finally:
        await locks.close()
