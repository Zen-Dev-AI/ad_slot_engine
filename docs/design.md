# System design: ad sales platform (booking)

_Phase 0 of the [plan](plan.md). Last updated: 2026-12-23. Status: approved 2026-12-23 (revision 3)._

Built phase by phase; the plan's status table says how far. When the code and this document
disagree, one of them is fixed in the same change ([AGENTS.md](../AGENTS.md)). Anything outside the core
build is in [later.md](later.md).

## At a glance

**Problem.** A regional broadcast group (5 local TV stations) sells commercial time in its
programs. Two account executives sell the last 30 seconds of a break at the same moment; two car
dealers land in the same break; a higher-paying spot bumps a cheaper one and nobody offers the
buyer a makegood. This is the booking core that makes those impossible or visible.

**Requirements.** Check avails; hold spots with a TTL; confirm, release, cancel; preempt by class
of time and rate, with a makegood offer the buyer accepts or rejects. **Zero oversells** under any
concurrency. 100 concurrent holds on one break resolve within 1 s with no 5xx.

```mermaid
flowchart LR
    client([AE tools / agents / k6]) -->|HTTP| api[api<br/>FastAPI]
    api -->|bookings: row locks| pg[(Postgres<br/>booking + outbox + inbox)]
    worker[worker<br/>periodic loops + consumer] -->|sweep holds,<br/>read outbox| pg
    worker -->|publish| q[[queue + DLQ<br/>ElasticMQ]]
    q -->|makegood planner| worker
    api & worker -.->|OTLP| otel[Grafana]
```

**Key decisions.**

1. **Contention:** lock the breaks a request touches in id order, then one guarded set-based
   `UPDATE`, at READ COMMITTED, with a `CHECK` behind it. Separation and preemption order are
   database constraints too (sections 6 and 7).
2. **Holds:** confirm is checked against the database clock, so expiry is exact. A sweeper only
   gives seconds back, and a booking reclaims expired holds itself (section 8).
3. **Dual writes:** a transactional outbox, a relay, and a consumer made idempotent by an inbox row
   in its own transaction (section 10).

**Failure modes that matter.** A lock queue on a hot break, a hold-expiry storm, a deadlock, a
migration that locks `breaks` (section 11).

**Numbers to measure.** Oversells, counter drift and separation violations (always 0); lock wait
p50 / p99 on a hot break; hold latency at the target load; expiry lag in a storm; outbox lag.

## 1. Users

| User | What they do here |
| --- | --- |
| Account executive (AE) | Checks avails, places holds, confirms |
| Traffic manager | Preempts, works makegoods |
| Agency buyer (external) | Accepts or rejects makegood offers, through the AE or an agent |
| Agents (ad-sales-agents, later) | Call the same API through MCP tools |

## 2. Requirements

| # | Functional requirement |
| --- | --- |
| F1 | **Reference data** (seeded, read-only): stations, dayparts, breaks with a capacity in seconds, classes of time, product categories, advertisers |
| F2 | **Orders and lines:** created and read; terms don't change afterwards |
| F3 | **Avails:** per break, remaining seconds, separation conflicts, seconds winnable by preemption |
| F4 | **Hold with a TTL:** spots in named breaks for one line, all or nothing |
| F5 | **Confirm** before expiry, **release** a hold, **cancel** a confirmed spot |
| F6 | **Preempt:** a higher class (or the same class at a higher rate) bumps confirmed spots and is confirmed at once |
| F7 | **Makegood offer** per preempted spot: a held replacement the buyer accepts or rejects |
| F8 | **Booking events** for other systems and agents |
| F9 | **Spot history:** a permanent, append-only record of every spot change |

**Simplification:** the caller names the breaks, picked from the avails response. Inventory is a
specific room, not a promise to find one. Real stations also sell looser orders (ROS) and place
them when the log is built; that is in [later.md](later.md).

| Property | Target |
| --- | --- |
| Correctness | **0** breaks over capacity, **0** separation violations, **0** illegal preemptions, under any concurrency, retries and crashes |
| Hold / confirm latency | p95 < 150 ms, p99 < 400 ms at 200 hold requests/s (Compose, fixed limits) |
| Avails latency | p95 < 250 ms for one station × 4 weeks × one daypart, during the rush |
| Hot break | 100 concurrent holds: exactly ⌊remaining / length⌋ succeed, the rest `409 break_full` within 1 s, no 5xx |
| Hold expiry | Never confirmable after `expires_at`; seconds back within 10 s p99, at once when a booking needs them |
| Events | Published within 5 s p99 of commit; none lost; consumer effects applied once |
| Retries | A write retried with the same `Idempotency-Key` within 24 h returns the first result |
| Limits | Bodies ≤ 256 KB, enforced while received; ≤ 100 spots per request; page size ≤ 200 |

