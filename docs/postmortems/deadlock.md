# Drill: breaks are locked in no fixed order

_2026-12-23. Raw result: [drill-deadlock](../../loadtest/results/drill-deadlock-20261223T221027Z.json)._

**Summary.** Replacing `ORDER BY id` by `ORDER BY random()` in the lock query made bookings of the same
breaks deadlock. Correctness held; availability didn't: 2 of 500 holds succeeded. With the order back,
the same load gives no deadlocks.

**The load.** 100 clients, each holding the same 100 breaks, five times: the worst case for lock order.

| | Random order | Ordered |
| --- | --- | --- |
| Deadlocks counted by Postgres | 90 | **0** |
| Holds that succeed, of 500 | 2 | 483 |
| `503` | 498 | 17 |
| Slowest hold | 14.2 s | 3.7 s |
| Oversells | 0 | 0 |

**Why so bad.** Postgres looks for a deadlock only after 1 s of waiting (`deadlock_timeout`). Until then
the two transactions keep up to 100 locks each, so everyone else queues and runs into the 2 s
`lock_timeout` or finds the connection pool empty. Our retries add to the queue. A deadlock's cost is
mostly in the requests around it.

**Detected by** the alert "A deadlock was retried", which fires on the first one: the normal number is
zero. (The run also lists "The API answers 500": left over from the drill before it, whose errors were
still inside that alert's 5-minute window.)

**What we keep.** Row locks are taken only in `locks.py`, in one order; a test fails if `FOR UPDATE`
appears elsewhere. `test_without_the_lock_order_they_do` proves that the test for "no deadlocks" can
fail.
