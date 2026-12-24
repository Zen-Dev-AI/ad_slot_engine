"""Holds: place, confirm, release, expire. And cancelling a spot."""

from collections import Counter
from collections.abc import Sequence
from datetime import datetime, timedelta
from uuid import UUID, uuid7

from ad_sales.booking.domain.entities import Break, Hold, Line, NewSpot
from ad_sales.booking.domain.errors import BookingError, Code
from ad_sales.booking.public import HoldView, PlaceHold, SpotRequest, SpotView
from ad_sales.booking.services import events
from ad_sales.booking.services.ports import Store


async def lock_and_reclaim(
    store: Store, break_ids: Sequence[UUID]
) -> tuple[dict[UUID, Break], datetime]:
    """Lock breaks, refuse aired ones, and give back their expired seconds.

    Every booking starts here. The time is read once, after the locks: a wait
    for a lock can outlast a break's air time or a hold's expiry.
    """
    ids = sorted(set(break_ids))
    breaks = await store.lock_breaks(ids)
    if missing := set(ids) - {b.id for b in breaks}:
        raise BookingError(
            Code.NOT_FOUND, "no such break", break_ids=sorted(map(str, missing))
        )
    now, any_expired = await store.clock(ids)
    if aired := [str(b.id) for b in breaks if b.airs_at <= now]:
        raise BookingError(
            Code.BREAK_AIRED, "the break has already aired", break_ids=aired
        )
    if any_expired:
        await free_expired(store, ids, now)
        breaks = await store.lock_breaks(ids)  # already ours: re-reads the counters
    return {b.id: b for b in breaks}, now


async def free_expired(store: Store, break_ids: Sequence[UUID], now: datetime) -> int:
    """Give back the seconds of expired holds in these, already locked, breaks.

    A hold may span breaks that aren't locked here; a later call frees those.
    Returns the number of spots freed.
    """
    hold_ids = await store.lock_expired_holds(break_ids, now)
    if not hold_ids:
        return 0
    expired = await store.expire_holds(hold_ids)
    freed = await store.expire_spots(hold_ids, break_ids)
    offers = await store.expire_offers(
        [h.id for h in expired if h.purpose == "makegood"]
    )
    # Only for the holds this call expired, so once per hold: a hold over
    # several breaks may be freed in several calls.
    await store.emit(
        *(events.hold_ended(h, "expired") for h in expired),
        *(events.offer_changed(o, "expired") for o in offers),
    )
    return freed


async def sweep(store: Store, limit: int) -> int:
    """One batch of the sweeper. Returns how many breaks it handled."""
    break_ids = await store.lock_breaks_with_expired_holds(limit)
    if break_ids:
        now, _ = await store.clock()
        await free_expired(store, break_ids, now)
    return len(break_ids)


async def lock_line(store: Store, line_id: UUID) -> Line:
    line = await store.lock_line(line_id)
    if line is None:
        raise BookingError(Code.NOT_FOUND, "no such order line")
    return line


def check_inside_line(line: Line, breaks: Sequence[Break]) -> None:
    outside = {
        str(b.id)
        for b in breaks
        if b.daypart_id != line.daypart_id
        or not line.flight_start <= b.broadcast_date <= line.flight_end
    }
    if outside:
        raise BookingError(
            Code.BREAK_OUTSIDE_LINE,
            "the break is outside the line's daypart or flight",
            break_ids=sorted(outside),
        )


async def check_line_allows(store: Store, line: Line, breaks: Sequence[Break]) -> None:
    """The line's daypart, flight and weekly limit. ``breaks``: one per spot."""
    check_inside_line(line, breaks)
    booked = await store.live_spots_per_week(line.id)
    for week, wanted in Counter(b.broadcast_week for b in breaks).items():
        if (already := booked.get(week, 0)) + wanted > line.spots_per_week:
            raise BookingError(
                Code.SPOTS_PER_WEEK_EXCEEDED,
                "the line's weekly number of spots would be exceeded",
                week_of=week.isoformat(),
                booked=already,
                requested=wanted,
                spots_per_week=line.spots_per_week,
            )


async def place_hold(store: Store, command: PlaceHold) -> HoldView:
    line = await lock_line(store, command.order_line_id)
    breaks, now = await lock_and_reclaim(store, [s.break_id for s in command.spots])
    await check_line_allows(store, line, [breaks[s.break_id] for s in command.spots])
    return await hold_spots(
        store,
        line,
        breaks,
        command.spots,
        purpose="sale",
        expires_at=now + timedelta(seconds=command.ttl_seconds),
    )


