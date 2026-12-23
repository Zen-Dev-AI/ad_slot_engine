"""A throwaway Postgres on a random port, never the Compose one."""

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from uuid import uuid4

import httpx
import psycopg
import pytest
from alembic import command
from alembic.config import Config
from testcontainers.community.postgres import PostgresContainer
from testcontainers.core.container import DockerContainer

from ad_sales.platform.config import Settings
from ad_sales.platform.queue import sqs_client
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
        {
            "env": "test",
            "database_url": migrated,
            "db_pool_timeout_s": 10,
            # Nothing listens here. Never the Compose queue: tests would eat its messages.
            "queue_endpoint_url": "http://127.0.0.1:9",
        }
    )


@pytest.fixture(scope="session")
def elasticmq_url() -> Iterator[str]:
    container = DockerContainer("softwaremill/elasticmq-native:1.7.1")
    with container.with_exposed_ports(9324) as running:
        url = (
            f"http://{running.get_container_host_ip()}:{running.get_exposed_port(9324)}"
        )
        yield url.replace("localhost", "127.0.0.1")


@pytest.fixture
async def queue_settings(settings: Settings, elasticmq_url: str) -> Settings:
    """Settings with a new queue, and a dead-letter queue after 2 receives."""
    name = f"test-{uuid4().hex}"
    updated = settings.model_copy(
        update={
            "queue_endpoint_url": elasticmq_url,
            "queue_name": name,
            "queue_wait_s": 1,
        }
    )
    for _ in range(100):
        with contextlib.suppress(OSError, httpx.HTTPError):
            async with httpx.AsyncClient() as http:
                if (await http.get(f"{elasticmq_url}/health")).is_success:
                    break
        await asyncio.sleep(0.1)
    async with sqs_client(updated) as client:
        await client.create_queue(QueueName=f"{name}-dlq")
        policy = {
            "deadLetterTargetArn": f"arn:aws:sqs:elasticmq:000000000000:{name}-dlq",
            "maxReceiveCount": 2,
        }
        await client.create_queue(
            QueueName=name, Attributes={"RedrivePolicy": json.dumps(policy)}
        )
    return updated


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
