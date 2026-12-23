"""A throwaway Postgres on a random port, never the Compose one."""

from collections.abc import Iterator

import pytest
from testcontainers.community.postgres import PostgresContainer

from ad_sales.platform.config import Settings


@pytest.fixture(scope="session")
def postgres_url() -> Iterator[str]:
    with PostgresContainer("postgres:18", driver="psycopg") as postgres:
        yield postgres.get_connection_url()


@pytest.fixture
def settings(postgres_url: str) -> Settings:
    return Settings.model_validate({"env": "test", "database_url": postgres_url})
