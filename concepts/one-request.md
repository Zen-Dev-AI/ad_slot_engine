# One request, all the way through

A buyer holds 30 seconds, confirms, and is bumped a day later. This page follows that spot through every file
it touches. The files are under `src/ad_sales/`.

A hold's own event ends at the outbox, because nobody listens to it yet. Only "a spot was bumped" has a
consumer. So the story has two parts.

## Part 1: the hold

`POST /v1/booking/holds` with an order line, a break and an `Idempotency-Key`.

| # | File | What happens |
| --- | --- | --- |
| 1 | `platform/http.py` | The request gets an id and a time limit. A body that is too large is stopped |
| 2 | `booking/api/auth.py` | The API key becomes a `Caller` with a role. A write without an idempotency key is refused |
| 3 | `booking/public.py` | The JSON becomes a `PlaceHold`, or a 422 |
| 4 | `booking/api/routes.py` | One line: it calls the service |
| 5 | `booking/services/booking.py` | Starts the transaction, claims the key, sets a savepoint |
| 6 | `platform/db.py` | Gets a connection and sets the timeouts for this transaction only |
| 7 | `booking/services/holds.py` | `place_hold` locks the line, then the breaks, and then reads the clock |
| 8 | `booking/adapters/locks.py` | The locking queries. **Here 100 buyers become a queue** |
| 9 | `booking/services/holds.py` | Gives back expired seconds. Checks the daypart, the flight and the weekly limit |
| 10 | `booking/adapters/store.py` | Takes the seconds if they fit, writes the hold and the spot |
| 11 | `migrations/versions/…_0002` | A trigger writes the history row. The constraints check separation and capacity |
| 12 | `booking/services/events.py` | Builds `booking.hold.placed.v1`. The store writes it to the outbox |
| 13 | `booking/services/booking.py` | Saves the answer under the key. **Commit:** the spot, its history, the event and the answer, all or nothing |
| 14 | `booking/api/routes.py` | 201, with the hold and the time it ends |

If step 10 finds the break full, everything since the savepoint is undone. The refusal itself is saved under
the key and committed, and `booking/api/errors.py` turns it into a 409.

A moment later, in the worker process:

| # | File | What happens |
| --- | --- | --- |
| 15 | `platform/loops.py` | The `outbox_relay` loop runs again |
| 16 | `platform/outbox.py` | Finds the event and hands it to the publisher |
| 17 | `platform/queue.py` | Nobody wants this type, so it counts as sent. The relay marks it as published |

The buyer confirms with `POST /holds/{id}/confirm`. It goes the same way, and the spot becomes `confirmed`.

## Part 2: the bump

Another buyer sends `POST /v1/booking/preemptions` for the same, now full, break. Steps 1 to 8 are the same.
Then:

| # | File | What happens |
| --- | --- | --- |
| 18 | `booking/services/preemption.py` | Locks the live spots of the break |
| 19 | `booking/domain/preemption.py` | Chooses who has to go, or says why nobody can |
| 20 | `booking/adapters/store.py` | Writes the new spot as confirmed and marks ours as `preempted` |
| 21 | `booking/services/events.py` | `booking.spot.preempted.v1` for our spot. **Commit** |
| 22 | `platform/outbox.py`, `platform/queue.py` | This type has a queue, so now the message really leaves |
| 23 | `platform/consumer.py` | Receives it and continues the trace of the bump request |
| 24 | `booking/consumers/__init__.py` | Starts a transaction and writes the message id to the inbox. A copy would stop here |
| 25 | `booking/services/planner.py` | Reads our spot again and asks for breaks that would do |
| 26 | `booking/services/makegoods.py` | Holds the first one that works, through the same `hold_spots` as step 10, and writes the offer |
| 27 | `platform/consumer.py` | After the commit, deletes the message from the queue |

Our buyer now has an offer with the seconds already held.

`booking/wiring.py` is where the parts are connected: which event type goes to which queue, and which loops
the worker runs.

## See it

- [How it works](../src/ad_sales/entrypoints/demo/README.md), the second demo page, shows part 2 with real
  times.
- One [trace](../docs/load-test.md#one-trace-from-bump-to-offer) covers it from the bump to the offer, across
  both processes.
