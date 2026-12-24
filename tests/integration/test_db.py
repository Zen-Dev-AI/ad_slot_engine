from collections.abc import AsyncIterator

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from ad_sales.platform.config import Settings
from ad_sales.platform.db import create_engine, transaction

pytestmark = pytest.mark.anyio

TIMEOUTS = text(
    "SELECT current_setting('lock_timeout'), current_setting('statement_timeout'),"
    " current_setting('idle_in_transaction_session_timeout')"
)


@pytest.fixture
async def engine(settings: Settings) -> AsyncIterator[AsyncEngine]:
    # One connection, so the tests see what the previous user left on it.
    engine = create_engine(settings, service_name="test", pool_size=1)
    yield engine
    await engine.dispose()


async def test_timeouts_apply_to_the_transaction_only(
    engine: AsyncEngine, settings: Settings
) -> None:
    async with transaction(engine, settings) as conn:
        inside = (await conn.execute(TIMEOUTS)).one()
    async with engine.connect() as conn:
        after = (await conn.execute(TIMEOUTS)).one()

    assert tuple(inside) == ("2s", "5s", "10s")
    assert tuple(after) == ("0", "0", "0")


async def test_an_exception_rolls_back(engine: AsyncEngine, settings: Settings) -> None:
    async def fail_halfway() -> None:
        async with transaction(engine, settings) as conn:
            await conn.execute(text("CREATE TEMP TABLE half_done ()"))
            raise RuntimeError

    with pytest.raises(RuntimeError):
        await fail_halfway()

    async with engine.connect() as conn:
        found = await conn.scalar(text("SELECT to_regclass('half_done')"))
    assert found is None
