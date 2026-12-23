from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

import pytest

from ad_sales.entrypoints.seeding import break_times, broadcast_date, daypart_at

NEW_YORK = ZoneInfo("America/New_York")


@pytest.mark.parametrize(
    ("local", "expected"),
    [
        (datetime(2026, 7, 10, 1, 30, tzinfo=NEW_YORK), date(2026, 7, 9)),
        (datetime(2026, 7, 10, 4, 59, tzinfo=NEW_YORK), date(2026, 7, 9)),
        (datetime(2026, 7, 10, 5, 0, tzinfo=NEW_YORK), date(2026, 7, 10)),
        (datetime(2026, 7, 10, 23, 59, tzinfo=NEW_YORK), date(2026, 7, 10)),
    ],
)
def test_a_broadcast_day_starts_at_five(local: datetime, expected: date) -> None:
    assert broadcast_date(local) == expected


def test_a_day_with_a_clock_change_has_23_or_25_hours_of_breaks() -> None:
    def breaks_on(day: date, start: datetime) -> int:
        times = [t.astimezone(NEW_YORK) for t in break_times(start, weeks=1)]
        return sum(broadcast_date(t) == day for t in times)

    # Clocks change at 02:00, which belongs to the broadcast day before.
    assert breaks_on(date(2026, 3, 7), datetime(2026, 3, 5, tzinfo=UTC)) == 23 * 6
    assert breaks_on(date(2026, 10, 31), datetime(2026, 10, 29, tzinfo=UTC)) == 25 * 6


def test_dayparts_follow_the_local_hour() -> None:
    assert daypart_at(datetime(2026, 7, 10, 4, tzinfo=NEW_YORK))[0] == "OVERNIGHT"
    assert daypart_at(datetime(2026, 7, 10, 23, tzinfo=NEW_YORK))[0] == "LATE_NEWS"
