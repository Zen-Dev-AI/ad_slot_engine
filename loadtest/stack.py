"""The load-test stack: start it, give it data, look inside."""

import json
import subprocess
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, LiteralString, cast
from uuid import UUID

import psycopg

from ad_sales.entrypoints import seeding
from ad_sales.platform.config import Settings

HERE = Path(__file__).parent
ROOT = HERE.parent
DATA = HERE / ".data"
RESULTS = HERE / "results"
DSN = "postgresql://ads:ads@127.0.0.1:5436/ads"
API = "http://127.0.0.1:8011"
PACKAGE = "/app/.venv/lib/python3.14/site-packages/ad_sales"


def code_version() -> str:
    """The commit that is being measured, marked when the code differs from it."""
    git = ["git", "-C", str(ROOT)]
    commit = subprocess.check_output([*git, "rev-parse", "--short", "HEAD"], text=True)
    code = ["src", "migrations", "loadtest", "docker", "compose.yaml", "uv.lock"]
    changed = subprocess.run(
        [*git, "diff", "--quiet", "HEAD", "--", *code], check=False
    )
    return commit.strip() + ("-dirty" if changed.returncode else "")


def compose(*args: str, extra: Path | None = None) -> None:
    files = [ROOT / "compose.yaml", HERE / "compose.yaml", *([extra] if extra else [])]
    command = ["docker", "compose", "--project-directory", str(ROOT)]
    command += [part for f in files for part in ("-f", str(f))]
    subprocess.run([*command, "--profile", "app", *args], check=True, cwd=ROOT)


def up() -> None:
    compose("up", "-d", "--build", "--wait", "--quiet-pull")
    url = DSN.replace("postgresql", "postgresql+psycopg")
    print(seeding.seed(Settings.model_validate({"database_url": url}), weeks=52))


def down() -> None:
    compose("down", "--volumes")


def restart_api(patched: tuple[str, str, str] | None = None) -> None:
    """Run the API again, with one piece of its code replaced for a drill."""
    if patched is None:
        compose("up", "-d", "--wait", "api")
        return
    module, old, new = patched
    source = (ROOT / "src/ad_sales" / module).read_text(encoding="utf-8")
    assert source.count(old) == 1, f"the drill no longer matches {module}"
    DATA.mkdir(exist_ok=True)
    copy = DATA / "patched.py"
    copy.write_text(source.replace(old, new), encoding="utf-8", newline="\n")
    override = DATA / "patched.yaml"
    mount = f"{copy.as_posix()}:{PACKAGE}/{module}:ro"
    services = {"services": {"api": {"volumes": [mount]}}}
    override.write_text(json.dumps(services), encoding="utf-8")
    compose("up", "-d", "--wait", "api", extra=override)


class Database:
    def __init__(self) -> None:
        self.conn = psycopg.connect(DSN, autocommit=True)
        self.conn.execute("SET search_path = booking, public")

    def rows(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
        cursor = self.conn.execute(cast("LiteralString", sql), params)
        return cursor.fetchall() if cursor.description else []

    def value(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        return self.rows(sql, params)[0][0]

    def lines(
        self, daypart: UUID, count: int, *, rivals: int = 1, cls: str = "IP"
    ) -> list[str]:
        """New order lines. ``rivals`` advertisers share each product category."""
        rate = 20_000 if cls == "FIXED" else 10_000
        name = f"load-{time.time_ns()}-"
        return [
            str(row[0])
            for row in self.rows(
                """
                WITH a AS (INSERT INTO advertisers (name)
                    SELECT %(name)s || i FROM generate_series(0, %(n)s - 1) i
                    RETURNING id, name),
                c AS (INSERT INTO product_categories (name)
                    SELECT %(name)s || i FROM generate_series(0, %(n)s - 1, %(r)s) i
                    RETURNING id, name),
                o AS (INSERT INTO orders (advertiser_id, product_category_id)
                    SELECT a.id, c.id FROM a JOIN c ON c.name = %(name)s ||
                        (split_part(a.name, '-', 3)::int / %(r)s * %(r)s)
                    RETURNING id)
                INSERT INTO order_lines (order_id, daypart_id, class_id, flight,
                    length_seconds, spots_per_week, rate_cents)
                SELECT o.id, d.id, k.id, '[2020-01-01,2100-01-01)', 30, 1000, %(rate)s
                FROM o, dayparts d JOIN classes_of_time k
                    ON k.station_id = d.station_id AND k.code = %(cls)s
                WHERE d.id = %(daypart)s RETURNING id
                """,
                {
                    "name": name,
                    "n": count,
                    "r": rivals,
                    "rate": rate,
                    "cls": cls,
                    "daypart": daypart,
                },
            )
        ]

    def empty_breaks(self, count: int) -> tuple[UUID, list[str]]:
        """A daypart, and that many of its breaks nobody has booked yet."""
        daypart = self.value(
            """
            SELECT daypart_id FROM breaks
            WHERE booked_seconds = 0 AND airs_at > now() + interval '15 days'
              AND NOT EXISTS (SELECT FROM spots s WHERE s.break_id = breaks.id)
            GROUP BY daypart_id ORDER BY count(*) DESC LIMIT 1
            """
        )
        rows = self.rows(
            """
            SELECT id FROM breaks b
            WHERE daypart_id = %(d)s AND airs_at > now() + interval '15 days'
              AND booked_seconds = 0
              AND NOT EXISTS (SELECT FROM spots s WHERE s.break_id = b.id)
            ORDER BY airs_at LIMIT %(n)s
            """,
            {"d": daypart, "n": count},
        )
        assert len(rows) == count, "not enough empty breaks: start a new stack"
        return daypart, [str(r[0]) for r in rows]

    def verify(self, *, wait_s: float = 60) -> dict[str, int]:
        """The rules in verify.sql, once the queue has had time to drain."""
        sql = (HERE / "verify.sql").read_text(encoding="utf-8")
        deadline = time.monotonic() + wait_s
        while True:
            found = dict(self.rows(sql))
            if not any(found.values()) or time.monotonic() > deadline:
                return found
            time.sleep(2)

    def event_delays(self, since: datetime) -> dict[str, float]:
        row = self.rows(
            """
            SELECT count(*), percentile_cont(ARRAY[0.5, 0.99, 1]) WITHIN GROUP (
                ORDER BY extract(epoch FROM published_at - created_at))
            FROM outbox WHERE created_at >= %(since)s
            """,
            {"since": since},
        )[0]
        p50, p99, longest = row[1] or (0, 0, 0)
        return {
            "events": row[0],
            "p50_s": round(float(p50), 3),
            "p99_s": round(float(p99), 3),
            "max_s": round(float(longest), 3),
        }


def four_week_ranges() -> list[list[str]]:
    now = datetime.now(UTC).replace(microsecond=0)
    starts = [now + timedelta(days=15 + 7 * week) for week in range(40)]
    text = "%Y-%m-%dT%H:%M:%SZ"
    return [[s.strftime(text), (s + timedelta(weeks=4)).strftime(text)] for s in starts]
