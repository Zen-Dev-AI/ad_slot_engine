"""Periodic loops."""

import structlog
from sqlalchemy.ext.asyncio import AsyncEngine

from ad_sales.booking.services import holds, metrics
from ad_sales.booking.services.ports import MaintenanceQueries, UnitOfWork
from ad_sales.platform.config import Settings
from ad_sales.platform.db import transaction
from ad_sales.platform.loops import Loop
from ad_sales.platform.outbox import OutboxRelay

log = structlog.stdlib.get_logger(__name__)

SWEEP_BATCH = 500


class BookingLoops:
    def __init__(
        self,
        engine: AsyncEngine,
        settings: Settings,
        uow: UnitOfWork,
        queries: MaintenanceQueries,
        relay: OutboxRelay,
    ) -> None:
        self.engine = engine
        self.settings = settings
        self.uow = uow
        self.queries = queries
        self.relay = relay

    def all(self) -> list[Loop]:
        s = self.settings
        return [
            Loop("hold_sweeper", s.hold_sweeper_interval_s, 10, self.sweep_holds),
            Loop(
                "invariant_check",
                s.invariant_check_interval_s,
                30,
                self.check_invariants,
            ),
            Loop("outbox_relay", s.outbox_relay_interval_s, 10, self.relay.run_batch),
            Loop("purge", s.purge_interval_s, 300, self.purge),
        ]

    async def sweep_holds(self) -> bool:
        async with self.uow.begin(actor="hold_sweeper", reason="hold expired") as store:
            handled = await holds.sweep(store, SWEEP_BATCH)
        if handled:
            log.info("holds_swept", breaks=handled)
        return handled == SWEEP_BATCH

    async def check_invariants(self) -> bool:
        async with transaction(self.engine, self.settings) as conn:
            found = await self.queries.check_invariants(conn)
        metrics.capacity_violations.set(found["capacity"])
        metrics.counter_drift.set(found["drift"])
        metrics.separation_violations.set(found["separation"])
        if any(found.values()):
            log.error("invariant_violated", **found)
        return False

    async def purge(self) -> bool:
        async with transaction(self.engine, self.settings) as conn:
            return await self.queries.purge(conn)
