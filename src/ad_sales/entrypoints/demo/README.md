# `entrypoints/demo/`

Two pages that show the booking API to people. They exist only when `ADS_ENV=dev`. With `just dev` and
`just worker` running:

- http://localhost:8010/demo: hold, confirm, bump, answer an offer, and send 100 buyers at once.
- http://localhost:8010/demo/how-it-works: why it happens, with measured times.

## Files

| File | What it does |
| --- | --- |
| `__init__.py` | The routes: the static files, the rush, and the path of an event |
| `timing.py` | Notes when each request of a rush waited, and for what |
| `index.html` | The booking page |
| `how-it-works.html` | Contention, bumping and makegoods, step by step |
| `shared.js`, `shared.css` | Calls to the API, small helpers, colours |

No build step and no framework: the browser runs these files as they are.

## Data flow

```text
page ─► /v1/booking/…          like any client, with the development keys
page ─► POST /demo/rush        100 holds at once, through the real booking service
page ─► GET /demo/events/{id}  what the outbox and inbox know about one bumped spot
```

## Key code

### Why the burst starts on the server

From `__init__.py`:

```python
await asyncio.gather(*(ask(buyer) for buyer in buyers))
```

A browser opens about 6 connections to one server, so 100 clicks from a page would arrive in small groups.
Here all 100 start together. They skip HTTP, but use the same service, transactions and locks as the API.

### Measuring without touching the booking code

From `timing.py`:

```python
event.listen(sync, "before_cursor_execute", _before)
event.listen(sync, "after_cursor_execute", _after)
event.listen(sync, "rollback_savepoint", _refused)
```

SQLAlchemy calls these for every statement. The first statement means "got a connection", the end of the
locking `SELECT` means "got the lock", and the rollback to the savepoint means "refused, lock free again".

### Which request is this?

From `timing.py`:

```python
current: ContextVar[Timing | None] = ContextVar("demo_timing", default=None)
```

100 requests share the engine and its hooks. Each buyer is its own task, and a task has its own copy of the
context, so every hook finds the right `Timing`. A normal request has none and is skipped.

### Recognising the locking query

From `timing.py`:

```python
LOCK_BREAKS = locks.BREAKS.text.partition(":")[0]
```

It compares with the real query from `locks.py`, up to its first parameter, because the driver rewrites
those. Writing the SQL here again would also fail the test that allows row locks in `locks.py` only.

## Not obvious from the code

- **The page writes real bookings** to the development database. The rush holds end after 60 seconds.
- **The same 100 order lines are used every time.** Their idempotency keys are fixed, so a second rush gets
  the lines of the first.
- **A refusal is quicker than a booking for the others in the queue.** It frees the lock first and then saves
  its answer. A booking keeps the lock until its commit.
- **The end of a lock is seen a little late**, because the time is taken in the app after the database's
  answer.
- **File types are written down in `FILES`.** Windows can give `.js` another type, and then the browser refuses
  to run it.

## Try it

In `timing.py`, delete the line that listens to `after_cursor_execute`. The bookings stay correct. What would the
page say about who had the lock? Then run:

```sh
uv run pytest tests/integration/test_demo.py
```

Nobody ever gets the lock, as far as the page knows, so there are no times to compare and the rush test fails.
Undo it with `git restore src/ad_sales/entrypoints/demo/timing.py`.

Then try the line for `rollback_savepoint` instead. The test passes, but the picture is wrong: refused buyers seem
to keep the lock while they save their answer. The test allows some overlap, so only the chart shows it.
