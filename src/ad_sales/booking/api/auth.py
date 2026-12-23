"""API keys. Real identity later replaces ``authenticate``."""

import hashlib
import time
from collections.abc import Awaitable, Callable
from typing import Annotated

from fastapi import Depends, Header, Request, Security
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import text

from ad_sales.booking.api.errors import ApiError
from ad_sales.booking.public import Caller
from ad_sales.platform.db import transaction

# How long a revoked key can still work. Saves a query on every request.
CACHE_S = 30.0

_bearer = HTTPBearer(auto_error=False)


def hash_key(key: str) -> bytes:
    """Plain SHA-256 is enough: keys are long and random, not passwords."""
    return hashlib.sha256(key.encode()).digest()


async def authenticate(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Security(_bearer)],
) -> Caller:
    if credentials is None:
        raise ApiError(401, "unauthenticated", "send Authorization: Bearer <api key>")
    digest = hash_key(credentials.credentials)
    # Only valid keys are cached, so guessing can't fill the memory.
    cache: dict[bytes, tuple[float, Caller]] = request.app.state.api_clients
    if (hit := cache.get(digest)) and hit[0] > time.monotonic():
        return hit[1]
    async with transaction(request.app.state.engine, request.app.state.settings) as c:
        row = (
            await c.execute(
                text(
                    "SELECT id AS client_id, name, role FROM booking.api_clients"
                    " WHERE key_hash = :hash"
                ),
                {"hash": digest},
            )
        ).one_or_none()
    if row is None:
        cache.pop(digest, None)
        raise ApiError(401, "unauthenticated", "unknown api key")
    caller = Caller(client_id=row.client_id, name=row.name, role=row.role)
    cache[digest] = (time.monotonic() + CACHE_S, caller)
    return caller


CallerDep = Annotated[Caller, Depends(authenticate)]


def writer(*roles: str) -> Callable[..., Awaitable[Caller]]:
    """A caller with one of the roles, and the write's required idempotency key."""

    async def check(
        caller: CallerDep,
        idempotency_key: Annotated[str, Header(min_length=8, max_length=128)],
    ) -> Caller:
        if caller.role not in roles:
            raise ApiError(403, "forbidden", f"needs one of the roles {sorted(roles)}")
        return caller.model_copy(update={"idempotency_key": idempotency_key})

    return check


BookerDep = Annotated[Caller, Depends(writer("ae", "agent"))]
PreempterDep = Annotated[Caller, Depends(writer("ae", "traffic"))]
OffererDep = Annotated[Caller, Depends(writer("traffic", "agent"))]
CancellerDep = Annotated[Caller, Depends(writer("ae", "agent", "traffic"))]
