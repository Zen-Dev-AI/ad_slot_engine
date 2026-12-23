"""The worker process. ``ads worker`` runs it.

On a stop signal it finishes the batches in progress and exits cleanly.
"""

import asyncio
import signal

import structlog

from ad_sales.booking import wiring
from ad_sales.platform.aio import new_event_loop
from ad_sales.platform.config import Settings, get_settings
from ad_sales.platform.db import create_engine
from ad_sales.platform.logs import configure_logging
from ad_sales.platform.loops import wait
from ad_sales.platform.telemetry import Telemetry

SERVICE_NAME = "ads-worker"
WAKE_INTERVAL_S = 0.5

log = structlog.stdlib.get_logger(__name__)


def stop_on_signals(stop: asyncio.Event) -> None:
    """Set ``stop`` on Ctrl+C or a container stop, instead of dying mid-work."""

    def handle(signum: int, _: object) -> None:
        log.info("stop_requested", signal=signal.Signals(signum).name)
        stop.set()

    # signal.signal rather than loop.add_signal_handler, which Windows lacks.
    # Python runs the handler in the main thread, between two steps of the loop.
    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, handle)


async def _stay_awake(stop: asyncio.Event) -> None:
    """A blocked selector doesn't notice signals on Windows, so wake it up."""
    while not stop.is_set():
        await wait(stop, WAKE_INTERVAL_S)


async def run(settings: Settings, telemetry: Telemetry, stop: asyncio.Event) -> None:
    engine = create_engine(
        settings, service_name=SERVICE_NAME, pool_size=settings.worker_pool_size
    )
    telemetry.instrument_engine(engine)
    log.info("worker_started")
    try:
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(_stay_awake(stop))
            tasks.create_task(wiring.run_worker(engine, settings, stop))
    finally:
        await engine.dispose()
    log.info("worker_stopped")


def main(settings: Settings | None = None) -> None:
    settings = settings or get_settings()
    telemetry = Telemetry(settings, service_name=SERVICE_NAME)
    configure_logging(
        level=settings.log_level,
        json=settings.log_json,
        extra_handlers=telemetry.log_handlers,
    )

    async def supervise() -> None:
        stop = asyncio.Event()
        stop_on_signals(stop)
        await run(settings, telemetry, stop)

    try:
        with asyncio.Runner(loop_factory=new_event_loop) as runner:
            runner.run(supervise())
    finally:
        telemetry.shutdown()
