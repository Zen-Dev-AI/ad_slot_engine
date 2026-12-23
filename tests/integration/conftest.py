"""A throwaway Postgres on a random port, never the Compose one."""

import asyncio
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from testcontainers.community.postgres import PostgresContainer

from ad_sales.platform.config import Settings
from tests.integration.world import World

ROOT = Path(__file__).resolve().parents[2]


def alembic_config(url: str) -> Config:
    config = Config(ROOT / "alembic.ini")
    config.attributes["database_url"] = url
    return config


@pytest.fixture(scope="session")
def postgres_url() -> Iterator[str]:
    container = PostgresContainer("postgres:18", driver="psycopg").with_command(
        "postgres -c fsync=off -c max_connections=200"
    )
    with container as postgres:
        yield postgres.get_connection_url()


@pytest.fixture(scope="session")
def migrated(postgres_url: str) -> str:
    command.upgrade(alembic_config(postgres_url), "head")
    return postgres_url


@pytest.fixture
def settings(migrated: str) -> Settings:
    return Settings.model_validate(
        # A slow CI machine may queue 100 requests for longer than 2 s.
        {"env": "test", "database_url": migrated, "db_pool_timeout_s": 10}
    )


@pytest.fixture
def owner(migrated: str) -> Iterator[psycopg.Connection]:
    """A connection as the database owner, on an empty database."""
    dsn = migrated.replace("postgresql+psycopg", "postgresql")
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("SET search_path = booking, public")
        tables = conn.execute(
            "SELECT string_agg(format('%I', tablename), ', ') FROM pg_tables"
            " WHERE schemaname = 'booking'"
        ).fetchone()
        assert tables is not None
        conn.execute(f"TRUNCATE {tables[0]}")  # ty: ignore[no-matching-overload]
        yield conn


@pytest.fixture
async def world(settings: Settings, owner: psycopg.Connection) -> AsyncIterator[World]:
    world = World(settings, owner)
    yield world
    await world.engine.dispose()
    # Let closed connections finish, or their sockets warn in a later test.
    await asyncio.sleep(0)
