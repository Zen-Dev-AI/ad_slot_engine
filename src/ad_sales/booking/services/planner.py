"""Proposes a makegood for a bumped spot, without a person."""

from uuid import UUID

from ad_sales.booking.domain.errors import BookingError
from ad_sales.booking.public import CreateOffer, OfferView
from ad_sales.booking.services.makegoods import create_offer
from ad_sales.booking.services.ports import Store

CANDIDATES = 5


async def propose(store: Store, spot_id: UUID) -> OfferView | None:
    """Offer the first break that works. None leaves the spot on the backlog.

    Reads the spot again instead of trusting the event: it may be late, and
    somebody may have made an offer by hand meanwhile.
    """
    spot = await store.get_spot(spot_id)
    if spot is None or spot.status != "preempted" or await store.had_offer(spot_id):
        return None
    for break_id in await store.makegood_candidates(spot_id, CANDIDATES):
        try:
            # A refused try rolls back to here, which also frees its locks. So
            # only one break is locked at a time, and any order is safe.
            async with store.savepoint():
                return await create_offer(
                    store, spot_id, CreateOffer(break_id=break_id)
                )
        except BookingError:
            continue  # it filled up, or a competitor came in, since the read
    return None
