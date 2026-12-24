# Drill: a migration locks `breaks`

_2026-12-23. Raw result: [drill-migration](../../loadtest/results/drill-migration-20261223T221420Z.json)._

**Summary.** One `ALTER TABLE` that takes milliseconds stopped all bookings for seconds, because it had to
wait behind a report. The drill also showed that **our own protection was set wrong**: migrations gave up
after 3 s, later than the bookings behind them, and weren't tried again. Now they give up after 500 ms
and `ads migrate` retries.

**What happens.** `ALTER TABLE` needs a lock that conflicts with everything, also with reads. A report
that has only *read* the table holds a lock until its transaction ends. The migration waits for the
report, and **every later booking waits behind the migration**, although it doesn't conflict with the
report.

**The load.** 50 holds and 25 avails reads a second. At 4 s a report reads `breaks` and stays open for 8 s;
at 5 s the migration adds a column. The same three times:

| Migration | Holds that failed | Slowest probe | Migration applied |
| --- | --- | --- | --- |
| No `lock_timeout` | 225 of 850 | 3.8 s | After 6.8 s |
| Gives up after 3 s, one try (**what we had**) | 43 of 851 | 2.7 s | **Never** |
| Gives up after 500 ms, retried (**now**) | **0 of 851** | 0.53 s | After 7.4 s, 6th try |

**Root cause.** Two timeouts chosen apart from each other. A booking gives up on a lock after 2 s, so a
migration that queues for 3 s makes bookings fail before it stops itself. The design asked for a retry,
but the code didn't have one.

**Fixed**

- `LOCK_TIMEOUT` in `migrations/env.py` is 500 ms. A booking waits at most about that long per try.
- `ads migrate` tries up to 60 times, with a pause in which the waiting bookings get through. Each
  revision commits on its own, so a new try goes on where the last one stopped.
- The one concurrent index got its own revision: `CONCURRENTLY` can't run in a transaction, so a failure
  halfway would have left a revision applied but not recorded.
- Squawk checks the SQL of every migration in `just check`.

**Kept from it.** `test_a_migration_waits_for_a_report_without_blocking_bookings`. It checks the retry.
`test_a_migration_gives_up_well_before_a_booking` checks the length of the timeout: at most half of what a
booking waits.

**Still true.** Bookings do wait, up to half a second per try. And a transaction that stays open for longer
than all the tries together stops the migration, on purpose: then someone should look at that transaction.
