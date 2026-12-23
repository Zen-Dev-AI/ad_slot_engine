"""The async engine, and transactions with timeouts."""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine

from ad_sales.platform.config import Settings

_SET_TIMEOUTS = text(
    "SELECT set_config('lock_timeout', :lock, true),"
    " set_config('statement_timeout', :statement, true),"
    " set_config('idle_in_transaction_session_timeout', :idle, true)"
)


def create_engine(
    settings: Settings, *, service_name: str, pool_size: int, max_overflow: int = 0
) -> AsyncEngine:
    """An engine whose pool bounds the connections this process can hold.

    When all are busy, a caller waits up to ``db_pool_timeout_s`` and then
    fails, instead of queueing forever.
    """
    return create_async_engine(
        settings.database_url.get_secret_value(),
        pool_size=pool_size,
        max_overflow=max_overflow,
        pool_timeout=settings.db_pool_timeout_s,
        pool_pre_ping=True,  # replace connections that died with a Postgres restart
        connect_args={
            "connect_timeout": settings.db_connect_timeout_s,
            "application_name": service_name,
        },
    )


@asynccontextmanager
async def transaction(
    engine: AsyncEngine, settings: Settings
) -> AsyncGenerator[AsyncConnection]:
    """One transaction: commits on success, rolls back on an exception.

    The timeouts are transaction-local (``SET LOCAL``), so they can't leak to
    the connection's next user.
    """
    async with engine.begin() as conn:
        await conn.execute(
            _SET_TIMEOUTS,
            {
                "lock": f"{settings.lock_timeout_ms}ms",
                "statement": f"{settings.statement_timeout_ms}ms",
                "idle": f"{settings.idle_in_transaction_timeout_ms}ms",
            },
        )
        yield conn