**Out of scope:** AI intake (phase 2 of the wider project), a product UI (there is a
[demo page](../src/ad_sales/entrypoints/demo.html), only in development), real identity, and everything in
[later.md](later.md).

## 3. Scale estimates

Assumptions are marked **(A)**. **The volume is small; the hard part is correctness under bursts
on a few rows.** Load-test targets sit far above the real volume on purpose.

- **Inventory:** **(A)** 5 stations × ~6 local breaks an hour × 120 s → 720 breaks a day,
  ~263,000 a year. **(A)** 52 weeks open ahead plus 2 years of history → ~800,000 rows.
- **Spots:** **(A)** a mean length of 26 s and 75% sell-through → ~2,450 a day, ~900,000 a year.
- **Normal load:** **(A)** ~40 breaks per hold → ~60 holds a day; ~3 avails reads/s.
- **Peak rush (election season, upfront opening):** **(A)** 200 buyers and agents fire within 10 s,
  each holding 20 of 100 hot breaks → **400 break updates/s**, ~40 attempts per hot break.
- **Load-test targets:** 200 hold requests/s of up to 20 breaks, 100 avails reads/s alongside, 100
  concurrent attempts on one break.
- **Storage:** ~5 GB over two years, mostly `spot_history` (~5 rows per spot, kept forever).

**Contention per hot break.** Writes to a break serialize on its row, so what matters is how long
the lock is held. **(A)** 2–5 ms for a single-break hold → 200–500 transactions/s on one break, so
100 attempts drain in ≤ 0.5 s. A 20-break hold keeps 20 rows locked for **(A)** 10–20 ms; 100 of
those overlapping on one break queue for 1–2 s, past the target. Hence set-based statements,
nothing slow inside the transaction and a `lock_timeout`. [load-test.md](load-test.md) has the
measurements.

**Connections** (one budget in `Settings`, validated at startup):

| Role | Processes | Per process | Max |
| --- | --- | --- | --- |
| api | 4 | pool 12, no overflow | 48 |
| worker | 2 | pool 5, plus 1 session for loop locks | 12 |
| migrate | 1 | 1 | 1 |
| **total** | | | **61 < 100 − 3 reserved − 10 headroom** |

The latency targets need 6 API processes, one CPU each: 85 connections, still inside the budget.
What runs out first is Python's CPU, not Postgres ([load-test.md](load-test.md)).

**At 10×** (50 stations): 8M breaks and 18M spots, still one primary. `breaks`, `spots` and
`spot_history` get monthly partitions. What doesn't change is contention per hot break: one row,
one lock hold time, whatever the station count.

## 4. Architecture

| Process | Does | Scales by |
| --- | --- | --- |
| `api` | The HTTP API | processes |
| `worker` | Periodic loops, each run by one process at a time, and the queue consumer | processes |
| `migrate` | `ads migrate`, one-off, before the others start | — |

One modular monolith (section 13). Postgres is the only source of truth: a booking, its history
rows and its events commit in **one transaction**. Losing the queue loses no booking.

## 5. Data model

Tables live in the Postgres schema `booking`. IDs are UUIDv7. Timestamps are `timestamptz`, money
is integer cents, lengths are integer seconds.

```mermaid
erDiagram
    stations ||--o{ dayparts : defines
    stations ||--o{ classes_of_time : defines
    dayparts ||--o{ breaks : contains
    advertisers ||--o{ orders : places
    product_categories ||--o{ orders : classifies
    orders ||--o{ order_lines : has
    dayparts ||--o{ order_lines : "airs in"
    classes_of_time ||--o{ order_lines : "sold as"
    order_lines ||--o{ holds : reserves
    order_lines ||--o{ spots : schedules
    holds ||--o{ spots : groups
    breaks ||--o{ spots : "placed in"
    spots ||--o{ spot_history : "changes recorded in"
    spots ||--o{ makegood_offers : "preempted, then offered"

    stations { uuid id PK
        text call_sign UK
        text time_zone "IANA"
        time broadcast_day_start }
    dayparts { uuid id PK
        uuid station_id FK
        text code }
    classes_of_time { uuid id PK
        uuid station_id FK
        text kind "fixed, with_notice, immediate"
        int rank "higher wins"
        interval notice }
    breaks { uuid id PK
        uuid station_id FK
        uuid daypart_id FK
        text program
        timestamptz airs_at
        date broadcast_date
        int capacity_seconds
        int booked_seconds }
    orders { uuid id PK
        uuid advertiser_id FK
        uuid product_category_id FK
        text agency
        text estimate_number }
    order_lines { uuid id PK
        uuid order_id FK
        uuid daypart_id FK
        uuid class_id FK
        daterange flight
        int length_seconds "15, 30, 60"
        int spots_per_week
        bigint rate_cents }
    holds { uuid id PK
        uuid order_line_id FK
        text purpose "sale, makegood"
        text status "active, confirmed, released, expired"
        timestamptz expires_at }
    spots { uuid id PK
        uuid order_line_id FK
        uuid break_id FK
        uuid hold_id FK "null when booked by preempting"
        text status "held, confirmed, preempted, cancelled, released, expired, made_good"
        text position "any, first, last"
        int length_seconds
        uuid advertiser_id "from the order"
        uuid product_category_id "from the order"
        timestamptz airs_at "from the break"
        bigint rate_cents "from the line"
        int class_rank "from the line"
        text class_kind "from the line"
        interval notice "from the line"
        timestamptz hold_expires_at "while held"
        timestamptz preempted_at
        uuid preempted_by_spot_id FK
        int preempted_by_class_rank "snapshot"
        bigint preempted_by_rate_cents "snapshot" }
    spot_history { uuid id PK
        uuid spot_id FK
        timestamptz at
        text from_status
        text to_status
        text actor
        text reason
        text trace_id }
    makegood_offers { uuid id PK
        uuid preempted_spot_id FK
        uuid hold_id FK "held replacement"
        text status "offered, accepted, rejected, expired" }
```

