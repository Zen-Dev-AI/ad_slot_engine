# Preventing oversells

A break has 30 seconds left. Two buyers ask at the same moment. Both requests read "30 left", both decide
that it fits, and both write. The break is now oversold, although each request did everything right on its own.

The problem is the time between **reading** and **writing**. Someone else can change the answer in between.

## Four ways to close the gap

| Way | Idea | When many want the same row |
| --- | --- | --- |
| **Row lock** | Lock the break first, then read and write | They wait in a line |
| **Optimistic version** | Read a version number and write only if it's unchanged. Otherwise start again | Almost everyone starts again, many times |
| **Conditional update** | Put the check in the write itself: "add 30 if it still fits" | They wait in a line, with one trip less |
| **Advisory lock** | Lock an agreed number instead of a row | They wait in a line, if everybody remembers to take the lock |

All four are correct. Three of them turned out equally fast, and the optimistic one far slower:
[the measurements](../docs/contention.md).

**Why are three equal?** Each one holds its lock until the commit, and the commit waits for the disk. That wait
is so much longer than the rest that saving one trip to the database hardly shows.

**Why is optimistic so slow here?** It bets that conflicts are rare. For the last seconds of a popular break,
the bet is lost almost every time. For something like two people editing one customer's address, it would be a
good choice.

## Why the row lock won

Speed didn't decide it. A conditional update can check a number, but this project also has to answer "is there a
competitor in this break?" and "which spot is the cheapest?". Those questions need the list of spots to stand
still while we think, and the lock on the break gives us that.

## Three layers

1. **The lock** makes the requests take turns.
2. **The guarded update** adds the seconds only if they fit. After the lock this is always true, so it looks
   unnecessary. It's there for the day when someone writes a new path and forgets the lock.
3. **The `CHECK` in the database** refuses more seconds than the break has, whatever the code does.

A [drill](../docs/postmortems/guard-removed.md) removed the second layer under load. The third one held.

## Deadlocks

One request may want several breaks. Say A locks break 1 and wants 2, while B has locked 2 and wants 1. Both
wait forever, until Postgres stops one of them.

The cure is boring: **everybody locks in the same order.** Here that means first the order line, then breaks,
holds, spots and offers, and within each by id. Then a circle can't form. A test checks that row locks are
taken in one file only, so the order can't be forgotten somewhere else.

## Read after the lock

Waiting for a lock takes time, and things change while you wait. So any fact that a decision depends on must be
read **after** the lock, and that includes the time. A clock that was read before a two-second wait may say
that a hold is still alive when it isn't.

## Next

- Code: [`booking/adapters/`](../src/ad_sales/booking/adapters/README.md)
- Decision and timeouts: [design, section 7](../docs/design.md#7-contention-deep-dive-the-last-30-seconds-of-a-hot-break)

## Questions

<details>
<summary>A break takes a limited number of bookings a second. Would more API servers help?</summary>

No. The bookings of one break happen one after another, and each keeps the lock through a commit. More servers
only make the line longer. They do help with many different breaks.

</details>

<details>
<summary>Why not just use the strictest isolation level, SERIALIZABLE?</summary>

It would be correct, but it aborts transactions that conflict, and each one has to start again. That's the
optimistic approach once more. Here we know exactly which row is fought over, so we can simply lock it.

</details>

<details>
<summary>A request names the same break twice, for the first and the last position. What could go wrong?</summary>

An `UPDATE` with a join applies only one of the two rows to the break. The buyer would get two spots and pay
seconds for one. So the seconds are added up per break first.

</details>
