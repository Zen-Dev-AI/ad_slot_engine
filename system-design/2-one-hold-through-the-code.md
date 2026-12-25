# One hold through the code

The booking module, seen through one request: a buyer holds 30 seconds in a break. For the ideas, read
[one request](../concepts/one-request.md) and [preventing oversells](../concepts/overselling.md) first.
This page shows the lines that matter, in the order they run.

## The parts

All of them are in `src/ad_sales/booking/`.

| Part | Its question |
| --- | --- |
| `api/` | Who are you, and is this request valid? |
| [`services/`](../src/ad_sales/booking/services/README.md) | What has to happen, and in what order? |
| `domain/` | Who may bump whom? Rules without a database |
| [`adapters/`](../src/ad_sales/booking/adapters/README.md) | Which rows are read, locked and written? |
| `loops/`, `consumers/` | What happens without a request? |
| `public.py` | What may other modules use? |
| `wiring.py` | Which piece is connected to which? |

## Data flow

```text
JSON            {order_line_id, spots: [{break_id}], ttl_seconds}
   ▼ public.py
PlaceHold       checked, or 422
   ▼ services/holds.py
Line, Break     the buyer's terms; 0 of 120 seconds booked
   ▼ adapters/store.py
rows            break +30 · hold · spot · history · outbox · stored answer
   ▼ COMMIT
HoldView        201 {id, status, expires_at, spots}
```

A refusal takes another way out:

```text
no room ─► BookingError ─► back to the savepoint ─► store the refusal ─► COMMIT ─► 409 break_full
```

## Step by step

### 1. The door

From `src/ad_sales/booking/api/routes.py`:

```python
async def place_hold(
    command: PlaceHold, caller: BookerDep, service: Service
) -> HoldView:
    return await service.place_hold(caller, command)
```

One line, but the arguments do a lot. FastAPI builds them before the function runs: `PlaceHold` checks the JSON,
and `BookerDep` checks the API key, the role and that there is an `Idempotency-Key`. A bad request never
reaches the service and never opens the booking transaction.

### 2. The wrapper around every write

From `src/ad_sales/booking/services/booking.py`:

```python
async with self._uow.begin(actor=caller.name, reason=op) as store:
    key = caller.idempotency_key
    if key is not None:
        digest = _digest(op, request)
        stored = await store.claim_key(caller.client_id, key, digest)
        # ...
    refusal: BookingError | None = None
    try:
        async with store.savepoint():
            result = await work(store)
    except BookingError as exc:
        refusal = exc
```

`work` is the use case, here `holds.place_hold`. Leaving the `async with` commits.

There are two layers of "undo", and they mean different things:

| Undo | When | What stays |
| --- | --- | --- |
| Back to the savepoint | A normal "no", such as a full break | The key and the refusal, so a retry gets the same answer |
| The whole transaction | A bug, a timeout, a lost connection | Nothing, so a retry starts fresh |

That's the reason for the savepoint. Without it, a refusal couldn't be stored, because storing it and undoing the
booking would be the same transaction.

`_digest` protects against a mistake by the caller: the same key with a different request is refused, instead of
getting the answer to the old one.

### 3. The rules, in order

From `src/ad_sales/booking/services/holds.py`:

```python
line = await lock_line(store, command.order_line_id)
breaks, now = await lock_and_reclaim(store, [s.break_id for s in command.spots])
await check_line_allows(store, line, [breaks[s.break_id] for s in command.spots])
return await hold_spots(
```

Lock, check, write. The order of these lines is the design:

- **The line is locked first** because "at most 5 spots a week" is counted across breaks. Two requests for the same
  line and different breaks would otherwise both count 4.
- **The breaks come second.** From here on, everybody else who wants them waits.
- **The checks come after the locks.** A check before the lock could be out of date by the time of the write.

### 4. Take the seconds, then write

From `src/ad_sales/booking/services/holds.py`:

```python
fitted = await store.add_seconds([(s.break_id, line.length_seconds) for s in spots])
if full := breaks.keys() - fitted:
```

`add_seconds` returns the breaks that had room, and whatever is missing was full. One full break refuses the whole
hold: all or nothing. The SQL is in [`adapters/`](../src/ad_sales/booking/adapters/README.md#the-guarded-update).

Then the hold, its spots and the event are written:

From `src/ad_sales/booking/services/holds.py`:

```python
await store.insert_hold(hold)
# ...
await store.insert_spots(line, new, hold)
view = await hold_view(store, hold)
await store.emit(events.hold_placed(view))
```

`emit` sends nothing. It writes a row to the outbox, in this transaction.

### 5. A refusal by the database

From `src/ad_sales/booking/adapters/store.py`:

```python
if constraint == "spots_separation":
    return BookingError(
        Code.SEPARATION_CONFLICT,
        "a competitor in the same product category is already in the break",
    )
```

Nothing in `holds.py` looks for competitors. The insert simply fails, and the name of the constraint tells which
rule it was. So a check can't be forgotten, and the buyer still gets a readable answer.

## Not obvious from the code

- **The first wait may be before any row lock.** Two copies of one request meet at `claim_key`: the second waits
  there until the first has committed, and then returns its answer.
- **The use cases never commit.** They get an open transaction. That's why the worker can use `hold_spots` for a
  replacement, together with its inbox row, in one transaction of its own.
- **A refused booking also undoes its cleanup.** Expired seconds that it gave back are taken again by the rollback.
  The sweeper or the next booking frees them.
- **The history row has no line of code here.** A trigger writes it, with the `actor` and `reason` from `begin`.
- **`services/` never imports `adapters/`.** It knows only the interfaces in `ports.py`, and a test of the imports
  keeps it that way.

## Try it

Before opening the answer: the savepoint is removed, and a refused hold rolls back the whole transaction. What does
a buyer see who sends the same request again after a refusal?

<details>
<summary>Answer</summary>

The key was rolled back too, so the request runs again as if it were new. Someone may have released seconds in the
meantime, and now it succeeds. A client that already told its user "refused" has a booking it doesn't expect.

</details>