Not drawn: `advertisers`, `product_categories`, `api_clients` (hashed key, role),
`idempotency_keys`, `outbox`, `inbox`, `worker_loops`.

**Spots copy values from their order, line and break** so that the rules in section 6 are checks on
one row or one table, which the database can enforce. The sources can't drift away from the copies:
orders, lines and break times have no update path, and the processes run as the role `ads_app`,
which has no `UPDATE` grant on their terms (only the owner, who runs migrations, does). In particular, **an order's advertiser and category can't change once it has
spots**. Adding an edit path later means first deciding what happens to existing spots
([later.md](later.md)).

**Broadcast calendar.** A broadcast day starts at `broadcast_day_start` (e.g. 05:00), so a 01:30
airing belongs to the previous day. The seed computes `broadcast_date` with `zoneinfo`, DST
included. Broadcast weeks run Monday to Sunday, which is what "spots per week" counts.

**Constraints and indexes.** "Live" means `status IN ('held', 'confirmed')`.

| Object | Definition | Why |
| --- | --- | --- |
| Capacity | `breaks CHECK (booked_seconds BETWEEN 0 AND capacity_seconds)` | The backstop behind section 7 |
| Break identity | `breaks UNIQUE (station_id, airs_at)` | One break per station per moment |
| Separation | `spots_separation`: `EXCLUDE USING gist (break_id WITH =, product_category_id WITH =, advertiser_id WITH <>) WHERE (live) DEFERRABLE INITIALLY IMMEDIATE` (needs `btree_gist`) | Competitors can't share a break; one advertiser's own spots, like a bookend pair, can. Deferrable for section 9 |
| Bookends | `spots UNIQUE (break_id, position) WHERE position IN ('first', 'last') AND live` | One first and one last per break |
| Preemption order | `CHECK (preempted_at IS NULL OR (preempted_by_spot_id IS NOT NULL AND (preempted_by_class_rank, preempted_by_rate_cents) > (class_rank, rate_cents)))` | Higher class, then higher rate |
| Fixed | `CHECK (preempted_at IS NULL OR class_kind <> 'fixed')` | Never preempted |
| Notice | `CHECK (preempted_at IS NULL OR class_kind <> 'with_notice' OR preempted_at <= airs_at - notice)` | Buyers get their notice |
| Not after airing | `CHECK (preempted_at < airs_at)`, `CHECK (hold_expires_at <= airs_at)` | An aired spot can't be bumped; no hold outlives its break |
| Held spots expire | `CHECK ((status = 'held') = (hold_expires_at IS NOT NULL))` | |
| Lines | `CHECK`s: flight not empty, length in (15, 30, 60), `spots_per_week > 0`, `rate_cents >= 0` | |
| Append-only history | The app role can only read `spot_history` (the triggers write it as its owner), plus a trigger that raises on `UPDATE` / `DELETE` | A record for billing disputes |
| Expired holds | `spots (break_id, hold_expires_at) WHERE status = 'held'` | The sweep and reclaim touch only held spots |
| Live spots | `spots (break_id) WHERE live` | Reads under the break lock |
| Avails | `breaks (daypart_id, airs_at)` | Leaves out `booked_seconds`: indexing it would turn every booking into a non-HOT update and bloat the table |
| Makegoods | `spots (airs_at) WHERE status = 'preempted'`; `makegood_offers UNIQUE (preempted_spot_id) WHERE status = 'offered'` | The backlog; one open offer per spot |
| Outbox, inbox, keys | `outbox (id) WHERE published_at IS NULL`; `inbox PRIMARY KEY (consumer, message_id)`; `idempotency_keys PRIMARY KEY (client_id, key)` | |

## 6. Invariants and how each is enforced

