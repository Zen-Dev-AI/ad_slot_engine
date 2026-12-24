# Outbox and inbox

A bump changes the database, and it has to tell another part of the system. Those are two writes to two places,
and a crash can happen between them:

- Save first, then send: after a crash, the bump exists but nobody hears about it. The buyer never gets an
  offer.
- Send first, then save: after a crash, an offer goes out for a bump that never happened.

This is the **dual-write problem**. No order of the two writes solves it, and neither does trying again, because
after a crash nobody remembers that there was something to try again.

## The outbox: one write instead of two

The booking writes the message into a table, the outbox, in the **same transaction** as the change. Either both
are saved or neither is. A separate process, the relay, reads the table and sends what is new.

The relay can crash too, after sending and before noting it down. It then sends the message again. So a message
is never lost, but it may arrive twice: **at least once**.

## The inbox: twice is the same as once

The receiver writes the message's id into its own table, the inbox, in the same transaction as the effect. If
the id is already there, it does nothing.

Together that is **effectively once**: the message may travel twice, but its effect happens once. It works
because the effect is in the same database as the inbox. For an email it wouldn't, since an email can't be
rolled back.

## Order isn't promised

Messages can arrive late or in another order. So the planner doesn't trust what the event says about the spot.
It takes only the id from it, and reads the spot again. If somebody has already made an offer, it does nothing.

## When handling fails

| Failure | What happens |
| --- | --- |
| It may work later, such as a database that is down | Again after a pause that grows |
| It can never work, such as a message nobody can read | Put aside in the dead-letter queue, with an alert |

Trying the second kind again would only block the queue. Each error type says which kind it is.

## What it costs

Events arrive a little later than with a direct call: [measured](../docs/load-test.md#against-the-targets). And
there is one more table to clean up. In return, the booking doesn't need the queue at all. If the queue is
down, bookings go on and the offers come later.

## Next

- Code: [`platform/`](../src/ad_sales/platform/README.md) for the relay and the consumer,
  [`booking/adapters/`](../src/ad_sales/booking/adapters/README.md) for the two tables
- Decision, loops and event list: [design, section 10](../docs/design.md#10-events-and-background-work)

## Questions

<details>
<summary>The relay could remember the last id it has sent and ask only for later ones. What goes wrong?</summary>

Ids are given out before the commit. A slow transaction can commit a smaller id after the relay has moved past
it, and that event would never be sent. So the relay asks for everything that isn't marked as sent.

</details>

<details>
<summary>Why does the inbox row have to be in the same transaction as the effect?</summary>

Written before it, a crash in between leaves a message marked as done without its effect. Written after it, a
crash leads to the effect happening twice. It's the dual-write problem again, on the other side.

</details>

<details>
<summary>Why doesn't the relay send while its transaction is open?</summary>

The queue is on the network and may be slow. An open transaction would keep a database connection busy all that
time. The rule in this project: no network calls inside a transaction.

</details>