async def hold_spots(
    store: Store,
    line: Line,
    breaks: dict[UUID, Break],
    spots: Sequence[SpotRequest],
    *,
    purpose: str,
    expires_at: datetime,
) -> HoldView:
    """Take the seconds and write the hold, with line and breaks locked."""
    fitted = await store.add_seconds([(s.break_id, line.length_seconds) for s in spots])
    if full := breaks.keys() - fitted:
        raise BookingError(
            Code.BREAK_FULL,
            "not enough seconds left",
            breaks=[
                {"break_id": str(i), "remaining_seconds": breaks[i].remaining_seconds}
                for i in sorted(full)
            ],
        )
    hold = Hold(
        id=uuid7(),
        order_line_id=line.id,
        purpose=purpose,
        status="active",
        # No hold outlives its first break.
        expires_at=min(expires_at, *(b.airs_at for b in breaks.values())),
    )
    await store.insert_hold(hold)
    new = [
        NewSpot(uuid7(), s.break_id, breaks[s.break_id].airs_at, s.position)
        for s in spots
    ]
    await store.insert_spots(line, new, hold)
    view = await hold_view(store, hold)
    await store.emit(events.hold_placed(view))
    return view


async def confirm_hold(store: Store, hold_id: UUID) -> HoldView:
    check_active(await store.lock_hold(hold_id), purpose="sale")
    # In id order: a preemption may be locking the same spots.
    await store.lock_spots([s.id for s in await store.spots_of_hold(hold_id)])
    # Checked against the database clock, with the hold locked: exact.
    if not await store.confirm_hold(hold_id):
        raise hold_expired()
    view = await read_hold(store, hold_id)
    await store.emit(events.spots_confirmed(view.spots))
    return view


async def release_hold(store: Store, hold_id: UUID) -> HoldView:
    # Breaks before the hold. A hold's set of breaks never changes, so it can
    # be read before anything is locked.
    spots = await store.spots_of_hold(hold_id)
    await store.lock_breaks(sorted({s.break_id for s in spots}))
    hold = check_active(await store.lock_hold(hold_id), purpose="sale")
    now, _ = await store.clock()
    if hold.expires_at <= now:
        raise hold_expired()
    await store.end_hold(hold_id, "released")
    await store.emit(events.hold_ended(hold, "released"))
    return await read_hold(store, hold_id)


async def cancel_spot(store: Store, spot_id: UUID) -> SpotView:
    spot = await store.get_spot(spot_id)
    if spot is None:
        raise BookingError(Code.NOT_FOUND, "no such spot")
    await store.lock_breaks([spot.break_id])
    (spot,) = await store.lock_spots([spot_id])
    now, _ = await store.clock()
    if spot.status != "confirmed":
        raise BookingError(
            Code.INVALID_STATE,
            "only a confirmed spot can be cancelled",
            status=spot.status,
        )
    if spot.airs_at <= now:
        raise BookingError(
            Code.BREAK_AIRED,
            "the break has already aired",
            break_ids=[str(spot.break_id)],
        )
    await store.cancel_spot(spot)
    await store.emit(events.spot_cancelled(spot))
    cancelled = await store.get_spot(spot_id)
    return SpotView.model_validate(cancelled)


def check_active(hold: Hold | None, *, purpose: str) -> Hold:
    if hold is None:
        raise BookingError(Code.NOT_FOUND, "no such hold")
    if hold.status == "expired":
        raise hold_expired()
    if hold.status != "active":
        raise BookingError(
            Code.INVALID_STATE, f"the hold is already {hold.status}", status=hold.status
        )
    if hold.purpose != purpose:
        raise BookingError(
            Code.INVALID_STATE, "accept or reject the makegood offer, not its hold"
        )
    return hold


def hold_expired() -> BookingError:
    return BookingError(Code.HOLD_EXPIRED, "the hold has expired")


async def read_hold(store: Store, hold_id: UUID) -> HoldView:
    hold = await store.get_hold(hold_id)
    if hold is None:
        raise BookingError(Code.NOT_FOUND, "no such hold")
    return await hold_view(store, hold)


async def hold_view(store: Store, hold: Hold) -> HoldView:
    spots = await store.spots_of_hold(hold.id)
    return HoldView(
        id=hold.id,
        order_line_id=hold.order_line_id,
        purpose=hold.purpose,
        status=hold.status,
        expires_at=hold.expires_at,
        spots=[SpotView.model_validate(s) for s in spots],
    )
