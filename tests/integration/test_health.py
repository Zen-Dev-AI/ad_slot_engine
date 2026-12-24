import pytest
from alembic import command
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from testcontainers.community.postgres import PostgresContainer

from ad_sales.entrypoints.api import create_app
from ad_sales.platform.config import Settings
from tests.integration.conftest import alembic_config

pytestmark = pytest.mark.anyio


async def test_readyz_follows_postgres_and_healthz_does_not() -> None:
    # Its own container, because the test stops it.
    with PostgresContainer("postgres:18", driver="psycopg") as postgres:
        command.upgrade(alembic_config(postgres.get_connection_url()), "head")
        app = create_app(
            Settings.model_validate(
                {"env": "test", "database_url": postgres.get_connection_url()}
            )
        )
        transport = ASGITransport(app)
        async with (
            LifespanManager(app),
            AsyncClient(transport=transport, base_url="http://test") as client,
        ):
            ready = await client.get("/readyz")
            postgres.get_wrapped_container().stop(timeout=5)
            not_ready = await client.get("/readyz")
            alive = await client.get("/healthz")

    assert (ready.status_code, ready.json()["database"]) == (200, "ok")
    assert (not_ready.status_code, not_ready.json()["database"]) == (503, "error")
    assert alive.status_code == 200
