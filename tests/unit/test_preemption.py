"""Who may bump whom, as a table."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid7

import pytest

from ad_sales.booking.domain.entities import Break, Line, Spot
from ad_sales.booking.domain.errors import BookingError
from ad_sales.booking.domain.preemption import cannot_bump, choose_victims

NOW = datetime(2027, 1, 4, 12, tzinfo=UTC)
CARS, LAW, FOOD = uuid7(), uuid7(), uuid7()
US = uuid7()
NOTICE = timedelta(days=14)


def new_line(category: UUID = CARS, *, rank: int = 20, rate: int = 100) -> Line:
    return Line(
        id=uuid7(),
        daypart_id=uuid7(),
        flight_start=NOW.date(),
        flight_end=NOW.date(),
        length_seconds=30,
        spots_per_week=9,
        rate_cents=rate,
        advertiser_id=US,
        product_category_id=category,
        class_rank=rank,
        class_kind="with_notice",
        notice=NOTICE,
    )


def new_spot(
    category: UUID = LAW,
    *,
    rank: int = 10,
    rate: int = 100,
    kind: str = "immediate",
    status: str = "confirmed",
    minute: int = 0,
    airs_in: timedelta = timedelta(days=30),
) -> Spot:
    return Spot(
        id=uuid7(),
        order_line_id=uuid7(),
        break_id=uuid7(),
        hold_id=None,
        status=status,
        position="any",
        length_seconds=30,
        airs_at=NOW + airs_in,
        created_at=NOW + timedelta(minutes=minute),
        advertiser_id=uuid7(),
        product_category_id=category,
        rate_cents=rate,
        class_rank=rank,
        class_kind=kind,
        notice=NOTICE if kind == "with_notice" else timedelta(0),
        preempted_by_spot_id=None,
    )


def new_break(capacity: int, spots: list[Spot]) -> Break:
    booked = sum(s.length_seconds for s in spots)
    day = NOW.date()
    return Break(uuid7(), uuid7(), NOW + timedelta(days=30), day, capacity, booked)


@pytest.mark.parametrize(
    ("spot", "reason"),
    [
        (new_spot(rank=10, rate=900), None),
        (new_spot(rank=20, rate=99), None),
        (new_spot(rank=20, rate=100), "class_or_rate_not_lower"),
        (new_spot(rank=30, rate=1), "class_or_rate_not_lower"),
        (new_spot(status="held"), "held"),
        (new_spot(kind="fixed"), "fixed"),
        (new_spot(kind="with_notice", airs_in=NOTICE), None),
        (
            new_spot(kind="with_notice", airs_in=NOTICE - timedelta(seconds=1)),
            "inside_notice",
        ),
    ],
)
def test_who_can_be_bumped(spot: Spot, reason: str | None) -> None:
    assert cannot_bump(spot, new_line(rank=20, rate=100), NOW) == reason


def test_lowest_class_then_rate_then_most_recent_goes_first() -> None:
    high_class = new_spot(rank=15, rate=1)
    high_rate = new_spot(rate=200)
    older = new_spot(minute=1)
    newer = new_spot(minute=2)
    live = [high_class, older, high_rate, newer]
    chosen = []
    while live:
        # One spot has to go each time.
        (victim,) = choose_victims(
            new_break(len(live) * 30, live), live, new_line(), NOW
        )
        chosen.append(victim)
        live = [s for s in live if s is not victim]
    assert chosen == [newer, older, high_rate, high_class]


def test_room_in_the_break_bumps_nobody() -> None:
    live = [new_spot()]
    assert choose_victims(new_break(60, live), live, new_line(), NOW) == []


@pytest.mark.parametrize("capacity", [60, 300])
def test_every_competitor_goes_even_with_room(capacity: int) -> None:
    pair = [new_spot(CARS), new_spot(CARS)]
    live = [*pair, new_spot(LAW)]
    line = new_line()
    victims = choose_victims(new_break(capacity + 30, live), live, line, NOW)
    assert victims == pair


def test_our_own_spot_is_not_a_competitor() -> None:
    ours = replace(new_spot(CARS), advertiser_id=US)
    assert choose_victims(new_break(120, [ours]), [ours], new_line(), NOW) == []


def test_one_competitor_who_cannot_go_refuses_it_all() -> None:
    stays = new_spot(CARS, kind="fixed")
    live = [new_spot(CARS), stays]
    with pytest.raises(BookingError) as refused:
        choose_victims(new_break(300, live), live, new_line(), NOW)
    assert refused.value.code == "preemption_not_possible"
    assert refused.value.details["blocked_by"] == [
        {"spot_id": str(stays.id), "reason": "fixed"}
    ]


def test_too_little_to_win_refuses() -> None:
    live = [new_spot(FOOD, status="held"), new_spot(rank=40)]
    with pytest.raises(BookingError) as refused:
        choose_victims(new_break(60, live), live, new_line(), NOW)
    reasons = {b["reason"] for b in refused.value.details["blocked_by"]}
    assert reasons == {"held", "class_or_rate_not_lower"}
