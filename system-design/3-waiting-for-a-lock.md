# Waiting for a lock

[Preventing oversells](../concepts/overselling.md) explains why bookings of one break take turns. This page looks at the
wait itself: what it looks like, what may change meanwhile, and what happens when something dies in the middle.

_The behaviour described here was checked on this project's Postgres 18 on 2026-12-25, with a throwaway script
that isn't in the repo._

## Who waits for whom

`SELECT … FOR UPDATE` means: "I'm going to decide something based on these rows, so nobody else may change them
until I'm done." Done means `COMMIT` or `ROLLBACK`.

| While A has the row, B wants to | B |
| --- | --- |
| Read it with a plain `SELECT` | Doesn't wait. It sees the last committed values |
| Lock it with `FOR UPDATE` | Waits |
| `UPDATE` or `DELETE` it | Waits |
| Insert a row that points to it with a foreign key | **Waits.** Postgres has to make sure the row isn't deleted meanwhile |

The first line is why the list of free seconds stays fast during a rush. The last one surprises people: a lock
on a parent row also stops others from adding children to it.

## What waiting looks like

```text
A: lock break ─ check ─ write ─ COMMIT
B: lock break ...... asleep in Postgres ......└─ lock ─ sees A's result ─ check ─ ...
```

- **In the API,** B's request waits for an answer from Postgres. The process goes on serving other requests, but
  B keeps **one database connection** all that time. A long line can use up every connection, and then requests
  for quiet breaks fail too.
- **In Postgres,** B's session sleeps until A's transaction ends. Nothing is written to a queue on disk, and
  nothing outside Postgres knows about the wait.
