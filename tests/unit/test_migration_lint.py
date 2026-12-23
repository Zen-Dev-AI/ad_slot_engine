"""Squawk must be able to fail, with the rules we switched off."""

import subprocess
from pathlib import Path

import pytest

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
