# `booking/services/`

The use cases of the booking module: hold, confirm, release, cancel, bump, and offer a replacement. Each
one is a plain function that gets an open transaction (`store`) and either returns a result or raises a
`BookingError`. No SQL and no HTTP here.

The ideas are in [holds and expiry](../../../../concepts/holds-and-expiry.md) and
[preemption and makegoods](../../../../concepts/preemption-and-makegoods.md).

## Files

| File | What it does |
| --- | --- |
| `booking.py` | `Booking`, the service the API calls. Opens the transaction, handles the idempotency key, retries deadlocks |
| `holds.py` | Place, confirm, release, expire a hold; cancel a spot |
| `preemption.py` | Book over cheaper spots |
| `makegoods.py` | Offer, accept or reject a replacement |
| `planner.py` | Finds a replacement without a person |
| `events.py` | Builds the events; the store writes them to the outbox |
| `ports.py` | The interfaces the functions need. [`adapters/`](../adapters/README.md) implements them |
| `metrics.py` | The booking metrics |

The rules about who may bump whom are in `../domain/preemption.py`: pure functions, no database.

## Data flow

```text
Booking._write ─► begin transaction ─► claim idempotency key ─► savepoint
                                                                   │
  lock line ─► lock breaks ─► read clock ─► free expired holds ─► check rules
                                                                   │
  take seconds ─► write hold and spots ─► write events ◄───────────┘
                                                │
                        save the answer under the key ─► commit
```

A refusal rolls back to the savepoint, so only the stored answer is committed.

## Key code

### Lock, then look at the clock

From `holds.py`:

```python
ids = sorted(set(break_ids))
breaks = await store.lock_breaks(ids)
# ...
now, any_expired = await store.clock(ids)
# ...
if any_expired:
    await free_expired(store, ids, now)
    breaks = await store.lock_breaks(ids)  # already ours: re-reads the counters
```

`lock_and_reclaim` starts every hold, bump and offer. A wait for a lock can take longer than a hold has
left, so a time read before the lock could be wrong. The second `lock_breaks` waits for nobody; it only
reads the new numbers.

### Confirm asks the database

From `holds.py`:

```python
# Checked against the database clock, with the hold locked: exact.
if not await store.confirm_hold(hold_id):
    raise hold_expired()
```

The `UPDATE` behind it has `expires_at > clock_timestamp()` in its `WHERE`. The sweeper may be down for an
hour: a late confirm is still refused.

### One event per expired hold

From `holds.py`:

```python
expired = await store.expire_holds(hold_ids)
freed = await store.expire_spots(hold_ids, break_ids)
```

`expire_holds` returns only the holds that this call changed. A hold over two breaks may be freed in two
calls, and only the first one sends `hold.expired`.

### Who can be bumped

From `../domain/preemption.py`:

```python
if spot.status != "confirmed":
    return "held"
if spot.class_kind == "fixed":
    return "fixed"
if (spot.class_rank, spot.rate_cents) >= (line.class_rank, line.rate_cents):
    return "class_or_rate_not_lower"
if spot.class_kind == "with_notice" and now > spot.airs_at - spot.notice:
    return "inside_notice"
return None
```

It returns the reason, not just yes or no, so the API can say what blocked a bump. Python compares the
pair from left to right: class first, and the rate only when the classes are equal.

### Trying one break at a time

From `planner.py`:

```python
try:
    # A refused try rolls back to here, which also frees its locks. So
    # only one break is locked at a time, and any order is safe.
    async with store.savepoint():
```

The candidates come in order of air time, not of id, so locking several at once would break the global
lock order.

## Not obvious from the code

- **A bump never creates a hold.** A hold that expired later would have thrown out a paid spot for free.
- **Competitors go first, even when there is room.** Two of them can't share a break at all.
- **A hold is cut short by its break.** `expires_at` is at most the earliest air time, so the confirm check
  also covers "already aired".
- **A makegood's hold can't be confirmed directly.** `check_active` compares the purpose; only accepting the
  offer confirms it.
- **The planner reads the spot again.** The event may be late, and somebody may have made an offer by hand.
- **A bumped spot still counts for its week**, because the buyer is owed a replacement. The replacement
  itself doesn't count.

## Try it

In `../domain/preemption.py`, change `>=` to `>` in the class and rate comparison. A spot of the same class
and price can now be bumped. Which tests notice, and would the database have let it through? Then run:

```sh
uv run pytest tests/unit/test_preemption.py
```

The case with an equal class and rate fails. The database would also refuse it: the `CHECK`
`spots_preemption_order` wants the new spot to be strictly higher. Undo it with
`git restore src/ad_sales/booking/domain/preemption.py`.
