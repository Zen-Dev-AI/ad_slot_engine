"""Builds the events of ``booking.public``. The store writes them to the outbox."""

from collections.abc import Sequence

from ad_sales.booking.domain.entities import Hold, Offer, Spot
from ad_sales.booking.public import (
    EventData,
    HoldEnded,
    HoldPlaced,
    HoldView,
    OfferChanged,
    SpotCancelled,
    SpotPreempted,
    SpotRef,
    SpotsConfirmed,
    SpotView,
)

type NewEvent = tuple[str, EventData]


def _refs(spots: Sequence[Spot | SpotView]) -> list[SpotRef]:
    return [SpotRef(spot_id=s.id, break_id=s.break_id) for s in spots]


def hold_placed(hold: HoldView) -> NewEvent:
    return "booking.hold.placed.v1", HoldPlaced(
        hold_id=hold.id,
        order_line_id=hold.order_line_id,
        purpose=hold.purpose,
        expires_at=hold.expires_at,
        spots=_refs(hold.spots),
    )


def hold_ended(hold: Hold | HoldView, how: str) -> NewEvent:
    return f"booking.hold.{how}.v1", HoldEnded(
        hold_id=hold.id, order_line_id=hold.order_line_id, purpose=hold.purpose
    )


def spots_confirmed(spots: Sequence[Spot | SpotView]) -> NewEvent:
    return "booking.spots.confirmed.v1", SpotsConfirmed(
        order_line_id=spots[0].order_line_id,
        hold_id=spots[0].hold_id,
        spots=_refs(spots),
    )


def spot_preempted(spot: Spot) -> NewEvent:
    assert spot.preempted_by_spot_id is not None
    return "booking.spot.preempted.v1", SpotPreempted(
        spot_id=spot.id,
        break_id=spot.break_id,
        order_line_id=spot.order_line_id,
        preempted_by_spot_id=spot.preempted_by_spot_id,
    )


def spot_cancelled(spot: Spot) -> NewEvent:
    return "booking.spot.cancelled.v1", SpotCancelled(
        spot_id=spot.id, break_id=spot.break_id, order_line_id=spot.order_line_id
    )


def offer_changed(offer: Offer, how: str) -> NewEvent:
    return f"booking.makegood.{how}.v1", OfferChanged(
        offer_id=offer.id,
        preempted_spot_id=offer.preempted_spot_id,
        hold_id=offer.hold_id,
    )
