import psycopg
import pytest
from alembic import command
from sqlalchemy import NullPool, create_engine, inspect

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
