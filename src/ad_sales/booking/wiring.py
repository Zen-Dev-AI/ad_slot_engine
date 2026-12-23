"""Builds the booking module from its parts."""

import asyncio

from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncEngine

from ad_sales.booking.adapters import queries
from ad_sales.booking.adapters.maintenance import PgMaintenance
from ad_sales.booking.adapters.store import PgUnitOfWork
from ad_sales.booking.api import errors
from ad_sales.booking.api.routes import router
from ad_sales.booking.loops import BookingLoops
from ad_sales.booking.loops.gauges import collect_until
from ad_sales.booking.services.booking import Booking
from ad_sales.platform.config import Settings
from ad_sales.platform.loops import LockSession, run_loop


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
    """Every periodic loop, until ``stop``. Each finishes its current batch."""
    maintenance = PgMaintenance()
    loops = BookingLoops(
        engine, settings, PgUnitOfWork(engine, settings), maintenance
    ).all()
    locks = LockSession(settings)
    try:
        async with asyncio.TaskGroup() as tasks:
            for loop in loops:
                tasks.create_task(run_loop(loop, locks, engine, stop))
            tasks.create_task(collect_until(stop, engine, settings, maintenance))
    finally:
        await locks.close()
