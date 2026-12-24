import time
from concurrent.futures import ThreadPoolExecutor

import psycopg
import pytest
from alembic import command
from sqlalchemy import NullPool, create_engine, inspect
from sqlalchemy.exc import ProgrammingError
from structlog.testing import capture_logs

from ad_sales.entrypoints import migrations
from tests.integration.conftest import alembic_config


@pytest.fixture
def empty_database(migrated: str) -> str:
    """Another database on the same server, so the shared one stays migrated."""
    dsn = migrated.replace("postgresql+psycopg", "postgresql")
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("DROP DATABASE IF EXISTS up_down")
        conn.execute("CREATE DATABASE up_down")
    return migrated.rsplit("/", 1)[0] + "/up_down"


def tables(url: str) -> set[str]:
    engine = create_engine(url, poolclass=NullPool)
    if "booking" not in inspect(engine).get_schema_names():
        return set()
    return set(inspect(engine).get_table_names(schema="booking"))


def test_migrations_go_up_down_and_up_again(empty_database: str) -> None:
    config = alembic_config(empty_database)
    command.upgrade(config, "head")
    first = tables(empty_database)
    assert "spots" in first

    command.downgrade(config, "base")
    assert tables(empty_database) == set()

    command.upgrade(config, "head")
    assert tables(empty_database) == first


def test_a_migration_waits_for_a_report_without_blocking_bookings(
    empty_database: str,
) -> None:
    """The regression test of docs/postmortems/migration-lock.md."""
    config = alembic_config(empty_database)
    command.upgrade(config, "0004")
    dsn = empty_database.replace("postgresql+psycopg", "postgresql")
    with (
        psycopg.connect(dsn) as report,
        psycopg.connect(dsn, autocommit=True) as booking,
        ThreadPoolExecutor(1) as pool,
    ):
        report.execute("LOCK TABLE booking.spots IN SHARE UPDATE EXCLUSIVE MODE")
        with capture_logs() as logs:
            running = pool.submit(migrations.upgrade, config, pause_s=0.2)
            deadline = time.monotonic() + 15
            while len(logs) < 2 and time.monotonic() < deadline:
                # Bookings must go on: ROW EXCLUSIVE is what they take.
                booking.execute("SET lock_timeout = '1s'")
                booking.execute("UPDATE booking.spots SET status = status")
                time.sleep(0.05)
            assert not running.done()
            report.rollback()
            running.result(timeout=15)
    assert {entry["event"] for entry in logs} == {"migration_lock_timeout"}
    with psycopg.connect(dsn) as conn:
        version = conn.execute("SELECT version_num FROM alembic_version").fetchone()
        assert version == ("0005",)


def test_other_migration_errors_are_not_retried(
    empty_database: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = []

    def fail(*_: object) -> None:
        calls.append(1)
        raise ProgrammingError("broken", None, Exception())

    monkeypatch.setattr(command, "upgrade", fail)
    with pytest.raises(ProgrammingError):
        migrations.upgrade(alembic_config(empty_database))
    assert calls == [1]
