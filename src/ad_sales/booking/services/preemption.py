"""Preempting: book over cheaper spots, confirmed at once."""

from uuid import uuid7

from ad_sales.booking.domain.entities import NewSpot, Spot
from ad_sales.booking.domain.preemption import choose_victims
from ad_sales.booking.public import Preempt, PreemptionView, SpotView
from ad_sales.booking.services import events
from ad_sales.booking.services.holds import (
    check_line_allows,
    lock_and_reclaim,
    lock_line,
)
from ad_sales.booking.services.ports import Store


async def preempt(store: Store, command: Preempt) -> PreemptionView:
    """One confirmed spot in every named break, or nothing changes.

    There is never a held spot: if it expired, a paid booking would have been
    bumped for free.
    """
    line = await lock_line(store, command.order_line_id)
    breaks, now = await lock_and_reclaim(store, command.break_ids)
    ordered = sorted(breaks.values(), key=lambda b: b.id)
    await check_line_allows(store, line, ordered)

    live = await store.lock_live_spots([b.id for b in ordered])
    victims: list[Spot] = []
    needs = []
    for break_ in ordered:
        here = [s for s in live if s.break_id == break_.id]
        bumped = choose_victims(break_, here, line, now)
        victims += bumped
        freed = sum(s.length_seconds for s in bumped)
        needs.append((break_.id, line.length_seconds - freed))

    new = [NewSpot(uuid7(), b.id, b.airs_at) for b in ordered]
    await store.replace_spots(line, new, [v.id for v in victims], now)
    fitted = await store.add_seconds(needs)
    # The breaks are locked and the victims leave enough room, so they all fit.
    assert fitted == breaks.keys()

    spots = await store.get_spots([n.id for n in new])
    preempted = await store.get_spots([v.id for v in victims])
    await store.emit(
        events.spots_confirmed(spots), *(events.spot_preempted(v) for v in preempted)
    )
    return PreemptionView(
        spots=[SpotView.model_validate(s) for s in spots],
        preempted=[SpotView.model_validate(s) for s in preempted],
    )
