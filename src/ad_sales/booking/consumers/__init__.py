"""Handlers for events from the queue."""

from typing import Any

import structlog

from ad_sales.booking.public import CloudEvent, SpotPreempted
from ad_sales.booking.services import planner
from ad_sales.booking.services.ports import UnitOfWork
from ad_sales.platform.db import retry_deadlocks

log = structlog.stdlib.get_logger(__name__)


class MakegoodPlanner:
    name = "makegood_planner"
    event_type = "booking.spot.preempted.v1"

    def __init__(self, uow: UnitOfWork) -> None:
        self.uow = uow

    async def handle(self, body: dict[str, Any]) -> None:
        event = CloudEvent[SpotPreempted].model_validate(body)

        async def attempt() -> None:
            async with self.uow.begin(
                actor=self.name, reason="makegood proposed"
            ) as store:
                # The inbox row and the offer commit together, or neither does.
                if not await store.first_receipt(self.name, event.id):
                    log.info("duplicate_message", event_id=str(event.id))
                    return
                offer = await planner.propose(store, event.data.spot_id)
            log.info(
                "makegood_planned",
                spot_id=str(event.data.spot_id),
                offer_id=str(offer.id) if offer else None,
            )

        await retry_deadlocks(attempt)
