"""Break the app on purpose, under load, and record what happens.

    just drill guard        the capacity guard is removed from the code
    just drill deadlock     breaks are locked in another order per request
    just drill storm        10,000 holds expire at the same moment
    just drill migration    ALTER TABLE on breaks behind a long report

Each result goes to loadtest/results/drill-*.json; docs/postmortems/ explains them.
"""

import argparse
import asyncio
import base64
import json
import threading
import time
import urllib.request
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from itertools import count
from typing import Any
from uuid import uuid4

import httpx
import psycopg

from loadtest import run
from loadtest.stack import API, DATA, DSN, RESULTS, Database, code_version, restart_api

GRAFANA = "http://127.0.0.1:3011"


def k6(name: str, db: Database, **env: str) -> dict[str, Any]:
    metrics = run.k6(name, run.SCENARIOS[name](db), DATA / "summary.json", **env)
    run.show(metrics)
    return metrics


def firing() -> list[str]:
    """Names of the alerts that are firing in Grafana now."""
    login = base64.b64encode(b"admin:admin").decode()
    request = urllib.request.Request(
        f"{GRAFANA}/api/prometheus/grafana/api/v1/rules",
        headers={"Authorization": f"Basic {login}"},
    )
    with urllib.request.urlopen(request, timeout=5) as response:
        groups = json.load(response)["data"]["groups"]
    return [r["name"] for g in groups for r in g["rules"] if r["state"] == "firing"]


def alerts_after(seconds: float) -> list[str]:
    """Every alert that fires within ``seconds``: metrics arrive every 10 s."""
    seen: set[str] = set()
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        seen |= set(firing())
        time.sleep(3)
    return sorted(seen)


class Prober:
    """One hold every 100 ms on its own break, to see second by second."""

    def __init__(self, lines: list[str], breaks: list[str]) -> None:
        self.lines, self.breaks = lines, breaks
        self.seen: list[tuple[float, float, str]] = []
        self.start = time.monotonic()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=lambda: asyncio.run(self._run()))

    def __enter__(self) -> Prober:
        self._thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        self._stop.set()
        self._thread.join()

    def now(self) -> float:
        return round(time.monotonic() - self.start, 1)

    async def _run(self) -> None:
        async with (
            httpx.AsyncClient(base_url=API, timeout=30) as http,
            asyncio.TaskGroup() as tasks,
        ):
            for i in count():
                if self._stop.is_set():
                    return
                tasks.create_task(self._probe(http, i))
                await asyncio.sleep(0.1)

    async def _probe(self, http: httpx.AsyncClient, i: int) -> None:
        sent = time.monotonic()
        response = await http.post(
            "/v1/booking/holds",
            headers={
                "Authorization": "Bearer dev-ae-key",
                "Idempotency-Key": uuid4().hex,
            },
            json={
                "order_line_id": self.lines[i % len(self.lines)],
                "spots": [{"break_id": self.breaks[i % len(self.breaks)]}],
            },
        )
        ok = response.is_success
        code = "ok" if ok else response.json().get("code", str(response.status_code))
        self.seen.append((sent - self.start, time.monotonic() - sent, code))

    def timeline(self) -> list[dict[str, Any]]:
        """Per second in which the holds were sent: the slowest, and the answers."""
        seconds: dict[int, list[tuple[float, str]]] = {}
        for sent, took, code in sorted(self.seen):
            seconds.setdefault(int(sent), []).append((took, code))
        return [
            {
                "second": second,
                "slowest_ms": round(max(t for t, _ in probes) * 1000),
                "answers": {c: [x for _, x in probes].count(c) for _, c in probes},
            }
            for second, probes in sorted(seconds.items())
        ]


def deadlocks(db: Database) -> int:
    return db.value("SELECT deadlocks FROM pg_stat_database WHERE datname = 'ads'")


GUARD = (
    "booking/adapters/store.py",
    "              AND b.booked_seconds + r.need <= b.capacity_seconds\n",
    "",
)
LOCK_ORDER = (
    "booking/adapters/locks.py",
    "    WHERE id = ANY(:ids)\n    ORDER BY id\n    FOR UPDATE\n",
    "    WHERE id = ANY(:ids)\n    ORDER BY random()\n    FOR UPDATE\n",
)


def guard(db: Database) -> dict[str, Any]:
    restart_api(GUARD)
    try:
        metrics = k6("hot_break", db)
        alerts = alerts_after(30)
    finally:
        restart_api()
    return {"k6": metrics, "alerts": alerts}


def deadlock(db: Database) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for name, patch in (("broken", LOCK_ORDER), ("fixed", None)):
        restart_api(patch)
        before = deadlocks(db)
        metrics = k6("wide_holds", db)
        time.sleep(1)  # the statistics are a little behind
        result[name] = {"k6": metrics, "deadlocks": deadlocks(db) - before}
        print(f"  {name}: {result[name]['deadlocks']} deadlocks")
        if patch:
            result[name]["alerts"] = alerts_after(20)
    return result


STORM = """
    WITH x AS (
        SELECT i, uuidv7() AS hold_id, (%(lines)s::uuid[])[i %% %(l)s + 1] AS line_id,
               (%(breaks)s::uuid[])[i / 4 + 1] AS break_id
        FROM generate_series(0, 9999) i
    ), h AS (
        INSERT INTO holds (id, order_line_id, purpose, expires_at)
        SELECT hold_id, line_id, 'sale', %(at)s FROM x
    ), b AS (
        UPDATE breaks SET booked_seconds = 120 WHERE id = ANY(%(breaks)s::uuid[])
    )
    INSERT INTO spots (id, order_line_id, break_id, hold_id, status, length_seconds,
        advertiser_id, product_category_id, airs_at, rate_cents, class_rank,
        class_kind, notice, hold_expires_at)
    SELECT uuidv7(), l.id, b.id, x.hold_id, 'held', 30, o.advertiser_id,
           o.product_category_id, b.airs_at, l.rate_cents, c.rank, c.kind, c.notice,
           %(at)s
    FROM x JOIN order_lines l ON l.id = x.line_id JOIN orders o ON o.id = l.order_id
    JOIN classes_of_time c ON c.id = l.class_id JOIN breaks b ON b.id = x.break_id
"""


