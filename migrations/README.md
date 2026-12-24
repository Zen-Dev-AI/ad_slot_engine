# `migrations/`

The database schema, as Alembic revisions written in SQL, and what makes them safe to run while people are
booking. The idea is in [safe migrations](../concepts/safe-migrations.md).

## Files

| File | What it does |
| --- | --- |
| `versions/…_0001` | The schema `booking` |
| `versions/…_0002` | The core tables, constraints, history triggers and grants, and the `btree_gist` extension |
| `versions/…_0003` | Makegood offers |
| `versions/…_0004` | Outbox and inbox |
| `versions/…_0005` | The index behind the makegood backlog |
| `env.py` | How a migration connects: one at a time, with a short lock timeout |
| `lint.py` | Writes each revision's SQL to a file and checks it with Squawk |

The retries are in `src/ad_sales/entrypoints/migrations.py`, behind `just migrate`.

## Data flow

```text
just migrate ─► upgrade() ─► env.py: advisory lock, lock_timeout 500 ms ─► revision, commit ─► next one
                   ▲                                    │
                   └── pause, bookings get through ◄────┘ table is busy (55P03), up to 60 tries
```

## Key code

### Give up before the bookings do

From `env.py`:

```python
LOCK_TIMEOUT = "500ms"
```

While a migration waits for a table, every later booking waits behind it. A booking gives up after 2 seconds,
so the migration has to give up well before that.

### Then try again

From `src/ad_sales/entrypoints/migrations.py`:

```python
if sqlstate(exc) != "55P03" or attempt == attempts:
    raise
```

Only a lock timeout is tried again. A real error in a migration stops at once.

### An index without blocking writes

From `versions/20261223_0005_makegood_backlog_index.py`:

```python
with op.get_context().autocommit_block():
    # A failed CONCURRENTLY leaves an invalid index with this name behind.
    op.execute("DROP INDEX CONCURRENTLY IF EXISTS booking.spots_preempted")
```

`CONCURRENTLY` can't run in a transaction, so it's alone in its revision. Together with other changes, a
failure halfway would leave them applied but not recorded.

### A rule on one row

From `versions/20261223_0002_booking_core.py`:

```sql
CONSTRAINT spots_separation EXCLUDE USING gist (
    break_id WITH =, product_category_id WITH =, advertiser_id WITH <>
) WHERE (status IN ('held', 'confirmed')) DEFERRABLE INITIALLY IMMEDIATE
```

Read it as: no two live spots with the same break, the same category and different advertisers. It works
because spots copy the category and advertiser from their order.

### History that can't be faked

From `versions/20261223_0002_booking_core.py`:

```sql
CREATE TRIGGER spots_insert_history AFTER INSERT ON spots
    REFERENCING NEW TABLE AS new_rows
    FOR EACH STATEMENT EXECUTE FUNCTION record_spot_insert();
```

The function runs with its owner's rights. The app's role can cause a history row, but can't write, change or
delete one.

## Not obvious from the code

- **The migrations run as the owner, the app as `ads_app`.** That role has no `UPDATE` right on the terms of
  orders, lines or break times, so the copies on spots can't go stale.
- **Each revision commits on its own**, so a new try goes on where the last one stopped.
- **Two migrations at once take turns**, through an advisory lock on the session.
- **An `UPDATE` right on `order_lines (id)`** looks odd. Locking a row with `FOR UPDATE` needs the right to
  update something in it.
- **Squawk is told that the lock timeout exists.** It can't see `env.py`, so `.squawk.toml` switches that rule
  off.

## Try it

In `versions/20261223_0005_makegood_backlog_index.py`, delete `CONCURRENTLY` from the `CREATE INDEX` statement
only. The migration would still work and give the same index. Why should it not be merged? Then run:

```sh
uv run python -m migrations.lint
```

Squawk refuses it: building the index the normal way blocks every write to `spots` until it's done. Undo it with
`git restore migrations/versions`.

Then set `LOCK_TIMEOUT` in `env.py` to `"3s"`, the setting that stopped bookings in the
[drill](../docs/postmortems/migration-lock.md). Squawk has nothing against it, and the integration tests still
pass, because they check that a migration is tried again and not how long bookings wait behind it. A unit test
compares the two timeouts instead:

```sh
uv run pytest tests/unit/test_migration_lint.py
```

It fails when the migration waits longer than half as long as a booking does. Undo it with
`git restore migrations/env.py`.
