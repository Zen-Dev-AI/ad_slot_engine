# Drill: the capacity guard is removed

_2026-12-23. Raw result: [drill-guard](../../loadtest/results/drill-guard-20261223T220821Z.json)._

**Summary.** With the guard gone from the update that takes a break's seconds, nothing was oversold:
the database's `CHECK` refused every booking the guard should have refused. Buyers saw `500` instead
of `409 break_full`.

**Injected.** The line `AND b.booked_seconds + r.need <= b.capacity_seconds` deleted from
`store.py`, as a careless refactoring might. Then the hot-break load: 100 clients for one break with
room for 4, ten times.

| | Expected | Seen |
| --- | --- | --- |
| Oversells | 0 | 0 |
| Holds that succeed | 40 | 40 |
| The rest | `500` | 960 × `500` |
| Alert | "The API answers 500" | Fired within the 30 s we watched |

**Why nothing worse happened.** The rule exists twice. The guard gives a good answer;
`CHECK (booked_seconds BETWEEN 0 AND capacity_seconds)` makes the bad state impossible. The `23514` it
raises rolls back the whole transaction, with the hold and its events.

**Found on the way.** Preparing the drill showed that an unexpected error was answered in plain text,
unlike every other error. It's now a problem document with the code `internal_error` and no details.

**Kept from it.** `test_without_the_guard_the_check_still_stops_an_oversell` removes the guard the same
way on every run of the test suite.
