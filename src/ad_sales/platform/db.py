"""The async engine, transactions with timeouts, and deadlock retries."""

import asyncio
import random
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager

import structlog
from opentelemetry import metrics
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine

from ad_sales.platform.config import Settings
from ad_sales.platform.errors import (
    DeadlockError,
    DependencyUnavailableError,
    LockTimeoutError,
    PlatformError,
)

log = structlog.stdlib.get_logger(__name__)

MAX_ATTEMPTS = 3
_retries = metrics.get_meter(__name__).create_counter(
    "booking_tx_retries_total", description="Transactions run again, by reason"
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
            # Give up the owner's rights: the grants of this role then apply.
            "options": f"-c role={settings.db_role}",
        },
    )


@asynccontextmanager
async def transaction(
    engine: AsyncEngine, settings: Settings, context: Mapping[str, str] | None = None
) -> AsyncGenerator[AsyncConnection]:
    """One transaction: commits on success, rolls back on an exception.

    Timeouts and ``context`` (custom settings that triggers read) are
    transaction-local, so they can't leak to the connection's next user.
    """
    values = {
        "lock_timeout": f"{settings.lock_timeout_ms}ms",
        "statement_timeout": f"{settings.statement_timeout_ms}ms",
        "idle_in_transaction_session_timeout": (
            f"{settings.idle_in_transaction_timeout_ms}ms"
        ),
        **(context or {}),
    }
    # One round trip for all of them.
    calls = ", ".join(f"set_config(:n{i}, :v{i}, true)" for i in range(len(values)))
    params = {f"n{i}": name for i, name in enumerate(values)}
    params |= {f"v{i}": value for i, value in enumerate(values.values())}
    try:
        async with engine.begin() as conn:
            await conn.execute(text(f"SELECT {calls}"), params)
            yield conn
    except PoolTimeoutError as exc:
        raise DependencyUnavailableError("no free database connection") from exc
    except DBAPIError as exc:
        if translated := _translate(exc):
            raise translated from exc
        raise


def sqlstate(exc: DBAPIError) -> str | None:
    return getattr(exc.orig, "sqlstate", None)


def _translate(exc: DBAPIError) -> PlatformError | None:
    state = sqlstate(exc)
    if state == "40P01":
        return DeadlockError("deadlock")
    if state == "55P03":
        return LockTimeoutError("waited too long for a row lock")
    # No SQLSTATE: the connection failed. 08: connection exceptions, 53: out of
    # resources, 57: cancelled (statement_timeout) or shutting down.
    if exc.connection_invalidated or state is None or state[:2] in {"08", "53", "57"}:
        return DependencyUnavailableError(type(exc.orig).__name__)
    return None


async def retry_deadlocks[T](attempt: Callable[[], Awaitable[T]]) -> T:
    """Run a whole transaction again after a deadlock, up to 3 attempts.

    Lock timeouts aren't retried here: that would hide overload. The client
    decides, because it knows whether the booking still matters.
    """
    for number in range(1, MAX_ATTEMPTS + 1):
        try:
            return await attempt()
        except DeadlockError:
            _retries.add(1, {"reason": "deadlock"})
            # An error, though it is retried: the lock order rules this out.
            log.exception("deadlock", attempt=number)
            if number == MAX_ATTEMPTS:
                raise
            await asyncio.sleep(random.uniform(0.01, 0.05) * number)  # noqa: S311
    raise AssertionError("unreachable")