def storm(db: Database) -> dict[str, Any]:
    daypart, breaks = db.empty_breaks(2_500)
    lines = db.lines(daypart, 100)
    expires_at = db.value("SELECT now() + interval '20 s'")
    db.rows(STORM, {"lines": lines, "l": 100, "breaks": breaks, "at": expires_at})
    db.rows("ANALYZE spots")
    still_held = """
        SELECT count(*), extract(epoch FROM clock_timestamp() - %(at)s)::float8
        FROM spots WHERE status = 'held' AND break_id = ANY(%(breaks)s::uuid[])
          AND hold_expires_at = %(at)s
    """
    samples = []
    # The prober wants breaks the storm has filled: refused until it breaks.
    prober_lines = db.lines(daypart, 100)
    with ThreadPoolExecutor(1) as pool, Prober(prober_lines, breaks[::5]) as prober:
        load = pool.submit(
            k6, "rush", Database(), HOLDS="100", AVAILS="50", DURATION="30s"
        )
        while True:
            held, age = db.rows(still_held, {"at": expires_at, "breaks": breaks})[0]
            if age > -2:
                samples.append(
                    {"s_after_expiry": round(age, 2), "spots_still_held": held}
                )
            if held == 0 or age > 60:
                break
            time.sleep(0.2)
        expiry = prober.now() - db.value(
            "SELECT extract(epoch FROM clock_timestamp() - %(at)s)::float8",
            {"at": expires_at},
        )
        metrics = load.result()
    print("  all seconds back after", samples[-1]["s_after_expiry"], "s")
    return {
        "k6": metrics,
        "sweep": samples,
        "probes": prober.timeline(),
        "expiry_at_probe_second": round(expiry, 1),
    }


def migration(db: Database) -> dict[str, Any]:
    """The same ALTER TABLE, three ways, while a report reads ``breaks``."""

    def alter(lock_timeout: str, attempts: int) -> int:
        with psycopg.connect(DSN, autocommit=True) as conn:
            conn.execute(f"SET lock_timeout = '{lock_timeout}'")  # ty: ignore
            for attempt in range(1, attempts + 1):
                try:
                    conn.execute("ALTER TABLE booking.breaks ADD COLUMN drill text")
                except psycopg.errors.LockNotAvailable:
                    time.sleep(1)
                else:
                    conn.execute("ALTER TABLE booking.breaks DROP COLUMN drill")
                    return attempt
        return -attempts

    def report(seconds: int) -> None:
        with psycopg.connect(DSN) as conn:
            conn.execute("SELECT count(*) FROM booking.breaks")
            conn.execute("SELECT pg_sleep(%s)", [seconds])

    result = {}
    for name, lock_timeout, attempts in (
        ("no lock_timeout", "0", 1),
        ("lock_timeout 3 s, one try", "3s", 1),
        ("lock_timeout 500 ms, retried", "500ms", 40),
    ):
        daypart, breaks = db.empty_breaks(400)
        lines = db.lines(daypart, 100)
        with ThreadPoolExecutor(2) as pool, Prober(lines, breaks) as prober:
            load = pool.submit(
                k6, "rush", Database(), HOLDS="50", AVAILS="25", DURATION="17s"
            )
            time.sleep(4)
            reading = pool.submit(report, 8)
            time.sleep(1)
            started = prober.now()
            tries = alter(lock_timeout, attempts)
            finished = prober.now()
            reading.result()
            metrics = load.result()
        timeline = prober.timeline()
        slowest = max(t["slowest_ms"] for t in timeline)
        failed = sum(
            n for t in timeline for code, n in t["answers"].items() if code != "ok"
        )
        result[name] = {
            "alter_from_s": started,
            "alter_to_s": finished,
            "tries": tries,  # negative: it gave up
            "slowest_hold_ms": slowest,
            "failed_probes": failed,
            "probes": timeline,
            "k6": metrics,
        }
        print(f"  {name}: tries {tries}, slowest {slowest} ms, failed {failed}")
    return result


DRILLS: dict[str, Callable[[Database], dict[str, Any]]] = {
    "guard": guard,
    "deadlock": deadlock,
    "storm": storm,
    "migration": migration,
}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("name", choices=DRILLS)
    name = parser.parse_args().name
    started = datetime.now(UTC)
    db = Database()
    commit = code_version()
    result = DRILLS[name](db)
    invariants = db.verify()
    path = RESULTS / f"drill-{name}-{started:%Y%m%dT%H%M%SZ}.json"
    document = {
        "drill": name,
        "started": started.isoformat(timespec="seconds"),
        "commit": commit,
        "invariants": invariants,
        **result,
    }
    path.write_text(
        json.dumps(document, indent=2) + "\n", encoding="utf-8", newline="\n"
    )
    if "alerts" in result:
        print("  alerts:", result["alerts"])
    broken = {rule: n for rule, n in invariants.items() if n}
    print("  BROKEN" if broken else "  every invariant holds", broken or "")
    print(f"  wrote {path}")


if __name__ == "__main__":
    main()