- **The line isn't strict.** With many waiting, the one who came first isn't always served first.
  [The benchmark](../docs/contention.md#the-full-booking-flow) shows it: half of the requests took under 0.3 s, but the
  slowest 1% took more than 2 s.

When B wakes up, it gets A's **new** values. That is true at the isolation level used here, READ COMMITTED. At
REPEATABLE READ, B would get an error (`40001`) instead, because it promised to see the database as it was when
it started.

## Read the clock after the lock

A break airs at 14:00:00:

| Time | Reads the clock first | Reads the clock after the lock |
| --- | --- | --- |
| 13:59:59 | Notes 13:59:59, starts to wait | Starts to wait |
| 14:00:00 | The break airs | The break airs |
| 14:00:01 | Gets the lock, still believes 13:59:59, **sells an aired break** | Gets the lock, reads 14:00:01, refuses |

The same goes for a hold that ends during the wait. The rule: **whatever a decision depends on is read after the
lock, and time is one of those things.**

**The trap inside the trap: `now()` isn't the time.** In Postgres, `now()` is when the *transaction* started, and
it stays the same until the end. After a wait of 1.5 seconds it was 1.5 seconds behind. So calling `now()` after
the lock has the same bug as calling it before. This project uses `clock_timestamp()`, which is the real time
at the moment of the call.

It's also asked in a query of its own. As part of the locking query, it could be read before the wait.

## Read the break again after freeing expired seconds

A booking first locks the break and loads it: 120 of 120 booked. Then it finds an expired hold and gives its 30
seconds back. The database now says 90, but the copy in Python still says 120. So the code asks for the break
a second time.

That second lock waits for nobody, because locks belong to the transaction, and this one already has it.

The oversell protection doesn't depend on this copy: the update compares the numbers in the database. The copy
is used for the error message ("0 seconds left") and to choose who gets bumped.

## Lock as little as possible

**Only the table you mean.** The query for an order line joins two other tables. A plain `FOR UPDATE` locks the
rows of **all** joined tables, among them the class of time. There are four classes per station, so nearly all
bookings of a station would stand in one line. `FOR UPDATE OF l` locks only the order line.

Here the plain version would fail at once instead of being slow: locking needs the right to update, and the
app's role has none on those tables.

**Skip what is busy.** The sweeper frees expired holds with `FOR UPDATE SKIP LOCKED`: if a break is locked, take
another one. Then the cleanup never stands in line during a rush.

A skipped break isn't lost, because **the sweeper comes back in 5 seconds** and still finds its expired
holds. Don't count on the booking that had the lock to clean up. Often it does, but if that booking is refused, its
cleanup is rolled back too. And confirming or releasing a hold never cleans up others.

`SKIP LOCKED` only suits work where any row will do. A booking must never use it: "I skipped your break" isn't an
answer.

## Always in the same order

```text
A has break 1, wants break 2  ─┐
                               ├─ both wait forever: a deadlock
B has break 2, wants break 1  ─┘
```

If everyone takes break 1 before break 2, B waits at the start, with nothing in its hands that A needs. A circle
can't form. Here the order has two levels:

1. **Between tables:** order lines, breaks, holds, spots, offers. Skipping one is fine, going back isn't.
2. **Within a table:** by id.

Postgres does notice a deadlock, but only after a second of waiting, and then it stops one of the two. The
[drill](../docs/postmortems/deadlock.md) shows what that costs: without the order, 2 of 500 bookings succeeded.

The code still tries again after a deadlock. That's a safety net for a mistake, not part of the plan, so each one is
logged as an error.

## Nobody waits forever

| Limit | Value | Stops |
| --- | --- | --- |
| `lock_timeout` | 2 s | One wait for one lock |
| `statement_timeout` | 5 s | One query, including all its waits |
| `idle_in_transaction_session_timeout` | 10 s | A transaction that is open and does nothing |

**`lock_timeout` counts each wait separately.** A query that waits 1.5 seconds for one row and 1.5 for the next
passes a limit of 2 seconds. That is one reason to have the second limit as well.

A buyer who waited too long gets `503` and may try again. The server doesn't do that by itself: during a rush,
hidden retries make the line longer.

## When something dies

| What dies | What happens |
| --- | --- |
| **The API server that has the lock** | Its connection closes, Postgres rolls back and the next one gets the lock. In the test it took about 0.01 s |
| **The API server that is waiting** | Its place in line stays for a while. See below |
| **A whole machine, without closing the connection** | Postgres can't tell it from a slow client. The transaction is ended after 10 s of doing nothing |
| **Postgres** | Everything that wasn't committed is gone, along with all locks. Everything committed is safe |

**Postgres doesn't notice a dead client while its query waits for a lock.** Two seconds after the waiting program
was killed, its session was still in line. Postgres finds out only when the wait ends and it tries to
answer; then it rolls back. By default it doesn't check earlier (`client_connection_check_interval` is 0). Here
the harm is small, because `lock_timeout` ends the wait after 2 seconds. Without that limit, dead clients
could fill the line.

**The one case that can't be seen from outside:** the server dies after `COMMIT` but before the answer reaches the
buyer. The booking exists, and the buyer doesn't know. No lock helps here. The buyer sends the same request
with the same `Idempotency-Key` and gets the stored answer.

## Next

- Code: [`booking/adapters/`](../src/ad_sales/booking/adapters/README.md) for the locks,
  [one hold through the code](2-one-hold-through-the-code.md) for the whole request
- Decision: [design, section 7.3](../docs/design.md#73-lock-order-timeouts-and-retries)

## Questions

<details>
<summary>One break is very popular. Why might bookings of other breaks start to fail?</summary>

Each waiting request keeps a connection. When all connections of an API process are waiting for the popular break,
a request for another one finds none free and gives up after 2 seconds. The limit on waiting matters for
everybody, not only for the ones who wait.

</details>

<details>
<summary>A booking is refused because the break is full. When does the next one get the lock?</summary>

Slightly before the first transaction ends. A refusal goes back to a savepoint, and Postgres frees the locks that
were taken after it. Saving the refusal under its key then happens without holding up the line.

</details>

<details>
<summary>Would a lock in the API process, such as a Python lock, do the same job?</summary>

Only with one process. This API runs several, and each would have its own lock. Bookings meet in the database, so
the lock belongs there.

</details>
