"""Periodic loops, each run by one worker process at a time.

A loop holds a Postgres advisory lock while it runs. If its process dies, the
session ends, the lock is free, and another process takes over. The lock saves
work, it doesn't provide correctness: every loop must stay correct when two
copies overlap.
"""

import asyncio
import contextlib
import time
import zlib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import structlog
from sqlalchemy import NullPool, text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine

from ad_sales.platform.config import Settings

log = structlog.stdlib.get_logger(__name__)

RECORD_EVERY_S = 5.0
RETRY_LOCK_S = 2.0
MAX_BACKOFF_S = 30.0


@dataclass(frozen=True, slots=True)
class Loop:
    """``run`` does one batch and returns True if there may be more to do."""

    name: str
    interval_s: float
    time_limit_s: float
    run: Callable[[], Awaitable[bool]]


class LockSession:
    """One dedicated connection that holds this process's loop locks."""

    def __init__(self, settings: Settings) -> None:
        self._engine = create_async_engine(
            settings.database_url.get_secret_value(),
            poolclass=NullPool,
            isolation_level="AUTOCOMMIT",
            connect_args={
                "connect_timeout": settings.db_connect_timeout_s,
                "application_name": "ads-loop-locks",
                "options": f"-c role={settings.db_role}",
            },
        )
        self._conn: AsyncConnection | None = None
        self._held: set[str] = set()
        self._mutex = asyncio.Lock()  # the loops share the connection

    async def holds(self, name: str) -> bool:
        """Take the loop's lock, or check that we still have it."""
        async with self._mutex:
            try:
                if self._conn is None:
                    self._conn = await self._engine.connect()
                if name in self._held:
                    # Fails if the session died, and the lock with it.
                    await self._conn.execute(text("SELECT 1"))
                    return True
                got = await self._conn.scalar(
                    text("SELECT pg_try_advisory_lock(:key)"), {"key": lock_key(name)}
                )
            except Exception as exc:
                log.warning("loop_lock_session_lost", error=type(exc).__name__)
                await self._drop()
                return False
            if got:
                self._held.add(name)
                log.info("loop_lock_taken", loop=name)
            return bool(got)

    async def _drop(self) -> None:
        conn, self._conn = self._conn, None
        self._held.clear()
        if conn is not None:
            with contextlib.suppress(Exception):
                await conn.invalidate()
                await conn.close()

    async def close(self) -> None:
        async with self._mutex:
            await self._drop()
        await self._engine.dispose()


def lock_key(name: str) -> int:
    return zlib.crc32(f"ads-loop:{name}".encode())


async def run_loop(
    loop: Loop, locks: LockSession, engine: AsyncEngine, stop: asyncio.Event
) -> None:
    """Run one loop until ``stop``. An error is logged and the loop goes on."""
    recorded = -RECORD_EVERY_S
    failures = 0
    while not stop.is_set():
        if not await locks.holds(loop.name):
            await wait(stop, RETRY_LOCK_S)
            continue
        more = False
        try:
            async with asyncio.timeout(loop.time_limit_s):
                more = await loop.run()
                failures = 0
                if time.monotonic() - recorded >= RECORD_EVERY_S:
                    await _record_success(engine, loop.name)
                    recorded = time.monotonic()
        except Exception:
            failures += 1
            log.exception("loop_failed", loop=loop.name, failures=failures)
        if not more:
            # A loop that keeps failing slows down, up to MAX_BACKOFF_S.
            pause = backoff(failures) if failures else 0
            await wait(stop, max(loop.interval_s, pause))


def backoff(failures: int) -> float:
    return min(MAX_BACKOFF_S, 0.1 * 2**failures)


async def wait(stop: asyncio.Event, seconds: float) -> None:
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(stop.wait(), seconds)


async def _record_success(engine: AsyncEngine, name: str) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            text("""
                INSERT INTO booking.worker_loops (name, last_success_at)
                VALUES (:name, clock_timestamp())
                ON CONFLICT (name) DO UPDATE
                SET last_success_at = excluded.last_success_at
            """),
            {"name": name},
        )
