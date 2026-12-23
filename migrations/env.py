"""Alembic environment: runs migrations on one synchronous connection."""

from alembic import context
from sqlalchemy import create_engine, pool

from ad_sales.platform.config import get_settings

# Any fixed number: it names the "someone is migrating" advisory lock.
MIGRATION_LOCK = 72_062
# While a migration waits for its table lock, every booking behind it waits too.
# So it gives up quickly, well before the bookings' own 2 s, and `ads migrate`
# tries again (docs/postmortems/migration-lock.md).
LOCK_TIMEOUT = "500ms"


def run() -> None:
    url = (
        context.config.attributes.get("database_url")
        or get_settings().database_url.get_secret_value()
    )
    engine = create_engine(url, poolclass=pool.NullPool)
    with engine.connect() as connection:
        # Concurrent runs take turns. Session-level, so the lock is still held
        # when a migration commits early to run CREATE INDEX CONCURRENTLY.
        connection.exec_driver_sql(f"SELECT pg_advisory_lock({MIGRATION_LOCK})")
        connection.exec_driver_sql(f"SET lock_timeout = '{LOCK_TIMEOUT}'")
        connection.commit()
        # Closing the connection releases the lock, also after a failure.
        context.configure(connection=connection, transaction_per_migration=True)
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    raise SystemExit("offline mode isn't supported: run against a database")
run()
