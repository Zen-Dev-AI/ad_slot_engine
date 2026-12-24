"""When each request of a demo rush waited, and for what.

Read from SQLAlchemy's hooks on the engine, so the booking code stays as it is.
Requests that aren't part of a rush have no ``Timing`` and are skipped.
"""

import time
from contextvars import ContextVar
from typing import Any

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine

from ad_sales.booking.adapters import locks

# Up to the first parameter: the driver writes those in another way.
LOCK_BREAKS = locks.BREAKS.text.partition(":")[0]


class Timing:
    """Seconds on this process's clock. None: it never got that far."""

    connected: float | None = None
    locked: float | None = None
    unlocked: float | None = None


current: ContextVar[Timing | None] = ContextVar("demo_timing", default=None)


def watch(engine: AsyncEngine) -> None:
    """Safe to call for every rush: listens once per engine."""
    sync = engine.sync_engine
    if not event.contains(sync, "before_cursor_execute", _before):
        event.listen(sync, "before_cursor_execute", _before)
        event.listen(sync, "after_cursor_execute", _after)
        event.listen(sync, "rollback_savepoint", _refused)


def _before(*_: Any) -> None:
    timing = current.get()
    if timing and timing.connected is None:
        timing.connected = time.perf_counter()


def _after(_conn: Any, _cursor: Any, statement: str, *_: Any) -> None:
    timing = current.get()
    if timing and timing.locked is None and statement.startswith(LOCK_BREAKS):
        timing.locked = time.perf_counter()


def _refused(*_: Any) -> None:
    """A refusal rolls back to the savepoint, which frees the row lock.

    A booking keeps the lock until its commit, so until its answer.
    """
    timing = current.get()
    if timing and timing.locked is not None and timing.unlocked is None:
        timing.unlocked = time.perf_counter()
