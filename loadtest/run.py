"""Load tests against the Compose app, each followed by verify.sql.

just load up            start the stack (separate from development)
just load hot_break     or rush, wide_holds, all
just load down          stop it and delete its data
"""

import argparse
import json
import os
import subprocess
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from loadtest.stack import (
    DATA,
    HERE,
    RESULTS,
    Database,
    code_version,
    down,
    four_week_ranges,
    up,
)

RUSH_BREAKS = 5_000


def hot_break(db: Database) -> dict[str, Any]:
    daypart, breaks = db.empty_breaks(10)
    return {"lines": db.lines(daypart, 100), "breaks": breaks}


def rush(db: Database) -> dict[str, Any]:
    daypart, breaks = db.empty_breaks(RUSH_BREAKS)
    return {
        "daypart": str(daypart),
        "breaks": breaks,
        "lines": db.lines(daypart, 200, rivals=2),
        "strong_lines": db.lines(daypart, 20, cls="FIXED"),
        "ranges": four_week_ranges(),
    }


def wide_holds(db: Database) -> dict[str, Any]:
    daypart, breaks = db.empty_breaks(100)
    # Room for everyone. Only the owner can do this, and only for this test.
    db.rows(
        "UPDATE breaks SET capacity_seconds = 100000 WHERE id = ANY(%(ids)s)",
        {"ids": breaks},
    )
    return {"lines": db.lines(daypart, 100), "breaks": breaks}


SCENARIOS: dict[str, Callable[[Database], dict[str, Any]]] = {
    "hot_break": hot_break,
    "rush": rush,
    "wide_holds": wide_holds,
}


def k6(script: str, data: dict[str, Any], out: Path, **env: str) -> dict[str, Any]:
    DATA.mkdir(exist_ok=True)
    data = {"run": datetime.now(UTC).strftime("%H%M%S%f"), **data}
    (DATA / "scenario.json").write_text(json.dumps(data), encoding="utf-8")
    done = subprocess.run(
        ["k6", "run", "--quiet", "--log-output=stderr", str(HERE / f"{script}.js")],
        env={**os.environ, "OUT": str(out), "K6_NO_USAGE_REPORT": "true", **env},
        check=False,
    )
    if done.returncode not in {0, 99}:  # 99: a threshold failed
        raise SystemExit(f"k6 exited with {done.returncode}")
    return json.loads(out.read_text(encoding="utf-8"))


def run(name: str, db: Database, **env: str) -> bool:
    started = datetime.now(UTC)
    commit = code_version()
    out = DATA / "summary.json"
    metrics = k6(name, SCENARIOS[name](db), out, **env)
    invariants = db.verify()
    result = {
        "scenario": name,
        "commit": commit,
        "started": started.isoformat(timespec="seconds"),
        "settings": {**env, "api_processes": os.getenv("ADS_API_PROCESSES", "4")},
        "k6": metrics,
        "events": db.event_delays(started),
        "invariants": invariants,
    }
    RESULTS.mkdir(exist_ok=True)
    path = RESULTS / f"{name}-{started:%Y%m%dT%H%M%SZ}.json"
    path.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8", newline="\n")
    show(metrics)
    print("  events", result["events"])
    broken = {rule: n for rule, n in invariants.items() if n}
    print(f"  {'BROKEN ' + str(broken) if broken else 'every invariant holds'}")
    print(f"  wrote {path.relative_to(Path.cwd())}")
    return not broken


def show(metrics: dict[str, Any]) -> None:
    for name, values in metrics.items():
        if name.startswith("http_req_duration{name"):
            numbers = ("count", "med", "p(95)", "p(99)", "max")
            text = "  ".join(f"{n} {values[n]:.0f}" for n in numbers if n in values)
            print(f"  {name[18:]:20} {text}")
        elif name.startswith("outcomes{") and values["count"]:
            print(f"  {name[8:]:50} {values['count']:.0f}")
        elif name == "dropped_iterations":
            print(f"  dropped {values['count']:.0f}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("what", choices=["up", "down", "all", *SCENARIOS])
    parser.add_argument("--holds", default="200", help="rush: hold requests a second")
    parser.add_argument("--avails", default="100", help="rush: avails reads a second")
    parser.add_argument("--seconds", default="40", help="rush: how long")
    args = parser.parse_args()
    what = args.what
    if what == "up":
        up()
    elif what == "down":
        down()
    else:
        db = Database()
        names = list(SCENARIOS) if what == "all" else [what]
        passed = []
        for name in names:
            print(name)
            rates = {
                "HOLDS": args.holds,
                "AVAILS": args.avails,
                "DURATION": f"{args.seconds}s",
            }
            passed.append(run(name, db, **(rates if name == "rush" else {})))
        sys.exit(0 if all(passed) else 1)


if __name__ == "__main__":
    main()
