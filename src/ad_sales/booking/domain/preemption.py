"""Who may bump whom. Pure decisions, on rows that are already locked."""

from collections.abc import Sequence
from datetime import datetime
from uuid import UUID

from ad_sales.booking.domain.entities import Break, Line, Spot
from ad_sales.booking.domain.errors import BookingError, Code


def cannot_bump(spot: Spot, line: Line, now: datetime) -> str | None:
    """Why ``line`` can't bump ``spot``, or None if it can."""
    if spot.status != "confirmed":
        return "held"
    if spot.class_kind == "fixed":
        return "fixed"
    if (spot.class_rank, spot.rate_cents) >= (line.class_rank, line.rate_cents):
        return "class_or_rate_not_lower"
    if spot.class_kind == "with_notice" and now > spot.airs_at - spot.notice:
        return "inside_notice"
    return None


def choose_victims(
    break_: Break, live: Sequence[Spot], line: Line, now: datetime
) -> list[Spot]:
    """The spots ``line`` has to bump to get one spot into ``break_``.

    First every competitor, even when there is room: they can't share a break.
    Then the cheapest spots, until the new one fits.
    """
    competitors = [
        s
        for s in live
        if s.product_category_id == line.product_category_id
        and s.advertiser_id != line.advertiser_id
    ]
    blockers = {s.id: why for s in competitors if (why := cannot_bump(s, line, now))}
    if blockers:
        raise _not_possible(break_, "a competitor can't be bumped", blockers)

    victims = competitors
    missing = line.length_seconds - break_.remaining_seconds
    missing -= sum(s.length_seconds for s in victims)
    others = [s for s in live if s not in competitors]
    # Lowest class, then lowest rate, then the most recently booked.
    by_recency = sorted(others, key=lambda s: (s.created_at, s.id), reverse=True)
    for spot in sorted(by_recency, key=lambda s: (s.class_rank, s.rate_cents)):
        if missing <= 0:
            break
        if cannot_bump(spot, line, now) is None:
            victims.append(spot)
            missing -= spot.length_seconds
    if missing > 0:
        blockers = {s.id: why for s in others if (why := cannot_bump(s, line, now))}
        raise _not_possible(break_, "not enough seconds can be won", blockers)
    return victims


def _not_possible(
    break_: Break, message: str, blockers: dict[UUID, str]
) -> BookingError:
    return BookingError(
        Code.PREEMPTION_NOT_POSSIBLE,
        message,
        break_id=str(break_.id),
        blocked_by=[{"spot_id": str(i), "reason": r} for i, r in blockers.items()],
    )
