"""What keeps migrations from stopping bookings: Squawk, and a short lock timeout."""

import re
import subprocess
from pathlib import Path

import pytest

from ad_sales.platform.config import Settings

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize(
    ("sql", "rule"),
    [
        (
            "ALTER TABLE booking.breaks ADD CONSTRAINT c CHECK (booked_seconds > 0);",
            "constraint-missing-not-valid",
        ),
        (
            "CREATE INDEX i ON booking.breaks (program);",
            "require-concurrent-index-creation",
        ),
        (
            "ALTER TABLE booking.breaks ALTER COLUMN program TYPE varchar(9);",
            "changing-column-type",
        ),
    ],
)
def test_unsafe_migrations_are_refused(tmp_path: Path, sql: str, rule: str) -> None:
    """Squawk must be able to fail, with the rules we switched off."""
    path = tmp_path / "0099.sql"
    path.write_text(sql, encoding="utf-8")
    done = subprocess.run(
        ["squawk", "--config", str(ROOT / ".squawk.toml"), str(path)],
        capture_output=True,
        encoding="utf-8",
        check=False,
    )
    assert done.returncode != 0
    assert rule in done.stdout + done.stderr


def test_a_migration_gives_up_well_before_a_booking() -> None:
    """Bookings wait behind a waiting migration (docs/postmortems/migration-lock.md)."""
    # Read as text: importing env.py would start a migration.
    env = (ROOT / "migrations/env.py").read_text(encoding="utf-8")
    found = re.search(r'^LOCK_TIMEOUT = "(\d+)(ms|s)"$', env, re.MULTILINE)
    assert found, "LOCK_TIMEOUT must be a number of ms or s"
    migration_ms = int(found[1]) * (1 if found[2] == "ms" else 1_000)
    # The default, not this computer's .env.
    booking_ms = Settings.model_fields["lock_timeout_ms"].default
    # 0 would switch the timeout off.
    assert 0 < migration_ms <= booking_ms / 2