| Invariant | Enforced by | In the database? |
| --- | --- | --- |
| **Never exceed capacity** | Break locks and a guarded `UPDATE` (section 7), with the `CHECK` behind them | The counter, yes. That it equals the sum of live spot lengths is kept by the code and checked every minute (`booking_counter_drift_breaks` = 0) |
| **Competitive separation** | `spots_separation`; a violation (`23P01`) → `409 separation_conflict` | Yes |
| **Preemption order, fixed, notice** | The service picks victims under the break lock; the `CHECK`s prove what it recorded | Yes |
| Only confirmed spots are preempted | Victim selection | Code |
| **No confirm after expiry** | `UPDATE holds … WHERE status = 'active' AND expires_at > clock_timestamp()` | Yes, by the database clock |
| **Nothing happens to an aired break** | `expires_at` is capped at the earliest `airs_at`, so the confirm check covers airing too. Hold, preempt, cancel and makegood check `airs_at` under the break lock → `409 break_aired` | Holds and preemption yes, cancel in code |
| A makegood hold ends only through its offer | Confirm and release refuse it: `409 invalid_state` | Code |
| Spots per week on a line | Counted under the line's row lock. A preempted spot still counts, its makegood doesn't | Code |
| Every spot change is in the history | Two statement-level triggers on `spots` (`AFTER INSERT` and `AFTER UPDATE`: Postgres doesn't allow transition tables on a combined one) write `spot_history` in the same transaction | Yes |

The history's actor, reason and trace id come from `SET LOCAL ads.*`, set by the unit of work. If
that proves fragile, the fallback is `changed_by` / `change_reason` columns on `spots`, set in the
same `UPDATE` and copied by the trigger.

Every database-enforced invariant gets a test that bypasses the service and writes the violating
row directly.

## 7. Contention deep dive: the last 30 seconds of a hot break

A late-news break: 120 s capacity, 90 s booked. 100 holds for :30 spots arrive within a second;
exactly one may win. Some of those requests also hold 19 other breaks.

### 7.1 Options

| Option | How | Under contention | Fits here? |
| --- | --- | --- | --- |
| **A. Row lock** | `SELECT … ORDER BY id FOR UPDATE`, then update | Waiters queue; throughput = 1 / lock hold time | Also gives a stable view of the break's spots for separation and preemption |
| **B. Optimistic version** | `UPDATE … WHERE version = :v`; 0 rows → re-read, retry | Bad: 99 of 100 fail each round, O(n²) work | Fine for low-contention edits, not inventory |
| **C. Conditional update** | `UPDATE … WHERE booked_seconds + :len <= capacity_seconds` | As good as A, one round trip fewer; a waiter re-checks the `WHERE` on the newly committed row | Perfect for the counter, but no stable view of the spots |
| **D. Advisory lock** | `pg_advisory_xact_lock(hash(break_id))` | Same queueing as A | Only if every writer remembers it; there is a row to lock |
| E. SERIALIZABLE | SSI over any of the above | `40001` aborts grow with contention | Buys nothing when the conflict is one known row |

All five are correct when used everywhere. [contention.md](contention.md) has the numbers for A–D:
on the full booking flow A, C and D are equal within a few percent, because the commit dominates the
time under the lock, and B is 15 times slower. So C didn't earn a fast path.

### 7.2 The pick: ordered row locks + a guarded set-based update, at READ COMMITTED

Every change to a break's seconds goes through one write path:

```sql
-- 1. Lock every break the request touches, in id order.
SELECT id, capacity_seconds, booked_seconds, airs_at FROM booking.breaks
WHERE id = ANY(:break_ids) ORDER BY id FOR UPDATE;

--    Then read the time once. Not in the query above: its WHERE runs before the wait for the lock,
--    and isn't checked again if the row didn't change. airs_at <= now: 409 break_aired.
SELECT clock_timestamp();

-- 2. Give back the seconds of expired holds in these breaks (section 8.2).

-- 3. Guarded update. Seconds are summed per break first: a bookend pair names its break twice,
--    and UPDATE ... FROM applies only one joined row per target row.
UPDATE booking.breaks b SET booked_seconds = b.booked_seconds + r.need
FROM (SELECT break_id, sum(length)::int AS need
      FROM unnest(:break_ids, :lengths) AS x(break_id, length) GROUP BY break_id) r
WHERE b.id = r.break_id AND b.booked_seconds + r.need <= b.capacity_seconds
RETURNING b.id;
-- fewer rows than distinct breaks: roll back to the savepoint, 409 break_full

-- 4. Insert the spots in one multi-row INSERT; spots_separation may raise 23P01 here.
```

The lock gives a stable view of the break; the guard and the `CHECK` keep capacity safe even if a
future path forgets it. READ COMMITTED is enough because every conflict is on rows we lock
explicitly. Rule: a read that a decision depends on happens after the lock on the rows it concerns,
and time comes from one `clock_timestamp()` read after the locks.

### 7.3 Lock order, timeouts and retries

- **One global lock order:** `order_lines` → `breaks` → `holds` → `spots` → `makegood_offers`, each
  by id, through one set of lock helpers. A test fails if `FOR UPDATE` appears anywhere else.
  `UPDATE … FROM` never takes the first lock on several rows: it promises no order.
- **Timeouts** (`SET LOCAL`, from `Settings`): `lock_timeout` 2 s, `statement_timeout` 5 s,
  `idle_in_transaction_session_timeout` 10 s.
- **Nothing slow inside a transaction:** no HTTP or queue calls while row locks are held.

| Failure | SQLSTATE | Who retries |
| --- | --- | --- |
| Deadlock | `40P01` | The service, whole transaction, up to 3 attempts with jitter. Expected 0: it means a lock-order bug, so it's logged as an error |
| Lock timeout | `55P03` | The client: `503 lock_timeout`, `Retry-After: 1`. Retrying inside would hide overload |
| Full, separation, notice, aired | — | Nobody: `409` with details |
| Connection lost during `COMMIT` | `08xxx` | The client, with the same `Idempotency-Key` |

`retryable` is declared on each error type; the API, the retry decorator, the loop runner and the
consumer runner only ask it.

## 8. Holds and expiry

A hold is a group of `held` spots for one line with one `expires_at`: now + TTL (default 15 min,
1 min–24 h; makegood offers default to 72 h, at most 7 days), **capped at the earliest `airs_at`
of its breaks**. The response returns the actual value. Its seconds count against capacity while it
lives. Confirm locks the hold and flips it and its spots in one transaction; release gives the
seconds back.

**Expiry is decided by the clock, not the sweeper.** Confirm checks `expires_at` against the
database clock under the hold's row lock, so *who may confirm* is exact. Only the return of
*capacity* can lag. One clock decides, so app servers may disagree about the time. If the database's
own clock jumps back (Docker Desktop's does, by up to 2 s under load), an expired hold can become
confirmable again, but only while its seconds are still its own.

### 8.1 Sweeper vs a durable timer per hold

| | Sweeper loop | Durable timer per hold (Temporal) |
| --- | --- | --- |
| Precision | ≤ 5 s plus batch time; exact where a booking needs the seconds | ~1 s |
| 10k holds expiring together | ~20 set-based batches | 10k transactions competing with live bookings |
| Consistency | Hold, expiry and capacity commit together | Starting the workflow is a second write to reconcile |
| Operations | Nothing new | A cluster, its database, workers, versioning |

**Pick: the sweeper.** Correctness never depends on the timer, storms are cheaper set-based, and no
system is added.

### 8.2 Giving expired seconds back

One function, `free_expired(breaks)`, called with those breaks **already locked**:

1. Find their `held` spots with `hold_expires_at <= now` and lock those spots' holds, in id order,
   where the hold is `active` **or already `expired`**. A confirmed or released hold never matches,
   also when it was confirmed while we waited for its lock.
2. Set the `active` ones to `expired`. **`hold.expired` is written to the outbox only for the holds
   this statement changed**, so it's sent once per hold, however many sweeps free its spots. A
   makegood hold's offer is set to `expired` here too, with its event.
3. Set those holds' spots **in the locked breaks** to `expired`; subtract their seconds per break.

A hold over breaks A and B, with B locked elsewhere, is freed in A now and in B by a later call:
the search starts from held spots, not from active holds, so B's seconds can't be lost.

It has two callers:

- **The sweeper**, every 5 s: `SELECT id FROM breaks b WHERE EXISTS (an expired held spot) ORDER BY
  id LIMIT 500 FOR UPDATE SKIP LOCKED`, then `free_expired`. Repeats while batches are full. It
  never queues behind a rush, and locked breaks don't use up the batch.
- **Reclaim on contention:** every hold, preemption and makegood, right after locking its breaks
  (step 2 in 7.2).

## 9. Preemption and makegoods

### 9.1 Preempting books and confirms at once

`POST /preemptions` (AE or traffic) names a line and its breaks, like a hold, but **commits
confirmed spots or nothing**. It never creates a held spot: a hold that later expired would have
destroyed a paid booking for free. Plain holds never bump anyone. A request takes one spot per
break and can't ask for a bookend position.

With the line and breaks locked and expired holds reclaimed, for each break:

1. **Conflicts first.** Every live spot of the same category from another advertiser must go, **even
   when the break has room**. If any of them can't be bumped, the request is refused.
2. **Then room.** Bump the lowest class, then lowest rate, then most recently booked, until the new
   spot fits.

A spot can be bumped if it's confirmed, ranks strictly below the new one (`(class_rank,
rate_cents)`), isn't `fixed` and is outside its notice window. Held spots can't be bumped. If any
break can't be won, nothing changes: `409 preemption_not_possible`, saying what blocked it.

**Statement order.** The victims record who bumped them, so the bumping spots must exist first, and
for a moment two competitors share a break:

```sql
SET CONSTRAINTS booking.spots_separation DEFERRED;
INSERT INTO booking.spots …;                         -- the bumping spots, confirmed
UPDATE booking.spots v                               -- the victims, already locked in id order
SET status = 'preempted', preempted_at = :now, preempted_by_spot_id = b.id,
    preempted_by_class_rank = b.class_rank, preempted_by_rate_cents = b.rate_cents
FROM booking.spots b
WHERE v.id = ANY(:victims) AND b.id = ANY(:bumpers) AND b.break_id = v.break_id;
SET CONSTRAINTS booking.spots_separation IMMEDIATE;  -- 23P01 here, not at COMMIT
-- then the guarded update from 7.2 with need = new seconds - freed seconds
```

It all runs in a savepoint. The snapshot is read from the bumping row in SQL, not from Python, and
the `CHECK` proves the order on it. `booking.spot.preempted.v1` goes to the outbox for each victim.

### 9.2 Makegoods

A makegood offer is a replacement spot, held through the normal hold path (purpose `makegood`).
**Accept** confirms that hold and marks the bumped spot `made_good`; the hold's clock check refuses
a late accept. **Reject** releases it. **Expiry** is section 8.2. The backlog is every preempted
spot with no open offer and no accepted or rejected one, so an expired offer puts its spot back.

Traffic or an agent creates offers by hand (phase 3); the makegood planner proposes them
automatically (phase 4): the first break by `airs_at`, then `id`, in the line's daypart and flight
that has room and no separation conflict, and airs at least 24 hours from now so the buyer can
answer. It tries at most 5 candidates, each in its own savepoint
(so only one break is locked at a time); none left → the spot stays on the backlog.

## 10. Events and background work

A booking has to change Postgres **and** tell other systems. Writing to both separately is the
dual-write problem: a crash in between loses the message, or announces a change that rolled back.
So the booking transaction writes events to `outbox`, a relay publishes them (at least once), and
the consumer applies its effect and records the message id in `inbox` in **one transaction**. That
is **effectively once** for effects in the consumer's own database, which is all the core has.

### 10.1 Outbox relay

1. Read `WHERE published_at IS NULL ORDER BY id LIMIT 500` in a short transaction, taking no row
   locks. No id cursor: an event that commits late with a smaller id is still found.
2. Publish outside any transaction, in batches of 10, at most 8 in flight.
3. `UPDATE outbox SET published_at = now() WHERE id = ANY(:sent)`.

A crash between 2 and 3 re-sends; the inbox removes the duplicate. The publisher is a port with an
ElasticMQ adapter (SQS-compatible, no account). The adapter knows which queue wants which event type;
a type without a subscriber counts as published. If the queue refuses anything, the loop fails, shows
up in its age metric and slows down, up to 30 s between tries.

### 10.2 Consumer and inbox

One consumer runner; one consumer, `makegood_planner`, on `booking.spot.preempted.v1`:

```
receive → begin → INSERT INTO inbox … ON CONFLICT DO NOTHING
  0 rows → duplicate: commit, delete the message
  else   → apply the effect, commit, delete the message
error → rollback; retryable     → redelivered after a jittered backoff, DLQ after 5 receives
                  not retryable → straight to the DLQ
```

A handler takes one message at a time, so its time limit (10 s) really is shorter than the visibility
timeout (30 s). An error of a type we don't know counts as not retryable.

The planner re-reads the spot instead of trusting message order. If an offer already exists (made by
hand meanwhile), it does nothing; the one-open-offer index is its second guard.

### 10.3 Periodic loops

Plain `async` loops in the worker, run by one loop runner: take the loop's advisory lock, run one
iteration under a time limit, record `last_success_at` in `worker_loops`, sleep.

| Loop | Every | Batch | Time limit |
| --- | --- | --- | --- |
| `hold_sweeper` | 5 s | 500 breaks | 10 s |
| `outbox_relay` | 200 ms when idle | 500 events | 10 s |
| `invariant_check` | 60 s | — | 30 s |
| `purge` (keys > 24 h, published events > 7 days, inbox > 14 days) | 1 h | 5,000 rows | 5 min |

Each worker process keeps one dedicated session for these locks; if it dies, another process takes
over. **The lock saves work; it doesn't provide correctness:** every loop must stay correct if two
copies overlap.

### 10.4 Events

CloudEvents 1.0 envelope. Payloads are Pydantic models with JSON Schemas in `docs/events/`, checked
for drift. Consumers must not rely on order.

| Type | When |
| --- | --- |
| `booking.hold.placed.v1`, `.released.v1`, `.expired.v1` | Hold lifecycle, once per hold |
| `booking.spots.confirmed.v1` | A hold confirmed, or a preempting booking made |
| `booking.spot.preempted.v1` | One per bumped spot, with the bumping spot |
| `booking.spot.cancelled.v1` | A confirmed spot cancelled |
| `booking.makegood.offered.v1`, `.accepted.v1`, `.rejected.v1`, `.expired.v1` | Offer lifecycle |

## 11. Failure modes

| Failure | What the user sees | Mitigation | How it's tested |
| --- | --- | --- | --- |
| **Lock queue on a hot break** | `503 lock_timeout` after 2 s, retryable | Short transactions, `lock_timeout`, 100-spot cap | Load test: hot break, wide holds |
| **Hold-expiry storm** | Avails look full for a few seconds; bookings reclaim at once | Set-based sweeps with `SKIP LOCKED`; reclaim | Drill: 10k holds, one `expires_at` |
| **Deadlock** | An invisible retry, or a 503 after 3 | One lock order behind helpers; alert on any | Phase 2 test; drill |
| **A code path loses the guard** | A 500, never an oversell | The capacity `CHECK` (`23514`) | Drill |
| **A migration locks `breaks`** | Bookings wait up to 500 ms per try | `lock_timeout` 500 ms, well below the bookings' 2 s, retried by `ads migrate`; `CONCURRENTLY`, `NOT VALID` then `VALIDATE`, expand then contract; Squawk | Drill |
| **Postgres down or pool exhausted** | `503 dependency_unavailable` | `pool_timeout` 2 s instead of hanging; one connection budget | Phase 1 (`/readyz`); the rest in later.md |
| **Worker down** | Confirm still exact, offers and events wait | Reclaim; the outbox keeps events; loop-age alert | Phase 4: stop and restart |
| **Two copies of a loop** | Nothing | Every loop tolerates overlap | Phases 2 and 4 |
| **Queue down** | Nothing; offers are late | The relay retries; events stay in the outbox | Phase 4: failing publisher |
| **Poison message** | One offer isn't proposed; the spot is on the backlog | DLQ, alert on depth | Phase 4 |
| **Duplicate request or event** | The first response; the effect once | Idempotency keys, inbox | Phases 2 and 4 |

## 12. API and observability

Routes under `/v1/booking`, JSON. The OpenAPI document is committed and checked for drift.

| Method | Path | Notes |
| --- | --- | --- |
| `GET` | `/stations`, `/dayparts`, `/classes-of-time`, `/product-categories`, `/advertisers` | Seeded reference data |
| `GET` | `/avails` | `daypart_id`, `from`, `to`, `length`, `product_category_id`, `advertiser_id`, `class_id`, `rate_cents` |
| `POST` / `GET` | `/orders`, `/orders/{id}`, `/orders/{id}/lines`, `/order-lines/{id}` | Create and read only |
| `POST` / `GET` | `/holds`, `/holds/{id}` | `{order_line_id, spots: [{break_id, position?}], ttl_seconds?}` |
| `POST` | `/holds/{id}/confirm`, `/holds/{id}/release` | `410 hold_expired` when too late |
| `POST` | `/preemptions` | `{order_line_id, break_ids}` → confirmed spots and who was bumped |
| `GET` / `POST` | `/spots`, `/spots/{id}/history`, `/spots/{id}/cancel` | Cancel: confirmed spots that haven't aired |
| `GET` / `POST` | `/makegood-offers`, `/spots/{id}/makegood-offers`, `/makegood-offers/{id}/accept`, `/reject` | `GET` is the agent's work queue |
| `GET` | `/healthz`, `/readyz` | |

- **Auth:** `Authorization: Bearer <api key>`, stored hashed with a role (`ae`, `traffic`, `agent`).
  Real identity later replaces one FastAPI dependency.
- **Errors:** RFC 9457 with a stable `code`, `retryable` and details an agent can act on.
  `409`: `break_full`, `separation_conflict`, `position_taken`, `break_aired`, `break_outside_line` (daypart or
  flight), `spots_per_week_exceeded`, `preemption_not_possible`, `offer_exists`, `invalid_state`.
  Others: `internal_error` 500 (a bug on our side, never with its details), `hold_expired` 410, `validation_failed` and `idempotency_key_reused` 422, `not_found` 404, `unauthenticated` 401, `forbidden` 403,
  `request_too_large` 413, `lock_timeout`, `dependency_unavailable` and `request_timeout` 503 (the retryable ones).
- **Idempotency keys**, required on every `POST`: `(client_id, key)`, a hash of the request, the
  response, and an expiry of 24 h. The key row is inserted **in the booking's own transaction**, so a
  concurrent duplicate waits for the first and replays it. Domain errors are stored too: the work
  runs in a savepoint and the key commits with the error. 5xx responses aren't stored.
- **Lists** use keyset cursors, never offsets. Avails aren't paged: the range is at most 35 days. **Body size** is counted while it's received.

**Observability.** structlog JSON logs with `trace_id`; OpenTelemetry to `grafana/otel-lgtm`, with
one dashboard and the alerts below as code in `docker/grafana/`. `ADS_OTEL_TRACE_RATIO` samples
traces (all of them by default, 1 in 10 under load), because tracing took a third of the
API's CPU time per booking (profiled locally, not committed). The
outbox row and the message carry `traceparent`, so one trace runs from a preemption request to the
makegood offer it caused. Gauges are set for every label value on each collection, 0 when empty,
and every worker process reports them, so a hung one is noticed.

| Metric | Phase | Alert |
| --- | --- | --- |
| `booking_capacity_violations`, `booking_counter_drift_breaks`, `booking_separation_violations` | 2 | any > 0 |
| `booking_requests_total{op, outcome}` | 2 | — |
| `booking_lock_wait_seconds` | 2 | p99 > 500 ms |
| `booking_tx_retries_total{reason}` | 2 | any deadlock |
| `hold_expiry_lag_seconds` (oldest expired, still-held spot) | 2 | > 30 s |
| `worker_loop_last_success_age_seconds{loop}` | 2 | > 60 s + 3 × interval |
| `makegood_backlog` | 3 | — |
| `outbox_lag_seconds`, `dlq_depth` | 4 | > 30 s; > 0 |

One more alert uses OpenTelemetry's own HTTP metric: any `500`.

## 13. Module boundaries and config

```
src/ad_sales/
  platform/      config, db, loops, outbox, inbox, idempotency, http, telemetry. Knows no module.
  booking/
    public.py    the interface other modules may use: service Protocol, DTOs, event models
    domain/      entities, preemption and separation policy, errors
    services/    use cases; ports.py
    adapters/    repositories, publisher
    api/  loops/  consumers/
    wiring.py    builds the module
  intake/        phase 2 of the wider project; an empty package for now
  entrypoints/   api.py, worker.py, cli.py, demo.py (a page at /demo when ADS_ENV=dev)
```

Import-linter contracts, in `pyproject.toml` from phase 1:

- **Layers** in booking, top to bottom: `wiring` → `api | loops | consumers | adapters` (which don't
  import each other) → `services` → `domain` → `public`.
- **`intake` may import only `booking.public`** (or consume booking's events), never its internals
  or tables. `booking` never imports `intake`, and `platform` imports neither.
- **`domain` and `public` are framework-free:** no FastAPI, SQLAlchemy or `platform`.

**Config:** one `Settings` (prefix `ADS_`) that refuses to start when related values disagree. The
first two checks exist from phase 1; the others arrive with their settings, in phases 2 and 4:

- the connection budget in section 3 (process counts are settings too);
- `lock_timeout < statement_timeout <` request timeout (2 s, 5 s, 15 s);
- sweeper interval ≤ 15 s, a quarter of the minimum hold TTL;
- the consumer's time limit `<` the queue's visibility timeout; inbox retention ≥ queue retention.

## 14. Key decisions

| Decision | Why | Given up |
| --- | --- | --- |
| Ordered row locks + guarded update, READ COMMITTED | No retry loop in the common case; a stable view of the break; a `CHECK` behind it | Option C's fast path: the benchmark showed no gain worth a second write path |
| Separation as a deferrable exclusion constraint | Allows bookends, refuses competitors, and lets a bumper replace its competitor in one transaction | GiST upkeep on every spot insert (the benchmark includes it) |
| Preempting confirms at once, on its own endpoint | A free hold can't destroy a paid booking | No "hold while I check with the buyer" for a preempting spot |
| Orders and lines can't be edited | Copies on spots can't go stale; no `If-Match` or versions needed | Corrections mean cancelling and rebooking |
| Sweeper + clock-checked confirm + reclaim | Exact where it matters, no new system | ~1 s precision on idle breaks |
| **Dual writes: outbox + idempotent consumer** | Nothing lost, no broker in the booking path | **Rejected:** commit-then-publish with a sweeper (python-todo's Redis-restart postmortem); 2PC (blocking, poorly supported); Celery (no transactional enqueue, asyncio glue); a custom job runner (already learned in python-todo); Temporal (starting a workflow is itself a dual write, and media-processing covers it). A makegood approval wait of days is where a durable workflow would fit later |
| Loops guarded by advisory locks, no job queue | A few periodic sweeps need no more | Cron expressions, run history |
| Counter kept in code, not by a trigger | Explicit, set-based, easy to explain | Drift is detected, not impossible |
| Makegood offers hold their replacement | Accepting can't fail on capacity | Inventory tied up while the buyer decides |
| Idempotency key in the booking transaction | No "in progress" state to recover | A duplicate waits for a slow first request |
| Python stack from the stack notes, without Celery | The practice target | — |

**Known gaps:** political-ad rules; stations that sell units, not seconds; separation by time
across breaks; preemption can split a bookend pair, and the makegood for the lost half is an
ordinary spot.
