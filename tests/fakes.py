"""In-memory stand-ins for the queue."""

from collections.abc import Sequence
from uuid import UUID

from ad_sales.platform.queue import Message, Received


class FakePublisher:
    def __init__(self) -> None:
        self.sent: list[Message] = []
        self.refuse: set[str] = set()  # event types
        self.down = False

    async def publish(self, messages: Sequence[Message]) -> set[UUID]:
        if self.down:
            raise ConnectionRefusedError
        accepted = [m for m in messages if m.type not in self.refuse]
        self.sent += accepted
        return {m.id for m in accepted}


class FakeQueue:
    def __init__(self, *bodies: str) -> None:
        self.waiting = [Received(str(i), body, 1) for i, body in enumerate(bodies)]
        self.log: list[tuple[str, str]] = []

    async def receive(self) -> Received | None:
        return self.waiting.pop(0) if self.waiting else None

    async def delete(self, message: Received) -> None:
        self.log.append(("deleted", message.receipt))

    async def retry_in(self, message: Received, seconds: int) -> None:
        self.log.append(("retried", message.receipt))

    async def dead_letter(self, message: Received) -> None:
        self.log.append(("dead", message.receipt))

    async def dlq_depth(self) -> int:
        return sum(what == "dead" for what, _ in self.log)
