"""The booking service: each write is one idempotent transaction."""

import hashlib
from collections.abc import Awaitable, Callable
from uuid import UUID

from pydantic import BaseModel

from ad_sales.booking.domain.errors import BookingError, Code
from ad_sales.booking.public import (
    AvailsQuery,
    AvailView,
    Caller,
    CreateLine,
    CreateOffer,
    CreateOrder,
    HoldView,
    LineView,
    OfferView,
    OrderView,
    PlaceHold,
    Preempt,
    PreemptionView,
    SpotView,
)
from ad_sales.booking.services import holds, makegoods, metrics, preemption
from ad_sales.booking.services.ports import Store, UnitOfWork
from ad_sales.platform.db import retry_deadlocks
from ad_sales.platform.errors import PlatformError


class Booking:
    """Implements ``booking.public.BookingService``."""

    def __init__(self, uow: UnitOfWork) -> None:
        self._uow = uow

    async def create_order(self, caller: Caller, command: CreateOrder) -> OrderView:
        return await self._write(
            "create_order",
            caller,
            OrderView,
            lambda s: s.insert_order(command),
            command,
        )

    async def create_line(
        self, caller: Caller, order_id: UUID, command: CreateLine
    ) -> LineView:
        return await self._write(
            "create_line",
            caller,
            LineView,
            lambda s: s.insert_line(order_id, command),
            command,
            order_id,
        )

    async def place_hold(self, caller: Caller, command: PlaceHold) -> HoldView:
        return await self._write(
            "hold", caller, HoldView, lambda s: holds.place_hold(s, command), command
        )

    async def confirm_hold(self, caller: Caller, hold_id: UUID) -> HoldView:
        return await self._write(
            "confirm",
            caller,
            HoldView,
            lambda s: holds.confirm_hold(s, hold_id),
            hold_id,
        )

    async def release_hold(self, caller: Caller, hold_id: UUID) -> HoldView:
        return await self._write(
            "release",
            caller,
            HoldView,
            lambda s: holds.release_hold(s, hold_id),
            hold_id,
        )

    async def cancel_spot(self, caller: Caller, spot_id: UUID) -> SpotView:
        return await self._write(
            "cancel", caller, SpotView, lambda s: holds.cancel_spot(s, spot_id), spot_id
        )

    async def preempt(self, caller: Caller, command: Preempt) -> PreemptionView:
        return await self._write(
            "preempt",
            caller,
            PreemptionView,
            lambda s: preemption.preempt(s, command),
            command,
        )

    async def create_offer(
        self, caller: Caller, spot_id: UUID, command: CreateOffer
    ) -> OfferView:
        return await self._write(
            "create_offer",
            caller,
            OfferView,
            lambda s: makegoods.create_offer(s, spot_id, command),
            command,
            spot_id,
        )

    async def accept_offer(self, caller: Caller, offer_id: UUID) -> OfferView:
        return await self._write(
            "accept_offer",
            caller,
            OfferView,
            lambda s: makegoods.accept_offer(s, offer_id),
            offer_id,
        )

    async def reject_offer(self, caller: Caller, offer_id: UUID) -> OfferView:
        return await self._write(
            "reject_offer",
            caller,
            OfferView,
            lambda s: makegoods.reject_offer(s, offer_id),
            offer_id,
        )

    async def get_offer(self, offer_id: UUID) -> OfferView:
        async with self._uow.begin(actor="", reason="read") as store:
            return await makegoods.read_offer(store, offer_id)

    async def get_hold(self, hold_id: UUID) -> HoldView:
        async with self._uow.begin(actor="", reason="read") as store:
            return await holds.read_hold(store, hold_id)

    async def avails(self, query: AvailsQuery) -> list[AvailView]:
        async with self._uow.begin(actor="", reason="avails") as store:
            return await store.avails(query)

    async def _write[V: BaseModel](
        self,
        op: str,
        caller: Caller,
        result_type: type[V],
        work: Callable[[Store], Awaitable[V]],
        *request: BaseModel | UUID,
    ) -> V:
        """Run ``work`` once per idempotency key.

        The key is claimed in the booking's own transaction, so a duplicate
        waits for the first request and replays its answer. A refusal is an
        answer too: the work is rolled back to a savepoint, and the key commits
        with the error.
        """

        async def attempt() -> V:
            async with self._uow.begin(actor=caller.name, reason=op) as store:
                key = caller.idempotency_key
                if key is not None:
                    digest = _digest(op, request)
                    stored = await store.claim_key(caller.client_id, key, digest)
                    if stored is not None:
                        if stored.request_hash != digest:
                            raise BookingError(
                                Code.IDEMPOTENCY_KEY_REUSED,
                                "this Idempotency-Key was used for another request",
                            )
                        return _replay(stored.response, result_type)
                refusal: BookingError | None = None
                try:
                    async with store.savepoint():
                        result = await work(store)
                except BookingError as exc:
                    refusal = exc
                if key is not None:
                    answer = (
                        {"error": [refusal.code, refusal.message, refusal.details]}
                        if refusal
                        else {"ok": result.model_dump(mode="json")}
                    )
                    await store.save_response(caller.client_id, key, answer)
            if refusal:
                raise refusal
            return result

        outcome = "error"
        try:
            result = await retry_deadlocks(attempt)
            outcome = "ok"
        except (BookingError, PlatformError) as exc:
            outcome = str(exc.code)
            raise
        else:
            return result
        finally:
            metrics.requests.add(1, {"op": op, "outcome": outcome})


def _digest(op: str, request: tuple[BaseModel | UUID, ...]) -> bytes:
    parts = [
        part.model_dump_json() if isinstance(part, BaseModel) else str(part)
        for part in request
    ]
    return hashlib.sha256("\n".join([op, *parts]).encode()).digest()


def _replay[V: BaseModel](response: dict[str, object], result_type: type[V]) -> V:
    if "error" in response:
        code, message, details = response["error"]  # ty: ignore[not-iterable]
        raise BookingError(Code(code), message, **details)
    return result_type.model_validate(response["ok"])
