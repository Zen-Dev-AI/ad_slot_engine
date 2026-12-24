# Safe migrations

Adding a column takes a few milliseconds. It can still stop every booking for seconds.

## The line behind the lock

Changing a table needs a lock that nobody else may share, not even readers. Now think of three visitors:

1. A long report is reading the table.
2. The migration wants its lock, so it waits for the report.
3. Bookings arrive. They would get along fine with the report, but the migration is before them in the line, so
   **they wait too.**

The change itself is quick. The waiting is the outage.

## Give up early, try again

- **A short time limit for the lock.** The migration leaves the line after a moment, and the bookings behind it
  go through.
- **Another try after a pause.** Sooner or later the report is done.

The limit must be well below the time a booking is willing to wait. This project once had both parts wrong: the
migration waited longer than the bookings and never tried again.
[A drill](../docs/postmortems/migration-lock.md) found it.

## Changes that don't need the strong lock

| Instead of | Do |
| --- | --- |
| Creating an index the normal way, which blocks writes | Build it **concurrently**. It takes longer, but nobody waits |
| Adding a rule that checks all old rows at once | Add it as **not valid** first, then validate it in a second step |
| Renaming or removing a column that running code uses | **Expand, then contract**: add the new one, move the code over, remove the old one later |

An index that is built concurrently can't be part of a transaction. If it shares a migration with other changes,
a failure leaves half of it done. So it gets a migration of its own.

## Let a tool remember it

Nobody remembers all of this on a Friday. Squawk reads the SQL of every migration in the normal checks and
complains about locks that stop writes. It can't know how busy a table is, so it doesn't replace thinking.

## Next

- Code: [`migrations/`](../migrations/README.md)
- The incident: [the migration drill](../docs/postmortems/migration-lock.md)

## Questions

<details>
<summary>The migration took 5 ms in every test. Why did it stop bookings in the drill?</summary>

The tests had no long transaction on the table. The 5 ms start only after the wait for the lock, and during that
wait everybody else stands behind it.

</details>

<details>
<summary>Why not simply give the migration a long time limit, so that it succeeds the first time?</summary>

Because the bookings wait as long as it does. A migration can be late without harm; a booking can't.

</details>

<details>
<summary>A report stays open for an hour. What should happen?</summary>

The migration tries for a while and then stops with an error, on purpose. The bookings are fine. A person should
look at the report before trying again.

</details>
