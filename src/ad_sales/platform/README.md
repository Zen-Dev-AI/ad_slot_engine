# `platform/`

What every module needs and none of them owns: the database engine, the outbox relay, the queue, the
consumer runner, periodic loops, HTTP middleware, settings and telemetry. It knows nothing about bookings.

This page is about the background work. The idea behind it is in
[outbox and inbox](../../../concepts/outbox-and-inbox.md).

## Files

| File | What it does |
| --- | --- |
| `outbox.py` | `OutboxRelay`: sends committed events to the queue |
| `queue.py` | The SQS client: publisher, queue, dead-letter queue |
| `consumer.py` | Hands one message at a time to a handler, and decides about failures |
| `loops.py` | Runs a function again and again, in one process at a time |
| `db.py` | The engine, transactions with timeouts, deadlock retries |
| `errors.py` | Technical failures. Each type says if a retry can help |
| `config.py` | `Settings`, from `ADS_*` variables, checked together at startup |
| `http.py`, `health.py` | Request ids, time and size limits, problem documents, health checks |
| `logs.py`, `telemetry.py`, `tracing.py` | Logs, metrics, traces |
| `aio.py` | The event loop, because psycopg doesn't work with Windows' default one |

The inbox isn't here: its row must be in the booking's transaction, so it's in
[`booking/adapters/`](../booking/adapters/README.md).

## Data flow

```text
booking transaction ─► outbox row
                          │  relay: read, publish, mark
                          ▼
                        queue ─► consumer ─► handler (inbox row + effect, one transaction)
                          ▲          │
        retryable: later ─┘          ├─ ok ─────────────► delete the message
                                     └─ not retryable ──► dead-letter queue
```

## Key code

### Finding events without a cursor

From `outbox.py`:

```sql
SELECT id, type, event, created_at FROM booking.outbox
WHERE published_at IS NULL ORDER BY id LIMIT :limit
```

A relay that remembers "the last id I sent" loses events: a slow transaction can commit a smaller id later.
Asking for everything unpublished finds it.

### No transaction while talking to the queue

From `outbox.py`:

```python
# No transaction is open while we talk to the queue.
slots = asyncio.Semaphore(IN_FLIGHT)
```

A slow queue would otherwise keep a database transaction open. The price: a crash after publishing and
before marking sends the event again, and the inbox drops the copy.

### One lock per loop

From `loops.py`:

```python
got = await self._conn.scalar(
    text("SELECT pg_try_advisory_lock(:key)"), {"key": lock_key(name)}
)
```

Each worker process has one connection only for these locks. If the process dies, the connection closes, the
lock is free and another process takes the loop over.

### The error decides about the retry

From `consumer.py`:

```python
if is_retryable(exc) or isinstance(exc, TimeoutError):
    seconds = retry_delay(message.receives)
```

An error type declares `retryable` once, in `errors.py`, and the runners only ask. An unknown error counts as
not retryable: trying a bug again doesn't fix it.

## Not obvious from the code

- **The loop lock saves work, it isn't a safety rule.** Two copies can overlap for a moment, so every loop
  must be correct even then.
- **An event nobody wants counts as sent.** Only `booking.spot.preempted.v1` has a consumer today. The other
  events are marked as published without reaching a queue.
- **The consumer can be faster than the relay's own note.** `received_at` in the inbox may be a little
  earlier than `published_at` in the outbox.
- **Dead-lettering sends first and deletes second.** A crash in between leaves two copies, not none.
- **A failing loop slows down**, up to 30 seconds between tries, and starts at full speed again after one
  success.
- **A deadlock is retried but logged as an error.** The lock order should make it impossible.

## Try it

In `outbox.py`, comment out the line `await conn.execute(MARK, {"ids": sent})` and put `pass` in its place.
How often is an event sent now, and how many offers does a bumped buyer get? Then run:

```sh
uv run pytest tests/integration/test_outbox.py
```

The relay sends every event again in each round, so tests about "published once" fail. The test
`test_a_crash_before_marking_takes_effect_once` is close to the same situation, and shows why the buyer would
still get one offer: the inbox drops the copies. Undo it with `git restore src/ad_sales/platform/outbox.py`.
