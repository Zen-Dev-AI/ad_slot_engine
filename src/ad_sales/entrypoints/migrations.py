"""Upgrades the database while it is in use."""

import random
import time

import structlog
from alembic import command
from alembic.config import Config
from sqlalchemy.exc import DBAPIError

from ad_sales.platform.db import sqlstate

log = structlog.stdlib.get_logger(__name__)

ATTEMPTS = 60


def upgrade(config: Config, *, attempts: int = ATTEMPTS, pause_s: float = 1) -> None:
    """To the newest revision, in short tries.

    Each revision commits on its own, so a new try goes on where the last one
    stopped. Between tries the bookings that queued behind the lock get through.
    """
    for attempt in range(1, attempts + 1):
        try:
            command.upgrade(config, "head")
        except DBAPIError as exc:
            if sqlstate(exc) != "55P03" or attempt == attempts:
                raise
            log.warning("migration_lock_timeout", attempt=attempt)
            time.sleep(pause_s * random.uniform(0.5, 1.5))  # noqa: S311
        else:
            return
