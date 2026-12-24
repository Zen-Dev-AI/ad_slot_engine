"""Refusals: the request was understood and the answer is no."""

from enum import StrEnum
from typing import Any


class Code(StrEnum):
    NOT_FOUND = "not_found"
    VALIDATION_FAILED = "validation_failed"
    IDEMPOTENCY_KEY_REUSED = "idempotency_key_reused"
    BREAK_FULL = "break_full"
    BREAK_AIRED = "break_aired"
    BREAK_OUTSIDE_LINE = "break_outside_line"
    SEPARATION_CONFLICT = "separation_conflict"
    POSITION_TAKEN = "position_taken"
    SPOTS_PER_WEEK_EXCEEDED = "spots_per_week_exceeded"
    PREEMPTION_NOT_POSSIBLE = "preemption_not_possible"
    OFFER_EXISTS = "offer_exists"
    HOLD_EXPIRED = "hold_expired"
    INVALID_STATE = "invalid_state"


class BookingError(Exception):
    """One type with a stable code, so a stored refusal can be replayed.

    ``details`` holds JSON values a person or an agent can act on.
    """

    retryable = False  # the same request would be refused again

    def __init__(self, code: Code, message: str, **details: Any) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details
