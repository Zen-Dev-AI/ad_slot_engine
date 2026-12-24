# `booking/adapters/`

The SQL of the booking module. This is where an oversell is prevented, so most of the comments are here too.
The idea behind it is in [preventing oversells](../../../../concepts/overselling.md).

## Files

| File | What it does |
| --- | --- |
| `locks.py` | Every row lock. `FOR UPDATE` appears nowhere else, and a test checks that |
| `store.py` | `PgStore`: all writes, the outbox and inbox rows, idempotency keys. `PgUnitOfWork`: the transaction |
| `queries.py` | Reads that need no lock: orders, spots, history, reference data |
| `maintenance.py` | What the worker needs: invariant checks, gauges, purging |

## Data flow

The write path of a break's seconds. Every hold, bump and offer goes through it:

```text
lock the breaks, in id order          locks.BREAKS
read the clock once                   store.clock
give back expired seconds             store.expire_holds, expire_spots
take the new seconds, if they fit     store.add_seconds       ─ no row back ─► 409 break_full
insert the spots                      store.insert_spots      ─ 23P01 ───────► 409 separation_conflict
```

## Key code

### The lock

From `locks.py`:

```sql
FROM booking.breaks
WHERE id = ANY(:ids)
ORDER BY id
FOR UPDATE
```

`ORDER BY id` is the important line. Two requests for the same breaks lock them in the same order, so they
can't wait for each other.

### The guarded update

From `store.py`:

```sql
UPDATE booking.breaks b SET booked_seconds = b.booked_seconds + r.need
FROM (SELECT break_id, sum(seconds)::int AS need
      FROM unnest(CAST(:ids AS uuid[]), CAST(:seconds AS int[]))
           AS x(break_id, seconds)
      GROUP BY break_id) r
WHERE b.id = r.break_id
  AND b.booked_seconds + r.need <= b.capacity_seconds
RETURNING b.id
```

The seconds are summed per break first. `UPDATE … FROM` applies only one joined row per target row, so
without the `GROUP BY`, a request that names a break twice would pay for one spot and get two. A break
that doesn't come back in `RETURNING` was full.

### Two competitors for a moment

From `store.py`:

```python
await self.conn.execute(
    text("SET CONSTRAINTS booking.spots_separation DEFERRED")
)
await self.insert_spots(line, new, None)
```

A bumped spot records who bumped it, so the new spot must exist first. For a moment both are in the break,
and the separation constraint would refuse that. It's switched back to `IMMEDIATE` a few lines later, so a
real conflict shows up there and not at `COMMIT`.

### The key waits for its twin

From `store.py`:

```sql
INSERT INTO booking.idempotency_keys AS k
    (client_id, key, request_hash, expires_at)
VALUES (:client_id, :key, :hash, clock_timestamp() + interval '24 hours')
ON CONFLICT (client_id, key) DO UPDATE
```

If the same request arrives twice at once, the second `INSERT` waits until the first transaction ends, and
then replays its answer. The key is in the booking's own transaction, so there is no "in progress" state to
clean up after a crash.

### The inbox

From `store.py`:

```sql
INSERT INTO booking.inbox (consumer, message_id) VALUES (:consumer, :id)
ON CONFLICT DO NOTHING
```

The same trick for events: no row inserted means this message was handled before.

## Not obvious from the code

- **The clock is a separate query.** Inside the locking `SELECT` it would be read before the wait for the
  lock.
- **`OFFSET 0` in `clock` is there on purpose.** It keeps Postgres from calling `clock_timestamp()` twice.
- **Constraint errors are answers.** `_refusal` turns the ones a buyer can cause into a 409. Any other is a
  bug and becomes a 500.
- **The capacity `CHECK` is not in that list.** The guard should have caught it, so reaching it is a bug.
- **History rows aren't written here.** Triggers do that; the unit of work only passes who and why.
- **Queries are cached by their text.** The set of texts is fixed, because values are always parameters.

## Try it

Delete the line `AND b.booked_seconds + r.need <= b.capacity_seconds` from `add_seconds`. Will a full break be
oversold, and what will the buyer see? Then run:

```sh
uv run pytest tests/integration/test_holds.py tests/integration/test_api.py
```

Nothing is oversold: the `CHECK` on `breaks` refuses it. But the buyer gets a 500 instead of a clear "full",
so tests that expect `break_full` fail. The [drill](../../../../docs/postmortems/guard-removed.md) did the
same under load. Undo it with `git restore src/ad_sales/booking/adapters/store.py`.
