"""Development data: 5 stations, their breaks, and three API keys.

Runs as the database owner: the app's own role can't write reference data.
"""

from collections.abc import Iterator
from datetime import UTC, date, datetime, time, timedelta
from uuid import UUID, uuid7
from zoneinfo import ZoneInfo

import psycopg
from sqlalchemy.engine import make_url

from ad_sales.booking.api.auth import hash_key
from ad_sales.platform.config import Settings

BROADCAST_DAY_START = time(5)
CAPACITY_SECONDS = 120
MINUTES_BETWEEN_BREAKS = 10

STATIONS = [
    ("WAAA", "America/New_York"),
    ("WBBB", "America/New_York"),
    ("KCCC", "America/Chicago"),
    ("KDDD", "America/Denver"),
    ("KEEE", "America/Los_Angeles"),
]
# First local hour, code, program. Each lasts until the next one starts.
DAYPARTS = [
    (0, "OVERNIGHT", "Overnight Movie"),
    (5, "MORNING", "Morning Show"),
    (9, "DAYTIME", "Daytime Talk"),
    (16, "EARLY_NEWS", "News at 5"),
    (19, "PRIME", "Prime Drama"),
    (23, "LATE_NEWS", "News at 11"),
]
# Code, kind, rank, notice. A higher rank wins.
CLASSES = [
    ("FIXED", "fixed", 40, timedelta(0)),
    ("P1", "with_notice", 30, timedelta(days=14)),
    ("P2", "with_notice", 20, timedelta(days=7)),
    ("IP", "immediate", 10, timedelta(0)),
]
CATEGORIES = ["Auto dealers", "Law firms", "Grocery", "Healthcare", "Furniture"]
ADVERTISERS = 40
# Known on purpose, so only for development: seeding refuses to run in prod.
DEV_KEYS = {
    "dev-ae": ("ae", "dev-ae-key"),
    "dev-traffic": ("traffic", "dev-traffic-key"),
    "dev-agent": ("agent", "dev-agent-key"),
}


def broadcast_date(local: datetime) -> date:
    """A 01:30 airing belongs to the broadcast day that began the day before."""
    before_start = local.time() < BROADCAST_DAY_START
    return local.date() - timedelta(days=1 if before_start else 0)


def daypart_at(local: datetime) -> tuple[str, str]:
    _, code, program = next(d for d in reversed(DAYPARTS) if d[0] <= local.hour)
    return code, program


def break_times(start: datetime, weeks: int) -> Iterator[datetime]:
    """Steps in UTC, so a day with a clock change gets 23 or 25 hours of breaks."""
    step = timedelta(minutes=MINUTES_BETWEEN_BREAKS)
    for i in range(weeks * 7 * 24 * 60 // MINUTES_BETWEEN_BREAKS):
        yield start + i * step


def seed(settings: Settings, *, weeks: int, now: datetime | None = None) -> str:
    if settings.env == "prod":
        raise SystemExit("refusing to seed development keys into prod")
    now = now or datetime.now(UTC)
    start = now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
    url = make_url(settings.database_url.get_secret_value())
    dsn = url.set(drivername="postgresql").render_as_string(hide_password=False)
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute("SET search_path = booking")
        if cur.execute("SELECT EXISTS (SELECT FROM stations)").fetchone() == (True,):
            return "already seeded, nothing to do"
        for call_sign, zone in STATIONS:
            _seed_station(cur, call_sign, zone, start, weeks)
        cur.executemany(
            "INSERT INTO product_categories (name) VALUES (%s)",
            [(name,) for name in CATEGORIES],
        )
        cur.executemany(
            "INSERT INTO advertisers (name) VALUES (%s)",
            [(f"Advertiser {n:02}",) for n in range(1, ADVERTISERS + 1)],
        )
        cur.executemany(
            "INSERT INTO api_clients (name, role, key_hash) VALUES (%s, %s, %s)",
            [(name, role, hash_key(key)) for name, (role, key) in DEV_KEYS.items()],
        )
        row = cur.execute("SELECT count(*) FROM breaks").fetchone()
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("ANALYZE")  # don't let the first queries plan on no statistics
    return f"seeded {row[0] if row else 0} breaks on {len(STATIONS)} stations"


def _seed_station(
    cur: psycopg.Cursor, call_sign: str, zone: str, start: datetime, weeks: int
) -> None:
    station_id = uuid7()
    cur.execute(
        "INSERT INTO stations VALUES (%s, %s, %s, %s)",
        (station_id, call_sign, zone, BROADCAST_DAY_START),
    )
    dayparts: dict[str, UUID] = {code: uuid7() for _, code, _ in DAYPARTS}
    cur.executemany(
        "INSERT INTO dayparts VALUES (%s, %s, %s)",
        [(id_, station_id, code) for code, id_ in dayparts.items()],
    )
    cur.executemany(
        "INSERT INTO classes_of_time (station_id, code, kind, rank, notice)"
        " VALUES (%s, %s, %s, %s, %s)",
        [(station_id, *row) for row in CLASSES],
    )
    tz = ZoneInfo(zone)
    with cur.copy(
        "COPY breaks (id, station_id, daypart_id, program, airs_at, broadcast_date,"
        " capacity_seconds) FROM STDIN"
    ) as copy:
        for airs_at in break_times(start, weeks):
            local = airs_at.astimezone(tz)
            code, program = daypart_at(local)
            copy.write_row((
                uuid7(), station_id, dayparts[code], program, airs_at,
                broadcast_date(local), CAPACITY_SECONDS,
            ))  # fmt: skip
