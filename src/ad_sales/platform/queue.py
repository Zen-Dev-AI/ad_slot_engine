"""Messages, and the SQS-compatible queues they go through.

Locally that is ElasticMQ. ``Publisher`` and ``Queue`` are what the relay and the
consumer runner need; the SQS classes implement them.
"""

import json
from collections.abc import AsyncGenerator, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, Protocol
from uuid import UUID

from ad_sales.platform.config import Settings

BATCH = 10  # SQS's maximum


@dataclass(frozen=True, slots=True)
class Message:
    """An event on its way out."""

    id: UUID
    type: str
    body: dict[str, Any]


@dataclass(frozen=True, slots=True)
class Received:
    receipt: str
    body: str
    receives: int  # how many times it was handed out, this one included


class Publisher(Protocol):
    async def publish(self, messages: Sequence[Message]) -> set[UUID]:
        """Send up to ``BATCH`` messages. Returns those that arrived."""
        ...


class Queue(Protocol):
    async def receive(self) -> Received | None: ...
    async def delete(self, message: Received) -> None: ...
    async def retry_in(self, message: Received, seconds: int) -> None: ...
    async def dead_letter(self, message: Received) -> None: ...
    async def dlq_depth(self) -> int: ...


@asynccontextmanager
async def sqs_client(settings: Settings) -> AsyncGenerator[Any]:
    from aiobotocore.config import AioConfig  # noqa: PLC0415 (slow import)
    from aiobotocore.session import get_session  # noqa: PLC0415

    async with get_session().create_client(
        "sqs",
        region_name=settings.queue_region,
        endpoint_url=settings.queue_endpoint_url,
        aws_access_key_id=settings.queue_access_key.get_secret_value(),
        aws_secret_access_key=settings.queue_secret_key.get_secret_value(),
        # No retries in here: the relay and the consumer runner decide.
        config=AioConfig(
            connect_timeout=2,
            read_timeout=settings.queue_wait_s + 3,
            retries={"total_max_attempts": 1},
        ),
    ) as client:
        yield client


class SqsQueues:
    """Looks up queue URLs once."""

    def __init__(self, client: Any) -> None:
        self.client = client
        self._urls: dict[str, str] = {}

    async def url(self, name: str) -> str:
        if name not in self._urls:
            found = await self.client.get_queue_url(QueueName=name)
            self._urls[name] = found["QueueUrl"]
        return self._urls[name]


class SqsPublisher:
    """Sends each event type to the queue of the consumer that wants it.

    A type nobody subscribed to counts as sent: there is no one to tell.
    """

    def __init__(self, queues: SqsQueues, subscriptions: Mapping[str, str]) -> None:
        self.queues = queues
        self.subscriptions = subscriptions

    async def publish(self, messages: Sequence[Message]) -> set[UUID]:
        by_queue: dict[str, list[Message]] = {}
        sent = set()
        for message in messages:
            if queue := self.subscriptions.get(message.type):
                by_queue.setdefault(queue, []).append(message)
            else:
                sent.add(message.id)
        for queue, wanted in by_queue.items():
            answer = await self.queues.client.send_message_batch(
                QueueUrl=await self.queues.url(queue),
                Entries=[
                    {"Id": str(m.id), "MessageBody": json.dumps(m.body)} for m in wanted
                ],
            )
            sent |= {UUID(entry["Id"]) for entry in answer.get("Successful", [])}
        return sent


class SqsQueue:
    """One consumer's queue and its dead-letter queue."""

    def __init__(self, queues: SqsQueues, name: str, settings: Settings) -> None:
        self.queues = queues
        self.name = name
        self.settings = settings

    async def _call(self, method: str, **params: Any) -> Any:
        url = await self.queues.url(self.name)
        return await getattr(self.queues.client, method)(QueueUrl=url, **params)

    async def receive(self) -> Received | None:
        answer = await self._call(
            "receive_message",
            MaxNumberOfMessages=1,
            WaitTimeSeconds=self.settings.queue_wait_s,
            VisibilityTimeout=self.settings.queue_visibility_timeout_s,
            MessageSystemAttributeNames=["ApproximateReceiveCount"],
        )
        for message in answer.get("Messages", []):
            count = message.get("Attributes", {}).get("ApproximateReceiveCount", 1)
            return Received(message["ReceiptHandle"], message["Body"], int(count))
        return None

    async def delete(self, message: Received) -> None:
        await self._call("delete_message", ReceiptHandle=message.receipt)

    async def retry_in(self, message: Received, seconds: int) -> None:
        await self._call(
            "change_message_visibility",
            ReceiptHandle=message.receipt,
            VisibilityTimeout=seconds,
        )

    async def dead_letter(self, message: Received) -> None:
        # Send first: a crash in between leaves two copies, not none.
        await self.queues.client.send_message(
            QueueUrl=await self.queues.url(f"{self.name}-dlq"), MessageBody=message.body
        )
        await self.delete(message)

    async def dlq_depth(self) -> int:
        answer = await self.queues.client.get_queue_attributes(
            QueueUrl=await self.queues.url(f"{self.name}-dlq"),
            AttributeNames=["ApproximateNumberOfMessages"],
        )
        return int(answer["Attributes"]["ApproximateNumberOfMessages"])
