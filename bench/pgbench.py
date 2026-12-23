"""Row lock vs conditional update on one hot break, database only.

    uv run python -m bench.pgbench

Runs pgbench inside the Compose Postgres container, so no network or Python is
in the way. Raw output goes to loadtest/results/pgbench/, next to the k6 numbers
it is compared with in docs/contention.md.
"""

import subprocess
from datetime import UTC, datetime
from pathlib import Path

SCRIPTS = Path(__file__).parent / "pgbench"
RESULTS = Path(__file__).parents[1] / "loadtest" / "results" / "pgbench"
# (clients, synchronous_commit). "off" doesn't wait for the disk at COMMIT, which
# shows how much of the time under the lock is that wait. Not for bookings.
CASES = ((1, "on"), (32, "on"), (80, "on"), (1, "off"), (32, "off"))
SECONDS = 3
ROUNDS = 2


def in_container(command: str, stdin: Path | None = None) -> str:
    done = subprocess.run(
        ["docker", "compose", "exec", "-T", "postgres", "sh", "-c", command],
        input=stdin.read_bytes() if stdin else None,
        capture_output=True,
        check=False,
    )
    if done.returncode:
        raise SystemExit(done.stderr.decode())
    return done.stdout.decode()


def main() -> None:
    psql = "psql -v ON_ERROR_STOP=1 -q -U ads -d ads"
    in_container(psql, SCRIPTS / "setup.sql")
    out = [in_container("pgbench --version"), f"{datetime.now(UTC):%Y-%m-%dT%H:%MZ}\n"]
    scripts = ("row_lock", "conditional_update")
    try:
        for script in scripts:
            in_container(f"cat > /tmp/{script}.sql", SCRIPTS / f"{script}.sql")
        for round_ in range(1, ROUNDS + 1):
            for clients, sync in CASES:
                for script in scripts if round_ % 2 else reversed(scripts):
                    result = in_container(
                        f"PGOPTIONS='-c synchronous_commit={sync}' pgbench -n -M prepared -r -c {clients} -j {min(clients, 4)}"
                        f" -T {SECONDS} -f /tmp/{script}.sql -U ads ads"
                    )
                    name = f"{script} clients={clients} synchronous_commit={sync}"
                    out.append(f"\n=== {name} round={round_}\n{result}")
                    tps = next(x for x in result.splitlines() if x.startswith("tps"))
                    print(f"{name:55} {tps}")
    finally:
        in_container(f'{psql} -c "DROP TABLE IF EXISTS pgbench_breaks"')
    RESULTS.mkdir(parents=True, exist_ok=True)
    path = RESULTS / f"{datetime.now(UTC):%Y%m%dT%H%M%SZ}.txt"
    path.write_text("".join(out), encoding="utf-8", newline="\n")
    print(f"wrote {path}")


if __name__ == "__main__":
    main()
