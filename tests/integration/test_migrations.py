from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import NullPool, create_engine, inspect

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def alembic(postgres_url: str) -> Config:
    config = Config(ROOT / "alembic.ini")
    config.attributes["database_url"] = postgres_url
    return config


def schemas(url: str) -> list[str]:
    engine = create_engine(url, poolclass=NullPool)
    return inspect(engine).get_schema_names()


def test_migrations_go_up_down_and_up_again(alembic: Config, postgres_url: str) -> None:
    command.upgrade(alembic, "head")
    assert "booking" in schemas(postgres_url)

    command.downgrade(alembic, "base")
    assert "booking" not in schemas(postgres_url)

    command.upgrade(alembic, "head")
    assert "booking" in schemas(postgres_url)
