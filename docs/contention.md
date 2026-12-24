# Contention: what the locking options cost

The options are explained in [preventing oversells](../concepts/overselling.md).

_Measured 2026-12-23 on one laptop: Windows 11, Docker Desktop with 12 CPUs and 24 GB, Postgres 18
with default settings. Compare options with each other, not with other machines._

**Answer: keep ordered row locks (option A).** On the full booking flow the conditional update (C) and
the advisory lock (D) are no faster, and optimistic versions (B) are 15 times slower.

## The full booking flow

`just bench` runs [bench/contention.py](../bench/contention.py): each option takes the seconds, then
inserts a hold and a spot, with the separation constraint and the history trigger. 80 clients, median
of 3 rounds, raw rows in [bench/results/](../bench/results/).

| Option | Burst: 80 want the last :30 | Attempts | Sustained, one break | p50 | p99 |
| --- | --- | --- | --- | --- | --- |
| **A. Row lock** | 60 ms | 80 | **173/s** | 226 ms | 2,364 ms |
| B. Optimistic | 263 ms | 159 | 12/s | 5,646 ms | 9,473 ms |
| C. Conditional update | 64 ms | 80 | **174/s** | 380 ms | 1,563 ms |
| D. Advisory lock | 106 ms | 80 | **169/s** | 447 ms | 603 ms |

- Every burst booked exactly one spot and refused 79. In every sustained run the break's counter
  matched its spots.
- **B does the work and throws it away:** about 30 attempts per booking.
- **The p99s show who gets the lock next.** Row locks aren't first come, first served under this much
  pressure, so an unlucky client waits long; advisory locks queue in order. At real volumes (~40
  attempts per hot break in the worst rush) nobody waits that long, and `lock_timeout` cuts it at 2 s.

## The database alone

[bench/pgbench.py](../bench/pgbench.py) compares only the statement that takes the seconds, inside the
Postgres container: no Python, no network, no hold or spot. Mean of 2 rounds, raw output in
[loadtest/results/pgbench/](../loadtest/results/pgbench/).

| Clients on one break | Row lock | Conditional update | C is faster by |
| --- | --- | --- | --- |
| 1 | 381/s | 416/s | 9% |
| 32 | 337/s | 358/s | 6% |
| 80 | 278/s | 302/s | 9% |
| 1, `synchronous_commit=off` | 3,536/s | 11,400/s | 3.2 × |
| 32, `synchronous_commit=off` | 4,449/s | 21,130/s | 4.7 × |

**Why the two are so close: the lock is held during the commit.** A commit waits about 2.4 ms for the
disk, and the next client can't start before it ends. So one break can take about 400 updates a
second, whatever the locking. The row lock's extra round trips add only 0.2 ms to that.

Without the wait for the disk, those round trips are most of what is left, and C wins by 3 to 5 times.
That setting can lose confirmed bookings in a crash, so it's only here to show where the time goes.

**From the database alone to the full flow: 337/s → 173/s.** The hold and spot inserts, the exclusion
constraint and the trigger also run under the lock, each with a round trip from Python, and roughly
double the time it's held.
