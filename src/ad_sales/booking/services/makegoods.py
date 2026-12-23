"""Makegoods: a held replacement for a bumped spot, to accept or reject."""

from datetime import timedelta
from uuid import UUID, uuid7

from ad_sales.booking.domain.entities import Offer
from ad_sales.booking.domain.errors import BookingError, Code
from ad_sales.booking.public import CreateOffer, HoldView, OfferView, SpotRequest
from ad_sales.booking.services import events
from ad_sales.booking.services.holds import (
    check_active,
    check_inside_line,
    hold_expired,
    hold_spots,
    hold_view,
    lock_and_reclaim,
    lock_line,
)
from ad_sales.booking.services.ports import Store


async def create_offer(store: Store, spot_id: UUID, command: CreateOffer) -> OfferView:
    """Hold ``command.break_id`` as the replacement for a preempted spot."""
    spot = await store.get_spot(spot_id)
    if spot is None:
        raise BookingError(Code.NOT_FOUND, "no such spot")
    line = await lock_line(store, spot.order_line_id)
    breaks, now = await lock_and_reclaim(store, [command.break_id])
    check_inside_line(line, list(breaks.values()))
    (spot,) = await store.lock_spots([spot_id])
    if spot.status != "preempted":
        raise BookingError(
            Code.INVALID_STATE,
            "only a preempted spot gets a makegood",
            status=spot.status,
        )
    if await store.has_open_offer(spot_id):
        raise BookingError(Code.OFFER_EXISTS, "the spot already has an open offer")
    hold = await hold_spots(
        store,
        line,
        breaks,
        [SpotRequest(break_id=command.break_id)],
        purpose="makegood",
        expires_at=now + timedelta(seconds=command.ttl_seconds),
    )
    offer = Offer(uuid7(), spot_id, hold.id, "offered")
    await store.insert_offer(offer)
    await store.emit(events.offer_changed(offer, "offered"))
    return _view(offer, hold)


async def accept_offer(store: Store, offer_id: UUID) -> OfferView:
    offer = await _get(store, offer_id)
    check_active(await store.lock_hold(offer.hold_id), purpose="makegood")
    replacement = await store.spots_of_hold(offer.hold_id)
    await store.lock_spots([offer.preempted_spot_id, *(s.id for s in replacement)])
    # Refuses a late accept, by the database clock.
    if not await store.confirm_hold(offer.hold_id):
        raise hold_expired()
    await store.close_offer(offer_id, "accepted")
    await store.mark_made_good(offer.preempted_spot_id)
    await store.emit(
        events.spots_confirmed(replacement), events.offer_changed(offer, "accepted")
    )
    return await read_offer(store, offer_id)


async def reject_offer(store: Store, offer_id: UUID) -> OfferView:
    offer = await _get(store, offer_id)
    replacement = await store.spots_of_hold(offer.hold_id)
    await store.lock_breaks(sorted(s.break_id for s in replacement))
    hold = check_active(await store.lock_hold(offer.hold_id), purpose="makegood")
    now, _ = await store.clock()
    if hold.expires_at <= now:
        raise hold_expired()
    await store.end_hold(hold.id, "released")
    await store.close_offer(offer_id, "rejected")
    await store.emit(
        events.hold_ended(hold, "released"), events.offer_changed(offer, "rejected")
    )
    return await read_offer(store, offer_id)


async def read_offer(store: Store, offer_id: UUID) -> OfferView:
    offer = await _get(store, offer_id)
    hold = await store.get_hold(offer.hold_id)
    assert hold is not None
    return _view(offer, await hold_view(store, hold))


async def _get(store: Store, offer_id: UUID) -> Offer:
    offer = await store.get_offer(offer_id)
    if offer is None:
        raise BookingError(Code.NOT_FOUND, "no such makegood offer")
    return offer


def _view(offer: Offer, hold: HoldView) -> OfferView:
    return OfferView(
        id=offer.id,
        preempted_spot_id=offer.preempted_spot_id,
        status=offer.status,
        hold=hold,
    )
