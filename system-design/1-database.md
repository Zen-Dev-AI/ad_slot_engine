# A tour of the database

There are 17 tables. Four of them hold the bookings, and the rest say what is for sale, who is buying, or keep
the machinery safe. This page explains what a row in each table means and why the table exists. Every column
is in the [design, section 5](../docs/design.md#5-data-model).

## The map

```mermaid
flowchart LR
    subgraph sale ["What's for sale"]
        stations --> dayparts & classes_of_time & breaks
    end
    subgraph who ["Who wants it"]
        advertisers --> orders --> order_lines
        product_categories --> orders
    end
    subgraph booking ["The booking"]
        holds --> spots --> spot_history
        spots --> makegood_offers
    end
    breaks --> spots
    order_lines --> holds & spots
    subgraph machinery ["The machinery"]
        outbox ~~~ inbox ~~~ idempotency_keys ~~~ api_clients ~~~ worker_loops
    end
```

An arrow goes from one row to the many rows that point to it: one break has many spots.

## What's for sale

Loaded once by the seed. The app may only read these tables, with one exception: `breaks.booked_seconds`.

| Table | One row is | Worth knowing |
| --- | --- | --- |
| `stations` | A TV station | Has a time zone and the hour its broadcast day starts, because a 1:30 AM show belongs to the day before |
| `dayparts` | A part of the day, such as prime time | An order line buys a daypart, not one show |
| `classes_of_time` | How well a spot is protected | From "can never be bumped" to "can be bumped at any time" |
| `breaks` | One commercial break | `capacity_seconds` is what can be sold, `booked_seconds` is what is taken |

## Who wants it

| Table | One row is | Worth knowing |
| --- | --- | --- |
| `product_categories` | Auto dealers, law firms | Decides who counts as a competitor |
| `advertisers` | A company | |
| `orders` | One deal with an advertiser | |
| `order_lines` | The terms: dates, length, price, class, spots per week | A booking names a line, and everything else about the spot follows from it |

Orders and lines never change after they are created. That is what makes it safe for a spot to copy values
from them.

## The booking

| Table | One row is | Status |
| --- | --- | --- |
| `holds` | A reservation with an end time | `active`, then `confirmed`, `released` or `expired` |
| `spots` | One commercial in one break | `held`, then `confirmed`; later maybe `preempted`, `cancelled` and others |
| `spot_history` | One change of one spot | Never edited: a trigger refuses it |
| `makegood_offers` | A replacement offered to a bumped buyer | `offered`, then `accepted`, `rejected` or `expired` |

**Why are holds and spots separate?** One hold can cover many spots, such as 20 breaks for one campaign. They
share one end time and are confirmed together, all or nothing. After that the hold is finished, but each spot
lives on by itself: one of them may be cancelled or bumped later.

**Why does a spot copy the length, price and category?** A database rule can compare columns within one table,
but not across a join. "No two competitors in one break" can only be a constraint because the category and the
advertiser are on the spot itself.

## The machinery

| Table | Without it |
| --- | --- |
| `outbox` | A bump could be saved while nobody hears about it: [outbox and inbox](../concepts/outbox-and-inbox.md) |
| `inbox` | A message that arrives twice would take effect twice |
| `idempotency_keys` | A buyer whose connection dropped would try again and book twice |
| `api_clients` | Anyone could book. Only a hash of each key is stored |
| `worker_loops` | Nobody would notice that a background job stopped |

## Seconds, not slots

Why not cut each break into numbered 30-second slots, like seats on a plane?

| | Numbered slots | A running total (this project) |
| --- | --- | --- |
| A 15-second spot | Wastes half a slot | Adds 15 |
| A 60-second spot | Needs two slots next to each other | Adds 60 |
| No double selling | Easy: one buyer per slot, a unique constraint | Harder: a total may not pass a limit |

If every commercial were 30 seconds long, slots would be the better design, because the rule becomes a simple
unique constraint. Spots here are 15, 30 or 60 seconds, so the total wins. The same question comes up for
hotels (rooms of one type are a total, a particular room is a slot), concert seats and parking.

**The first and last place in a break** are the exception. They are sold by name, so they are slots after all:
a unique index allows one live "first" and one live "last" per break. A buyer who wants the last place gets it
reserved at once and doesn't have to book last. The order of all other spots isn't decided here.

## Why the total is stored

`booked_seconds` could be added up from the spots. It is stored anyway, for three reasons:

1. **It gives everyone one row to lock.** You can't lock "the spots that don't exist yet", and those are the
   ones that oversell a break.
2. **It can have a `CHECK`.** The database can compare it with the capacity. It can't check a sum over other
   rows.
3. **Reading it is cheap.** The list of free seconds covers hundreds of breaks.

The price: two places now say the same thing, and they could disagree. So every change to spots and to the
total happens in one transaction, and a background job compares them every minute.

## One booking, row by row

A real one from the demo. Advertiser 02 holds 30 seconds at 18:43:18 and confirms at 18:43:21:

| Table | After the hold | After the confirm |
| --- | --- | --- |
| `breaks` | booked 0 → **30** | 30, unchanged |
| `holds` | new row, `active`, ends 18:44:18 | `confirmed` |
| `spots` | new row, `held` | `confirmed`, no end time any more |
| `spot_history` | nothing → `held` | `held` → `confirmed` |
| `outbox` | `booking.hold.placed.v1` | `booking.spots.confirmed.v1` |
| `idempotency_keys` | the answer to this request | the answer to this request |

Two things are easy to miss. **Confirming doesn't touch the seconds:** the hold had already taken them, which is
the whole point of a hold. And **each column of this table is one transaction:** all of it is saved, or nothing.

## The screen may be wrong

The demo page asks the API for the current state every 3 seconds. So it can show 30 free seconds that were
sold a moment ago. That's fine: **the screen is a hint, and the database decides.** The hold request checks
again under a lock, whatever the buyer saw.

Asking again and again is called polling. It's a good choice when a few seconds of delay don't matter. A chat
would push changes over a WebSocket instead, and its server would still have to check every write.

## Next

- Code: [`migrations/`](../migrations/README.md) builds the tables,
  [one hold through the code](2-one-hold-through-the-code.md) shows who writes them
- Which rule is enforced where: [design, section 6](../docs/design.md#6-invariants-and-how-each-is-enforced)

## Questions

<details>
<summary>Why may the app change booked_seconds, but not capacity_seconds?</summary>

It runs as a database role with rights on single columns. Booking never has a reason to change the capacity, so
a bug that tries is refused. The rule holds even if the code is wrong.

</details>

<details>
<summary>The history is written by a trigger. Why not by the code that changes the spot?</summary>

Then every new piece of code would have to remember it. The trigger also catches a change made by hand in
the database.

</details>

<details>
<summary>What would you change for a hotel?</summary>

One row per hotel, room type and **night**, with a total and a capacity. A stay of three nights locks three
rows, in order of date, and takes all or none: the same as a hold over three breaks.

</details>
