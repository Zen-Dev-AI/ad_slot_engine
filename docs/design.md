# System design: ad sales platform (booking)

_Phase 0 of the [plan](plan.md). Last updated: 2026-12-21. Status: approved 2026-12-21 (revision 2)._

Nothing here is built yet. Every claim is a commitment for the build: when the code disagrees,
one of them is fixed in the same change ([AGENTS.md](../AGENTS.md)). The load test (phase 8) is
compared against section 3.

## At a glance

**Problem.** A regional broadcast group (5 local TV stations) sells commercial time in its
programs. Two account executives sell the last 30 seconds of a break at the same moment; two car
dealers land in the same break; a higher-paying spot bumps a cheaper one and nobody offers the
buyer a makegood. This system is the booking core that makes those impossible or visible.

**Requirements.** Check avails; hold spots with a TTL; confirm, release, cancel; preempt by class
of time and rate (respecting notice periods), with a makegood offer the buyer accepts or rejects.
**Zero oversells** under any concurrency. Hold / confirm p99 < 400 ms at 200 holds/s; 100
concurrent holds on one break resolve within 1 s with no 5xx.

```mermaid
flowchart LR
    client([AE tools / agents / k6]) -->|HTTPS| api[api<br/>FastAPI]
    api -->|bookings: row locks| pg[(Postgres primary<br/>booking + outbox + inbox)]
    api -->|browse avails| rep[(replica)]
    api -->|browse cache| redis[(Redis)]
    pg -.->|replication| rep
    worker[worker<br/>periodic loops + consumers] -->|sweep holds,<br/>relay outbox| pg
    worker -->|publish| sns[[SNS topic<br/>ElasticMQ locally]]
    sns --> sqs[[SQS queue per consumer + DLQ]]
    sqs -->|makegood planner,<br/>notifier, projection| worker
    sqs --> ext([ad-sales-agents, intake later])
    api & worker -.->|OTLP| otel[Grafana / CloudWatch]
```

**Key decisions.**

1. **Contention:** lock the breaks a request touches in id order, then one guarded set-based
   `UPDATE … WHERE booked_seconds + need <= capacity`, at READ COMMITTED; a `CHECK` backs it up.
   Separation and preemption order are database constraints too (section 7).
2. **Holds:** confirm is checked against the database clock, so expiry is exact; a sweeper loop
   only gives seconds back, and a booking that finds a break full reclaims its expired holds
   itself. No durable timer per hold (section 9).
3. **Dual writes:** a transactional outbox, relayed to SNS → SQS, with consumers made idempotent
   by an inbox table in their own transaction: effectively-once effects, no broker in the booking
   path, no job queue (section 10).

**Failure modes that matter.** A lock queue on a hot break (`lock_timeout` → retryable 503); a
hold-expiry storm (set-based sweeps, reclaim on contention); a migration locking `breaks`
(Squawk, `lock_timeout`, expand / contract); RDS failover (idempotency keys make in-doubt commits
safe to retry). Full table in section 12.

**Numbers to measure.** Oversells, counter drift, separation violations (all 0, always); lock wait
p50 / p99 on a hot break; hold and avails latency at the targets; hold-expiry lag in a storm;
outbox and consumer lag; behaviour and duration of an RDS failover; cost per hour of the stage.

## 1. Users

| User | What they do here |
| --- | --- |
| Account executive (AE) | Checks avails, places holds, confirms |
| Traffic manager | Owns breaks and capacity, reschedules, preempts, works makegoods |
| Agency buyer (external) | Accepts or rejects makegood offers (through the AE or an agent) |
| Agents (ad-sales-agents, later) | Call the same API through MCP tools: avails, holds, makegoods |
| Sales assistant | Phase 2: reviews AI-extracted orders |

Business metrics: oversell incidents (target 0), separation violations (0), makegood backlog
(count and age), time from hold to confirm.

## 2. Requirements

### Functional

| # | Requirement | When |
| --- | --- | --- |
| F1 | **Reference data:** stations (time zone, broadcast-day start), dayparts, programs, breaks with a capacity in seconds, classes of time, product categories, rate cards | First build |
| F2 | **Orders:** header (agency, advertiser, product, product category, estimate number) and lines (flight, placement, spot length, spots/week, rate, class of time); line revisions | First build |
| F3 | **Check avails:** per break, remaining seconds, separation conflicts and seconds winnable by preemption | First build |
| F4 | **Hold with a TTL:** spots in named breaks for an order line, all or nothing, expiring on its own | First build |
| F5 | **Confirm** before expiry; **release** a hold; **cancel** a confirmed spot | First build |
| F6 | **Preempt:** a higher class (or the same class at a higher rate) bumps a *confirmed* spot from a full break, respecting notice periods | First build |
| F7 | **Makegood offer** per preempted spot: proposed automatically (or by traffic / an agent), held, accepted or rejected, expiring if ignored | First build |
| F8 | **Copy:** commercials by ISCI / Ad-ID and rotation weights per line | First build (data only) |
| F9 | **Booking events** for other systems and agents | First build |
| F10 | **Spot history:** a permanent, append-only record of every change to every spot | First build |
| F11 | **Daily log build:** place ROS / daypart spots, time-based separation, bumps | Stretch (phase 12) |
| F12 | **As-run and reconciliation** | Stretch (phase 13) |
| F13 | **Invoice + affidavit** | Stretch (phase 14) |

**First-build simplification:** the caller names the breaks for a hold, picked from the avails
response. Station-chosen placement (ROS, "any break in the daypart") belongs to the log build.
This keeps the hotel-booking shape the project is for: inventory is a specific room (break).

### Non-functional

| Property | Target |
| --- | --- |
| Correctness | **0** breaks over capacity, **0** separation violations, **0** illegal preemptions, under any concurrency, retries, crashes and failovers; checked continuously (section 13) |
| Hold / confirm latency | p95 < 150 ms, p99 < 400 ms at 200 hold requests/s (Compose, fixed limits) |
| Avails latency | p95 < 100 ms (cached) / < 250 ms (primary) for one station × 4 weeks × one daypart |
| Hot break | 100 concurrent holds on one break: exactly ⌊remaining / length⌋ succeed, the rest `409 break_full` within 1 s, no 5xx |
| Hold expiry | Never confirmable after `expires_at` (database clock); seconds back within 10 s p99, at once when someone needs them |
| Events | Published within 5 s p99 of commit; none lost; consumer effects applied once |
| Retries | Any write retried with the same `Idempotency-Key` within 24 h returns the first result |
| Availability (deployed) | 99.9% for the booking API; writes unavailable ≤ 2 min during an RDS failover; no confirmed booking lost |
| Recovery | RPO ≤ 5 min (point-in-time recovery), RTO ≤ 30 min for a restore |
| Limits | Bodies ≤ 256 KB, enforced while received; ≤ 100 breaks per hold; page size ≤ 200 |
| Operability | api and worker are separate processes, migrations a one-off; env-only config; JSON logs; OTel |

**Out of scope for phase 1:** AI intake (phase 2), a UI, real identity (API keys stand in),
political-ad rules (a known gap, section 18), multiple currencies, national / network inventory,
TIP and EDI formats.

## 3. Scale estimates

Assumptions are marked **(A)**. The headline: **the volume is small; the hard part is correctness
under bursts on a few rows.** Load-test targets sit far above the real volume on purpose.

### Inventory

- **(A)** 5 stations, 24-hour days, ~6 local breaks an hour of 120 s (a blend: affiliates get 2–3
  local minutes an hour in network prime, far more in local news and syndication).
- 144 breaks / station / day → 720 / day → **~263,000 breaks a year**. **(A)** 52 weeks open ahead,
  2 years of history → ~800,000 rows.
- **(A)** Lengths 60% :30, 35% :15, 5% :60 → mean ≈ 26 s → ~4.5 spots in a full break.
  **(A)** 75% sell-through → **~2,450 spots / day, ~900,000 a year.**
- **(A)** ~300 spots per order → ~3,000 orders and ~10,000 lines a year.

### Traffic

- **Writes, normal:** **(A)** a hold covers ~40 breaks → ~60 holds and 60 confirms a day:
  effectively 0.01 writes/s. **(A)** 10% of spots preempted averaged over the year (the planning
  note says 20–40% in busy periods) → ~250 preemptions and makegood offers a day.
- **Reads, normal:** **(A)** 40 AEs × 200 avails queries a day, agents 10× that → ~90,000/day ≈
  **3 reads/s** over an 8-hour day.
- **Peak rush (election season, upfront opening):** **(A)** 200 buyers and agents fire within 10 s,
  each holding 20 of 100 hot breaks: 4,000 reservations in 10 s ≈ **400 break updates/s**, ~40
  attempts per hot break, most for its last 30–60 seconds.
- **Targets:** **200 hold requests/s** (≤ 20 breaks each), **2,000 avails reads/s**, **100
  concurrent attempts on one break**: 10–100× the estimated peak.

### Contention per hot break

Writes to a break serialize on its row; what matters is **how long the lock is held**:

- Single-break hold (lock, update, insert spots and history, commit) ≈ 1–3 ms locally (the WAL
  flush dominates); **(A)** 3–6 ms on RDS multi-AZ (the commit waits for the standby).
- So one hot break takes ~150–500 transactions/s; 100 attempts drain in **≤ 0.7 s**.
- A 20-break hold keeps 20 rows locked for its whole transaction (**(A)** 10–20 ms). 100 of those
  overlapping on one break queue for 1–2 s, past the target. Hence one round trip for the locks,
  set-based statements, nothing slow inside the transaction, ≤ 100 breaks per hold and a
  `lock_timeout` (section 7.3). The "wide holds" load-test scenario measures it.

### Storage

| Table | Rows (2 years) | Size with indexes |
| --- | --- | --- |
| breaks | 800k | ~250 MB |
| spots | 1.8M | ~1.2 GB |
| spot_history (~5 rows per spot, permanent) | 9M | ~3 GB |
| holds, orders, lines, offers | < 300k | < 150 MB |
| outbox (7 days), inbox (14 days), idempotency keys (24 h) | < 100k live | < 100 MB |

About 5 GB over two years. The real storage risk is **bloat**: every booking updates a `breaks`
row, every expiry churns `holds` and `spots` (phase 9 practises it). `spot_history` is the only
table that grows without bound; it gets monthly partitions when it passes ~10M rows.

### Connections

One budget in `Settings` (section 16), validated at startup:

| Role | Processes | Per process | Max |
| --- | --- | --- | --- |
| api | 4 | pool 8 + overflow 4 | 48 |
| worker | 2 | pool 3 + 0, plus 1 direct session for loop locks | 8 |
| migrate | 1 | 1 | 1 |
| **total** | | | **57 < 100 − 3 reserved − 10 headroom** |

Deployed, the pools go through RDS Proxy; the worker's lock session connects to the primary
directly, because session-level advisory locks pin RDS Proxy connections and break under
transaction pooling (section 10.4).

## 4. Architecture

| Process | Does | Scales by |
| --- | --- | --- |
| `api` | The HTTP API | processes / tasks |
| `worker` | Periodic loops (hold sweeper, outbox relay, purges, invariant checks), each run by one process at a time; SQS consumers (makegood planner, notifier, projection), any number in parallel | processes; loops elect a runner by advisory lock, consumers share their queues |
| `migrate` | `ads migrate`, one-off, before the others start | — |

**One modular monolith** (section 16). Postgres is the only source of truth: a booking, its
history rows and the events it emits commit in **one transaction**. SNS / SQS carry events out;
Redis is a cache only. Losing Redis or the queues loses no booking.

## 5. Data model

All tables live in the Postgres schema `booking` (intake gets its own in phase 2). IDs are UUIDv7
(Postgres 18 `uuidv7()` or Python 3.14 `uuid.uuid7()`): time-ordered, so inserts stay at the
B-tree's right edge. Timestamps `timestamptz` (UTC); money integer cents; lengths integer seconds.

```mermaid
erDiagram
    stations ||--o{ dayparts : defines
    stations ||--o{ programs : airs
    stations ||--o{ classes_of_time : defines
    stations ||--o{ rate_cards : prices
    programs ||--o{ breaks : contains
    dayparts ||--o{ breaks : "falls in"
    advertisers ||--o{ orders : places
    agencies ||--o{ orders : "buys for"
    product_categories ||--o{ orders : classifies
    orders ||--o{ order_lines : has
    classes_of_time ||--o{ order_lines : "sold as"
    order_lines ||--o{ holds : reserves
    order_lines ||--o{ spots : schedules
    holds ||--o{ spots : groups
    breaks ||--o{ spots : "placed in"
    spots ||--o{ spot_history : "changes recorded in"
    spots ||--o| makegood_offers : "preempted → offered"
    advertisers ||--o{ copy : owns
    order_lines ||--o{ copy_rotations : rotates
    copy ||--o{ copy_rotations : "rotated in"

    stations { uuid id PK
        text call_sign UK
        text time_zone "IANA"
        time broadcast_day_start "e.g. 05:00" }
    dayparts { uuid id PK
        uuid station_id FK
        text code
        time starts
        time ends
        int2 days_mask }
    programs { uuid id PK
        uuid station_id FK
        text name }
    breaks { uuid id PK
        uuid station_id FK
        uuid program_id FK
        uuid daypart_id FK
        timestamptz airs_at
        date broadcast_date
        int capacity_seconds
        int booked_seconds
        text status "open, closed"
        int version }
    classes_of_time { uuid id PK
        uuid station_id FK
        text code
        text kind "fixed, with_notice, immediate"
        int rank "higher wins"
        interval notice }
    rate_cards { uuid station_id PK
        uuid daypart_id PK
        uuid class_id PK
        int length_seconds PK
        daterange valid "PK, WITHOUT OVERLAPS"
        bigint rate_cents }
    orders { uuid id PK
        uuid agency_id FK
        uuid advertiser_id FK
        text product
        uuid product_category_id FK
        text estimate_number
        text status
        int version }
    order_lines { uuid id PK
        uuid order_id FK
        daterange flight
        text placement "break, daypart, ros, fixed_position, adjacency, bookend"
        uuid daypart_id FK
        int length_seconds
        int spots_per_week
        bigint rate_cents
        uuid class_id FK
        int version }
    holds { uuid id PK
        uuid order_line_id FK
        text purpose "sale, makegood"
        text status "active, confirmed, released, expired"
        timestamptz expires_at
        int version }
    spots { uuid id PK
        uuid order_line_id FK
        uuid break_id FK
        uuid hold_id FK
        text status "held, confirmed, preempted, cancelled, expired, made_good"
        int length_seconds
        uuid product_category_id "from the order"
        timestamptz airs_at "follows the break"
        bigint rate_cents "sold terms"
        int class_rank "sold terms"
        text class_kind "sold terms"
        interval notice "sold terms"
        timestamptz hold_expires_at "while held"
        text position "any, first, last"
        timestamptz preempted_at
        uuid preempted_by_spot_id FK
        int preempted_by_class_rank "snapshot"
        bigint preempted_by_rate_cents "snapshot" }
    spot_history { uuid id PK
        uuid spot_id FK
        timestamptz at
        text from_status
        text to_status
        jsonb changed "old and new values"
        text actor
        text reason
        text trace_id }
    makegood_offers { uuid id PK
        uuid preempted_spot_id FK
        uuid hold_id FK "held replacement"
        text status "offered, accepted, rejected, expired"
        timestamptz expires_at }
    copy { uuid id PK
        uuid advertiser_id FK
        text code UK "ISCI or Ad-ID"
        text code_kind
        int length_seconds
        daterange valid }
    copy_rotations { uuid order_line_id PK
        uuid copy_id PK
        int weight }
```

Not drawn: `agencies`, `advertisers`, `product_categories`, `api_clients` (hashed key, role),
`idempotency_keys`, `notifications` (the AE's in-app inbox), `avails_projection` (a read model),
and the plumbing in section 10: `outbox`, `inbox`, `worker_loops`.

### Why spots carry values from their break and line

The invariants in section 6 are then checks on one row or one table, which the database enforces
with `CHECK`s and indexes instead of joins in triggers. The values aren't all the same kind:

- **Sold terms** (`rate_cents`, `class_rank`, `class_kind`, `notice`, `length_seconds`): what the
  spot was sold at. A snapshot by meaning, as on an invoice line, not a cache of the line.
- **`airs_at`** follows the break: it's a copy, kept equal by one update path (section 6.2).
- **Preemption facts** (`preempted_at`, `preempted_by_*`): a snapshot of the moment of
  preemption, never updated again.

### Broadcast calendar

A station's broadcast day starts at `broadcast_day_start` (e.g. 05:00), so a 01:30 airing belongs
to the previous day. `breaks.broadcast_date` is computed from `airs_at`, the station's IANA zone
and that start (`zoneinfo`, DST included). Broadcast weeks run Monday to Sunday; that's what
"spots per week" counts.

### Constraints and indexes that matter

| Object | Definition | Why |
| --- | --- | --- |
| Capacity | `breaks CHECK (booked_seconds BETWEEN 0 AND capacity_seconds)` | The backstop behind section 7 |
| Break identity | `breaks UNIQUE (station_id, airs_at)` | One break per station per moment |
| Separation | `spots UNIQUE (break_id, product_category_id) WHERE status IN ('held', 'confirmed')` | Same-category spots can't share a break; dead spots don't count |
| Bookends | `spots UNIQUE (break_id, position) WHERE position IN ('first', 'last') AND status IN ('held', 'confirmed')` | One first and one last |
| Preemption order | `CHECK (preempted_at IS NULL OR (preempted_by_spot_id IS NOT NULL AND (preempted_by_class_rank, preempted_by_rate_cents) > (class_rank, rate_cents)))` | Higher class, then higher rate, on the values recorded at preemption |
| Fixed is never preempted | `CHECK (preempted_at IS NULL OR class_kind <> 'fixed')` | |
| Notice | `CHECK (preempted_at IS NULL OR class_kind <> 'with_notice' OR preempted_at <= airs_at - notice)` | No with-notice spot preempted inside its window |
| Held spots expire | `CHECK ((status = 'held') = (hold_expires_at IS NOT NULL))` | |
| Rate card | `rate_cards PRIMARY KEY (station_id, daypart_id, class_id, length_seconds, valid WITHOUT OVERLAPS)` | Postgres 18 temporal key: one rate per slot per day |
| Lines | `CHECK (NOT isempty(flight))`, length `IN (15, 30, 60)`, `spots_per_week > 0`, `rate_cents >= 0` | |
| Copy code | `CHECK (code_kind = 'isci' AND code ~ '^[A-Z]{4}[0-9]{4}$' OR code_kind = 'ad_id' AND code ~ '^[A-Z0-9]{11}[HD]?$')` | Checked at the edge too |
| History is append-only | `spot_history`: `UPDATE` / `DELETE` revoked from the app role, and a trigger raising on either | Permanent record for billing disputes |
| Sweeper | `spots (hold_expires_at) WHERE status = 'held'` | Expiry scans touch only live holds |
| Avails | `breaks (station_id, daypart_id, airs_at) INCLUDE (capacity_seconds, booked_seconds) WHERE status = 'open'` | Index-only avails scans |
| Live spots per break | `spots (break_id) WHERE status IN ('held', 'confirmed')` | Separation and preemption reads |
| Makegoods | `spots (airs_at) WHERE status = 'preempted'`; `makegood_offers UNIQUE (preempted_spot_id) WHERE status = 'offered'` | Backlog query; one open offer per preempted spot (also what makes the planner idempotent) |
| Outbox | `outbox (id) WHERE published_at IS NULL` | The relay reads only what's unpublished |
| Inbox | `inbox PRIMARY KEY (consumer, message_id)`, `(processed_at)` | Dedupe and purge |
| Idempotency | `idempotency_keys PRIMARY KEY (client_id, key)`, `(expires_at)` | Lookup and purge |

Every foreign key has an index on the referencing column (a migration test checks the catalog).

## 6. Invariants

### 6.1 How each is enforced

| Invariant | Enforced by | In the DB? |
| --- | --- | --- |
| **Never exceed break capacity** | Lock the breaks, then a guarded `UPDATE … WHERE booked_seconds + :need <= capacity_seconds` (section 7); `CHECK` as backstop | The counter, yes. That `booked_seconds` equals the sum of live spot lengths is kept by the code (same transaction as every spot change) and checked every minute by the invariant loop (`booking_counter_drift_breaks` = 0). A trigger maintaining the counter would make it provable; given up for set-based clarity (section 17) |
| **Competitive separation** (same break) | Partial unique index; `23505` on it → `409 separation_conflict` | Yes, race-safe without a lock |
| Separation by time | Stretch (log build): `EXCLUDE USING gist (product_category_id WITH =, tstzrange(airs_at - sep, airs_at + sep) WITH &&) WHERE (live)` with `btree_gist` | Later |
| **Preemption order** (class, then rate; fixed never) | The service picks victims under the break lock (section 7.4); the `CHECK`s prove what it recorded | Yes, at the moment of preemption |
| **Notice periods** | The service skips victims inside their window; the notice `CHECK` rejects it if the service is wrong | Yes. `preempted_at` is `now()` in the same statement, which a test pins |
| Only confirmed spots are preempted | The victim query selects `status = 'confirmed'` | Code |
| Spots per week on a line | Counted under the line's row lock | Code |
| No confirm after expiry | `UPDATE holds SET status = 'confirmed' WHERE id = :id AND status = 'active' AND expires_at > clock_timestamp()` | Yes, by the database clock |
| Live spots air when their break airs | One reschedule path (6.2); the invariant loop checks `booking_airs_at_drift` = 0 | Code + check |
| Every spot change is in the history | A statement-level `AFTER INSERT OR UPDATE` trigger on `spots` with transition tables writes `spot_history` (set-based, same transaction; actor, reason and trace id from `SET LOCAL ads.*` set by the unit of work) | Yes: no write path can forget it |

Every DB-enforced invariant has a test that bypasses the service and writes the violating row
directly, expecting the constraint error.

### 6.2 When a break moves or a rate changes

Programs get rescheduled and rates renegotiated. The rule: **the database checks the preemption
rules at the moment of preemption, on values frozen at that moment; afterwards nothing refreshes
them.** Two defined update paths change the live copies:

- **Reschedule a break** (`PATCH /breaks/{id}`, traffic, `If-Match`): under the break lock,
  refuse with `409 spots_outside_flight` if a live spot would leave its line's flight or daypart
  (traffic moves or cancels those first); update the break, then `UPDATE spots SET airs_at = :new
  WHERE break_id = :id AND status IN ('held', 'confirmed')` in the same transaction; history rows
  and a `booking.break.rescheduled.v1` event follow. Lowering capacity below `booked_seconds` is
  refused (`409 capacity_below_booked`); the `CHECK` agrees.
- **Revise a line's terms** (`POST /order-lines/{id}/revisions`, `{rate_cents?, class_id?,
  effective_from}`): lock the line, then the breaks of its live spots airing on or after
  `effective_from` (sorted), and update those spots' sold terms. Earlier spots keep the terms they
  were sold and aired at, which is what the invoice needs.

Preempted, cancelled and made-good spots are terminal and never touched by either path, so their
`CHECK`s keep describing what was true when it happened.

**Why not a composite foreign key with `ON UPDATE CASCADE`** (the first draft proved the bumping
spot's class and rate with a foreign key to `spots (id, class_rank, rate_cents)`): a cascade would
rewrite history. Cutting the bumping line's rate next month would cascade into the victim's row,
and the order `CHECK` would then either block a legitimate renegotiation or, worse, make a past,
legal preemption look illegal. The order only has to hold when the preemption happens. So the
victim stores a snapshot, written by `UPDATE spots v SET preempted_by_class_rank = b.class_rank,
preempted_by_rate_cents = b.rate_cents, … FROM spots b WHERE b.id = :bumper`: the values come
from the bumping row in SQL, not from Python, and the row `CHECK` proves the order on them. What
is given up: the database no longer proves the snapshot matched the bumper's row; that rests on
one statement, which a test pins.

## 7. Contention deep dive: the last 30 seconds of a hot break

A late-news break: 120 s capacity, 90 s booked. 100 holds for :30 spots arrive within a second;
exactly one may win. Some of those requests also hold 19 other breaks.

### 7.1 Options

| Option | How | Correct? | Under contention | Fits here? |
| --- | --- | --- | --- | --- |
| **A. Row lock** | `SELECT … ORDER BY id FOR UPDATE`, check, `UPDATE`, commit | Yes, at READ COMMITTED | Waiters queue; throughput = 1 / lock hold time | Also freezes the break's spots for the separation and preemption reads |
| **B. Optimistic version** | `UPDATE … WHERE version = :v`; 0 rows → re-read, retry | Yes | Bad: 99 of 100 fail each round and retry: O(n²) work, second-long tails | Right for low-contention edits (orders with `If-Match`), not inventory |
| **C. Atomic conditional update** | `UPDATE breaks SET booked_seconds = booked_seconds + :len WHERE id = :id AND booked_seconds + :len <= capacity_seconds RETURNING …` | Yes: a waiter re-checks the `WHERE` against the newly committed row (EvalPlanQual) | As good as A, one round trip fewer; losing is cheap | Perfect for the counter, but gives no stable view of the break's spots |
| **D. Advisory lock** | `pg_advisory_xact_lock(hash(break_id))` | Only if every writer remembers it | Same queueing as A | Only useful when there's no row to lock; here there is |
| E. SERIALIZABLE | SSI over any of the above | Yes | `40001` aborts grow with contention | Buys nothing when the conflict is one known row |

### 7.2 The pick: ordered row locks + a guarded set-based update, at READ COMMITTED

One write path (`lock_breaks`, then the guarded update) for holds, preemption, makegoods,
reschedules, cancellations and the sweeper:

```sql
-- 1. Lock every break the request touches, in id order, in one round trip.
SELECT id, capacity_seconds, booked_seconds
FROM booking.breaks
WHERE id = ANY(:break_ids) AND status = 'open'
ORDER BY id
FOR UPDATE;

-- 2. Guarded set-based update: every break gets its seconds or the request fails.
UPDATE booking.breaks b
SET booked_seconds = b.booked_seconds + r.need, version = b.version + 1
FROM unnest(:break_ids, :needs) AS r(break_id, need)
WHERE b.id = r.break_id AND b.booked_seconds + r.need <= b.capacity_seconds
RETURNING b.id;
-- fewer rows than requested → roll back to the savepoint, 409 break_full listing the full breaks

-- 3. Insert the spots in one multi-row INSERT; the separation index may raise 23505 here.
```

The lock gives the service a stable view of the break for separation and preemption; the guard
and the `CHECK` keep capacity safe even if a future path skips the lock. Option C alone saves a
round trip on single-break holds: the phase 3 benchmark runs A–D on the same workload and records
the numbers in `docs/contention.md`; if C wins clearly, it becomes a fast path and section 17
gets the numbers.

**READ COMMITTED** because every conflict is on rows we lock explicitly. Rule: a read that a
decision depends on happens after the lock on the rows it concerns.

### 7.3 Deadlock avoidance and timeouts

- **One global lock order:** `order_lines` → `breaks` → `holds` → `spots`, each by id. Every
  multi-row lock is one `SELECT … ORDER BY id FOR UPDATE` (Postgres locks rows in sorted order:
  the lock step sits above the sort), behind one helper. A test fails if `FOR UPDATE` appears
  outside the lock helpers. `UPDATE … FROM` never takes the first lock on several rows: it
  promises no order.
- **Timeouts** (`SET LOCAL` per transaction, from `Settings`): `lock_timeout = 2s`,
  `statement_timeout = 5s`, `idle_in_transaction_session_timeout = 10s`; Postgres's
  `deadlock_timeout` stays 1 s. `Settings` checks `lock_timeout < statement_timeout <` request
  timeout `<` the load balancer's 60 s idle timeout.
- **Nothing slow inside a transaction:** no HTTP, Redis or SNS / SQS calls while row locks are
  held. Validation, rate lookups and cache reads happen before; cache deletes and publishing after.

### 7.4 Preemption inside the same path

With `on_full: "preempt"` (traffic or AE role) and a break short of room: with the break already
locked, pick victims among its **confirmed** spots that rank strictly below the new spot
(`(class_rank, rate_cents) < (new.class_rank, new.rate_cents)`), not `fixed`, outside their notice
window: lowest class first, then lowest rate, then most recently booked, just enough seconds. Lock
them (sorted), set `preempted`, `preempted_at = now()` and the snapshot from the bumping row,
decrement the counter, insert the new spot, and write `booking.spot.preempted.v1` to the outbox,
all in one transaction. The makegood planner picks it up from there (section 10.3). Not enough
preemptible seconds → `409 preemption_not_possible` saying what blocked it.

### 7.5 Retry rules

| Failure | SQLSTATE | Who retries | How |
| --- | --- | --- | --- |
| Deadlock | `40P01` | The service, whole transaction | Up to 3 attempts, jittered 10–50 ms then 50–200 ms; expected 0, logged as an error (a lock-order bug) |
| Serialization failure | `40001` | Same | Only reachable if a path raises isolation |
| Lock timeout | `55P03` | **The client** | `503 lock_timeout`, `retryable: true`, `Retry-After: 1`; retrying inside would hide overload |
| Capacity / separation / notice | — | Nobody | `409` with details |
| Connection lost during `COMMIT` | `08xxx` | The client, same `Idempotency-Key` | Outcome unknown; the key makes the retry safe |

`retryable` is declared on each error type. The API's problem mapping, the transaction retry
decorator, the loop runner and the consumer runner all ask the error, never decide it themselves.

## 8. API

Routes under `/v1/booking`, JSON. The OpenAPI document is generated and committed
(`docs/openapi.json`) so agents and the MCP gateway can be generated from it; a test fails on drift.

### 8.1 Resources

| Method | Path | Notes |
| --- | --- | --- |
| `GET` | `/stations`, `/stations/{id}/dayparts`, `/programs`, `/classes-of-time`, `/product-categories` | Reference data; `ETag`, cacheable |
| `GET` / `PATCH` | `/breaks`, `/breaks/{id}` | List with `station_id`, `from`, `to`, `daypart_id`; `PATCH` (traffic, `If-Match`) reschedules or changes capacity (section 6.2) |
| `GET` | `/avails` | `station_id`, `from`, `to`, `daypart_id`/`program_id`, `length`, `product_category_id`, `class_id`, `consistency=browse\|strong`; per break `remaining_seconds`, `separation_conflict`, `preemptible_seconds`, `as_of`, `source` |
| `POST` / `GET` / `PATCH` | `/orders`, `/orders/{id}` | `Idempotency-Key` on create; `If-Match` on `PATCH` |
| `POST` / `GET` / `PATCH` | `/orders/{id}/lines`, `/order-lines/{id}` | Flight changes refused once spots exist |
| `POST` | `/order-lines/{id}/revisions` | Rate / class from a date (section 6.2) |
| `POST` / `GET` | `/holds`, `/holds/{id}` | `{order_line_id, breaks: [{break_id, position?}], ttl_seconds, on_full: "reject"\|"preempt"}` → `201` with `expires_at` |
| `POST` | `/holds/{id}/confirm`, `/holds/{id}/release` | `Idempotency-Key`; confirm needs `If-Match`; `410 hold_expired` |
| `GET` | `/spots`, `/spots/{id}`, `/spots/{id}/history` | History from `spot_history` |
| `POST` | `/spots/{id}/cancel` | Confirmed spots only |
| `GET` | `/makegood-offers` | `status`, `order_id`: the makegood agent's work queue |
| `POST` | `/spots/{id}/makegood-offers` | Manual offer (traffic or agent) when the planner found nothing |
| `POST` | `/makegood-offers/{id}/accept`, `/reject` | Accept confirms the held replacement; reject releases it |
| `POST` / `GET` / `PUT` | `/copy`, `/order-lines/{id}/rotation` | Copy registry and rotation |
| `GET` | `/notifications` | The caller's notifications (written by the notifier consumer) |
| `GET` | `/healthz`, `/readyz` | Liveness; readiness (primary reachable, migrations at head) |

**Auth (stand-in):** `Authorization: Bearer <api key>`, stored hashed (SHA-256 with a server-side
pepper) in `api_clients` with a role: `ae`, `traffic`, `agent`, `readonly`. Role checks are one
FastAPI dependency; real identity (OIDC) later replaces only it.

### 8.2 Built to be called by agents

- **RFC 9457 errors** with extension members agents branch on: `code` (stable, listed in
  `docs/errors.md`, generated from the error registry; removing one fails a test), `retryable`,
  `retry_after_s`, and details such as `full_breaks: [{break_id, remaining_seconds}]`.

  | Code | Status | Retryable |
  | --- | --- | --- |
  | `validation_failed` | 422 | no |
  | `break_full`, `separation_conflict`, `preemption_not_possible`, `notice_period_violated`, `spots_per_week_exceeded`, `spots_outside_flight`, `capacity_below_booked` | 409 | no |
  | `hold_expired` | 410 | no |
  | `not_found` | 404 | no |
  | `version_mismatch` | 412 | no (re-read, then decide) |
  | `precondition_required` | 428 | no |
  | `idempotency_key_reused` | 422 | no |
  | `request_too_large` | 413 | no |
  | `rate_limited` | 429 | yes |
  | `lock_timeout`, `dependency_unavailable` | 503 | yes |

- **Idempotency keys** (the IETF `Idempotency-Key` draft), required on every non-safe `POST`:
  `(client_id, key)`, a hash of method + path + body, the stored response, `expires_at` = 24 h.
  The key row is inserted **in the booking's own transaction**: a concurrent duplicate blocks on
  the unique index until the first commits, then replays it, so there's no "in progress" state to
  recover after a crash. Domain errors (`409`s) are stored too: the work runs in a savepoint, a
  domain error rolls back to it and the key commits with the error. 5xx responses aren't stored.
  Same key, different body → `422`. An expired key is free again (`ON CONFLICT DO UPDATE … WHERE
  expires_at <= now()`), and the purge loop deletes expired keys.
- **`If-Match`:** orders, lines, breaks and holds carry `version` and send `ETag: "<version>"`;
  updates are conditional on it; no row → `412`; no header → `428`.
- **Cursor pagination:** keyset on `(sort key, id)`, an opaque versioned base64url cursor,
  `limit` ≤ 200, `next_cursor: null` on the last page.
- **Size limit while receiving:** ASGI middleware rejects a declared `Content-Length` over 256 KB
  at once and counts chunked bodies, stopping at the limit with `413` and `Connection: close`.
- **Rate limits per client** (phase 6): a Redis token bucket per `client_id`, a per-process limiter
  when Redis is down, so a looping agent can't starve AEs.

## 9. Holds and expiry

A hold is a group of `held` spots for one order line with one `expires_at` (default 15 min,
1 min–24 h; makegood holds up to 7 days). Its seconds count against capacity while it lives.
Confirm flips the hold and its spots in one transaction; release and expiry give the seconds back.

**Expiry is decided by the clock, not the sweeper.** Confirm checks `expires_at >
clock_timestamp()` under the hold's row lock, so *who may confirm* is exact. Only the return of
*capacity* can lag.

### 9.1 Sweeper loop vs a durable timer per hold

| | Sweeper loop | Durable timer per hold (Temporal) |
| --- | --- | --- |
| How | Every 5 s, expire held spots with `hold_expires_at <= now()` in batches of 500 | One workflow per hold sleeps until `expires_at`, then expires it |
| Precision | ≤ 5 s plus batch time; exact where it matters through reclaim on contention | ~1 s, independent of volume |
| Expiry storm (10k holds in one minute) | 20 set-based batches, seconds in total; lag is a metric | 10k timers firing together: 10k transactions competing with live bookings |
| Consistency | Hold, expiry time and capacity commit together | Starting the workflow is a second write next to the hold (a dual write) to reconcile |
| Operations | Nothing new | A Temporal cluster, its database, workers, versioning |

**Pick: the sweeper.** Correctness never depends on the timer, the precision gap is closed where
someone wants the seconds, storms are cheaper set-based, and no system is added.

**Reclaim on contention:** when the guarded update finds a break short (or the separation index
conflicts with a spot whose hold has expired), the same transaction, which already holds that
break's lock, expires that break's spots of expired holds and retries once. It decrements this
break only and marks those holds `expired` (order breaks → holds is kept); their spots in other
breaks wait for the sweeper, already dead for confirm.

### 9.2 One sweep

1. `SELECT DISTINCT break_id FROM spots WHERE status = 'held' AND hold_expires_at <= now() LIMIT 500`.
2. Lock those breaks in id order with `SKIP LOCKED`: a break busy with a booking waits for the next
   round, so the sweeper never queues behind the rush.
3. Lock their expired, still-`active` holds (sorted, `SKIP LOCKED`) and set them `expired`; one
   confirmed a moment ago is `confirmed` and isn't touched.
4. Flip their spots in the locked breaks to `expired` and decrement each break by its sum, one
   `UPDATE … FROM (VALUES …)` on rows already locked. For `makegood` holds, mark the offer
   `expired` in the same statement batch.
5. Outbox `booking.hold.expired.v1` (and `booking.makegood.expired.v1`), commit. Repeat while
   batches are full, within the loop's time limit.

## 10. Events and background work

### 10.1 Dual writes

A booking has to change Postgres **and** tell other systems. Writing to both is the dual-write
problem: a crash between them loses the message or sends one for a change that rolled back.

**Outbox + idempotent consumer:** the booking transaction writes its events to `outbox`, a relay
publishes them afterwards (at-least-once), and each consumer applies its effect and records the
message id in its `inbox` in **one transaction**. Publish at least once + apply at most once =
**effectively once** for every effect that lives in the consumer's database. Effects outside it
(an email, a call to another API) are at-least-once, made safe by that system's own idempotency
key; none exist in the first build.

Rejected alternatives are in section 17.

### 10.2 The outbox relay

`outbox`: `id` (UUIDv7), `aggregate_type`, `aggregate_id`, `aggregate_version`, `type`,
`payload` (jsonb), `traceparent`, `occurred_at`, `published_at`. The relay loop (section 10.4):

1. Read a batch: `SELECT … FROM outbox WHERE published_at IS NULL ORDER BY id LIMIT 500`, in a
   short transaction that takes no row locks.
2. Publish outside any transaction: SNS `PublishBatch` of 10, at most 8 in flight.
3. Mark what was sent: `UPDATE outbox SET published_at = now() WHERE id = ANY(:sent) AND
   published_at IS NULL`.

A crash between 2 and 3 re-sends; overlapping relays (if the loop lock is ever lost) send
duplicates. Both are what the inbox is for, so the relay needs no claim tokens. It selects by
`published_at IS NULL`, not a cursor on `id`, so an event from a transaction that committed late
(with a smaller UUIDv7) is never skipped. Published rows are purged after 7 days.

**Locally:** ElasticMQ (SQS-compatible, no account) with one queue per consumer; the local
publisher adapter fans out to each queue itself. moto's server mode could emulate SNS too; not
adopted, because SNS fan-out (topic, subscriptions, filter policies) is tested where it runs, on
AWS (phase 10). **On AWS:** one standard SNS topic `booking-events`, one standard SQS queue per
consumer with a DLQ, raw message delivery, filter policies on `type`.

### 10.3 Consumers and the inbox

`inbox`: `(consumer, message_id)` primary key, `processed_at`. **One consumer runner** for every
consumer:

```
receive (long poll, ≤ 10) → begin
  INSERT INTO inbox (consumer, message_id) ON CONFLICT DO NOTHING
  0 rows → duplicate: commit, delete the message
  else   → apply the handler's change, commit, delete the message
error → rollback, then ask the error:
  retryable     → ChangeMessageVisibility to a jittered backoff; SQS redelivers; DLQ after 5 receives
  not retryable → send to the DLQ with the error code, delete
```

| Consumer | On | Does | Idempotent through |
| --- | --- | --- | --- |
| `makegood_planner` | `spot.preempted` | Finds the first eligible break, deterministically (by `airs_at`, then `id`): same station and the line's daypart, inside the flight, room for the length, separation free, and creates a makegood offer holding it, through the normal booking path; none found → the spot stays on the backlog for traffic or the agent | Inbox, and the one-open-offer-per-spot unique index |
| `notifier` | `hold.expired`, `spot.preempted`, `makegood.*` | Writes the AE's `notifications` | Inbox |
| `avails_projection` | `hold.*`, `spot.*`, `break.*` | Keeps a per-break fill read model for reporting, off the hot table | Natural key: `INSERT … ON CONFLICT (break_id) DO UPDATE … WHERE excluded.version > avails_projection.version` (no inbox needed) |

Consumers in this repo share the booking database, so the inbox sits next to the effect. External
consumers (ad-sales-agents, intake later) keep their own inbox. `Settings` checks each consumer's
time limit is below its queue's visibility timeout, and the inbox's 14-day retention is at least
the queues' message retention, so a duplicate can't outlive its dedupe row.

### 10.4 Periodic loops

Plain `async` loops in the worker process, all run by **one loop runner**: take the loop's lock →
run one iteration under `asyncio.timeout(time_limit)` → record `last_success_at` in
`worker_loops` → on error, ask the error (retryable: log and wait an interval; not retryable: log
at error, count it) → sleep the interval.

**One copy at a time:** each loop has a fixed advisory-lock key. Each worker process holds one
dedicated session to the primary (not through PgBouncer or RDS Proxy) and tries
`pg_try_advisory_lock(key)` there; the process that holds it runs the loop, the others try again
each interval. If that session dies (process crash, failover), the lock goes with it and another
process takes over. **The lock is an efficiency guard, not a correctness mechanism:** if two
copies ever overlap, the sweeper's `SKIP LOCKED` and conditional updates, the relay's duplicates
(deduped by inboxes) and the idempotent purges stay correct.

| Loop | Every | Batch | Time limit |
| --- | --- | --- | --- |
| `hold_sweeper` (holds and makegood offers) | 5 s | 500 spots | 20 s |
| `outbox_relay` | continuously, 200 ms when idle | 500 rows, 10 per publish, 8 in flight | 10 s per batch |
| `purge` (idempotency keys, published outbox > 7 days, inbox > 14 days) | 1 h | 5,000 rows | 5 min |
| `invariant_check` (and the gauges in section 13) | 60 s | — | 30 s |

Each loop is batched and set-based and makes no network call while it holds row locks. The only
loop that talks to the network, the relay, holds none.

**Not covered: the log build** (stretch, phase 12) is real queued work (one job per station-day,
retries, possibly minutes long). Open question for that phase; Procrastinate is the candidate
because it enqueues in the same transaction.

### 10.5 Events

CloudEvents 1.0 envelope (`id`, `source: /booking`, `type`, `time`, `subject` = aggregate id),
plus `aggregate_version`, which consumers use to drop stale events (standard SNS / SQS don't keep
order). Types are `booking.<aggregate>.<verb>.v1`; payloads are Pydantic models with JSON Schemas
generated into `docs/events/` and checked for drift.

| Type | When | Consumers |
| --- | --- | --- |
| `booking.hold.placed.v1` | Hold created | projection |
| `booking.hold.confirmed.v1` | Confirmed | projection; intake later; billing later |
| `booking.hold.released.v1`, `booking.hold.expired.v1` | Seconds returned | projection, notifier |
| `booking.spot.cancelled.v1` | Confirmed spot cancelled | projection; billing later |
| `booking.spot.preempted.v1` | Bumped (with the bumping spot) | makegood planner, notifier, projection; ad-sales-agents |
| `booking.makegood.offered.v1`, `.accepted.v1`, `.rejected.v1`, `.expired.v1` | Offer lifecycle | notifier; ad-sales-agents; billing later (credit on reject) |
| `booking.break.rescheduled.v1`, `booking.break.capacity_changed.v1` | Traffic changes a break | projection, notifier |
| `booking.line.revised.v1` | Terms revised from a date | billing later |
| `booking.order.created.v1`, `.updated.v1` | Orders | intake (phase 2) |

## 11. Caching availability without serving stale avails

**Rule: the cache may answer browsing; it never decides a booking.** Holds, confirms and
preemptions check capacity on the primary under the row lock. The worst a stale cache can do is
show an avail that's gone (the hold gets `409 break_full` with the true remaining seconds) or hide
one for its TTL.

| Data | Read from | Cache | Invalidation |
| --- | --- | --- | --- |
| Stations, dayparts, programs, classes, categories, rate cards | Redis, then primary | 10 min TTL | Deleted after the committing change |
| Break skeleton (id, airs_at, capacity) per station-day | Redis, then replica | 1 h TTL | Deleted after a reschedule or capacity change |
| Remaining seconds (`/avails?consistency=browse`) | Redis, then replica | **5 s TTL**, value carries the break `version` and `as_of` | The writer deletes the keys after commit (best effort); the TTL bounds the rest |
| `/avails?consistency=strong` | Primary | none | — |
| Holds, spots, orders, offers, anything behind a write | Primary | never | — |

- **Replica reads are lag-checked:** each API process samples `now() -
  pg_last_xact_replay_timestamp()` every second; above 1 s (a setting, validated `<` the avails
  TTL), browse reads go to the primary and say `source: primary`.
- **No thundering herd:** misses for one key are collapsed per process (singleflight); keys are
  per station-day, so an avails query is a few `MGET`s.
- **Redis down:** a circuit breaker opens after 5 failures in 10 s, browse reads go to the replica,
  and a per-process concurrency limit protects the database. The write path never reads Redis.

## 12. Failure modes

| Failure | What the user sees | Mitigation | How it's tested |
| --- | --- | --- | --- |
| **Postgres down** | `503 dependency_unavailable`, `Retry-After`; `/readyz` fails; cached browsing keeps working | `pool_pre_ping`; `pool_timeout` 2 s → 503 instead of hanging; loops and consumers retry (retryable errors) | Phase 9: stop Postgres under k6; only 503s, no confirmed booking lost |
| **RDS failover** | ~1–2 min of write 503s; in-flight commits in doubt | RDS Proxy; idempotency keys make in-doubt retries safe; synchronous standby; the loop-lock sessions die and are retaken | Phase 10: FIS reboot with failover under k6; invariants 0 afterwards |
| **Replica lag** | Browse avails up to 1 s stale, or `source: primary` | Lag-checked routing; writes never read the replica | Phase 9: Compose replica with `recovery_min_apply_delay = 10s` |
| **Redis down** | Browsing slightly slower | Circuit breaker, replica fallback, concurrency limit | Phase 9: stop Redis under the browse scenario |
| **Hold-expiry storm** | Breaks look full for a few seconds after their holds lapse | Reclaim on contention; set-based sweeps with `SKIP LOCKED`; `hold_expiry_lag_seconds` alert | Phase 9: 10k holds with one `expires_at` under the rush scenario |
| **Deadlocks** | Invisible retry, or `503` after 3 | Global lock order behind one helper; retry on `40P01`; alert on any | Phase 3 test that reverses the order and sees `40P01`; phase 8 random-order wide holds expect 0 |
| **Lock queue on a hot break** | `503 lock_timeout` after 2 s, retryable | `lock_timeout`, short transactions, 100-break cap | Phase 8 hot-break and wide-hold scenarios |
| **Connection exhaustion** | `503` after `pool_timeout` | One validated budget; PgBouncer locally, RDS Proxy on AWS | Phase 9: the validator refuses an over-budget config; bypass it to see `too many clients`, fix with PgBouncer |
| **A migration locks a hot table** | All bookings stall behind `ACCESS EXCLUSIVE` | Migrations run with `lock_timeout = 2s` and retry; `CONCURRENTLY`; `NOT VALID` then `VALIDATE`; expand / contract; Squawk in `just check` | Phase 9: a naive `ALTER TABLE breaks …` under k6, then the safe version |
| **Missing index under load** | Slow avails or sweeps | `pg_stat_statements` panel; `EXPLAIN` tests on hot queries | Phase 9: drop the avails index, find it blind |
| **Table bloat** | Slower scans, growing disk | Per-table autovacuum; `fillfactor` 80 on `breaks` for HOT updates | Phase 9: simulated week of churn, `pgstattuple` before and after |
| **Worker down** | Confirm still exact; seconds come back late; events and makegood offers wait | Reclaim on contention; the outbox keeps events; alerts on loop last-run age and outbox lag | Phase 9: stop all workers 5 min, measure catch-up |
| **Loop lock lost mid-run** | Nothing | Two copies may briefly overlap, which every loop tolerates | Phase 3/5 tests run two copies of each loop at once |
| **SNS / SQS unavailable** | Nothing for users; consumers lag | Relay retries with backoff; nothing leaves the outbox unpublished | Phase 5: failing publisher; phase 10: the queue policy removed |
| **Poison message** | One consumer's work stalls for that message only | Non-retryable → DLQ at once; retryable → DLQ after 5 receives; DLQ depth alert | Phase 5: a malformed event and a handler that always fails |
| **Duplicate request or event** | The first response replayed; the effect once | Idempotency keys; inbox; natural keys | Phases 2, 3, 5: concurrent duplicates, crash between commit and ack |
| **Oversized or slow request** | `413` / timeout | Size limit while receiving; Uvicorn timeouts | Phase 2: chunked bodies over the limit |

## 13. Observability

OpenTelemetry for traces and metrics, structlog JSON logs carrying `trace_id`. Locally
`grafana/otel-lgtm`; deployed, ADOT to CloudWatch and X-Ray (the aws-deploy setup).

**Logs:** events with fields (`log.info("hold_placed", hold_id=…, break_ids=…)`), bound
`request_id`, `trace_id`, `client_id`; loops bind the loop name, consumers the message id. No keys
or bodies.

**Traces:** API → service → SQL; the outbox row carries the writer's `traceparent`, the relay sends
it as a message attribute, and the consumer continues it, so one trace runs from a preemption
request to the makegood offer it caused.

**Metrics** (gauges are set for **every** label combination on each collection, 0 for empty
buckets, from the enums, so nothing lingers):

| Metric | Kind | Alert |
| --- | --- | --- |
| `booking_capacity_violations`, `booking_counter_drift_breaks`, `booking_separation_violations`, `booking_airs_at_drift` | gauges, invariant loop | any > 0, page |
| `booking_requests_total{op, outcome}` | counter | — (the `break_full` share is a business signal) |
| `booking_lock_wait_seconds` (time in `lock_breaks`) | histogram | p99 > 500 ms |
| `booking_tx_retries_total{reason}` | counter | deadlocks > 0 |
| `holds_active`, `holds_expired_total`, `holds_reclaimed_on_contention_total` | gauge, counters | — |
| `hold_expiry_lag_seconds` (oldest expired-but-held spot) | gauge | > 30 s |
| `makegood_backlog{age_bucket}` (preempted, no outcome yet) | gauge | oldest > 48 h |
| `outbox_unpublished`, `outbox_lag_seconds` (oldest unpublished) | gauges | lag > 30 s |
| `consumer_lag_seconds{consumer}` (now − event `time` at processing), `consumer_messages_total{consumer, outcome}` (`applied`, `duplicate`, `retried`, `dead_lettered`) | histogram, counter | lag p99 > 60 s |
| `sqs_queue_depth{queue}`, `dlq_depth{queue}` (sampled from SQS) | gauges | DLQ > 0 |
| `worker_loop_last_success_age_seconds{loop}` (from `worker_loops`, readable by any process) | gauge | > 3 × interval |
| `worker_loop_runs_total{loop, outcome}`, `worker_loop_duration_seconds{loop}` | counter, histogram | — |
| `idempotency_replays_total` | counter | — |
| `db_pool_in_use{role}`, `db_pool_wait_seconds{role}` | gauge, histogram | wait p99 > 100 ms |
| `replica_lag_seconds`, `avails_reads_total{source}` | gauge, counter | lag > 5 s |
| `cache_requests_total{result}`, `cache_circuit_open` | counter, gauge | open > 1 min |
| HTTP RED (OTel semantic conventions) | | 5xx > 1% |

**Postgres:** `pg_stat_statements` top SQL, `pg_locks` / `pg_stat_activity` wait events sampled
every 10 s, `pg_stat_database.deadlocks`, dead tuples and autovacuum per table, connections by
state.

**Dashboard (as code, committed):** invariants (four big zeros) and booking outcomes; hot-break
contention (lock wait, retries, `lock_timeout`s); holds and makegoods (active, expiry lag, backlog
by age); events (outbox lag, consumer lag, queue and DLQ depth); loops (last-run age, duration);
dependencies (pools, replica lag, cache, Postgres waits and top SQL); HTTP RED.

## 14. Deployment

**Local first:** Docker Compose with `postgres:18` (primary + streaming replica), PgBouncer (phase
9), `redis:8`, ElasticMQ, `grafana/otel-lgtm`, and `api`, `worker`, `migrate` with CPU and memory
limits so load tests repeat. Infra in Compose and the app on the host for daily work; everything in
Compose (`--profile app`) for load tests and break-it.

**Deployed (phase 10), reusing aws-deploy's CDK patterns:** VPC with private subnets; ALB (HTTPS);
ECS Fargate `api` (2 tasks, 0.5 vCPU / 1 GB, Graviton) and `worker` (2 tasks, 0.25 / 0.5 GB:
two, so a loop's lock is taken over when one dies); `migrate` as a one-off task; RDS for
PostgreSQL 18 multi-AZ (`db.t4g.medium`) + read replica; RDS Proxy; ElastiCache Valkey
(`cache.t4g.micro`); SNS topic + SQS queues with DLQs; Secrets Manager; ADOT to CloudWatch / X-Ray;
budget alarm. `cdk destroy` after each session.

**Rough cost (us-east-1, on demand; re-checked with the Pricing Calculator in phase 10):**

| Item | ~$/month always on |
| --- | --- |
| Fargate: 2 × api + 2 × worker | 50 |
| ALB | 22 |
| RDS `db.t4g.medium` multi-AZ + read replica + 3 × 50 GB gp3 | 160 |
| RDS Proxy | 22 |
| ElastiCache Valkey `cache.t4g.micro` | 12 |
| NAT gateway (one AZ) + data, or VPC endpoints | 40 |
| CloudWatch, X-Ray, Secrets Manager, SNS / SQS, ECR | 20 |
| **Total** | **~$325 / month ≈ $0.45 / hour** |

Run only during sessions (~20 h a month) that is about **$10**. The always-on figure answers
"what would this cost in production".

## 15. At 10×

50 stations (a national rep firm): 8M breaks and 18M spots over two years, still one primary.
`breaks`, `spots` and `spot_history` get monthly partitions by `broadcast_date`, so sweeps and
avails touch current partitions and old ones detach; more replicas for browsing; consumers scale
with their queues. What doesn't change is **contention per hot break**: one row, one lock hold
time, whatever the station count. Past ~300 writes/s on one break, the answer would be
sub-counters per class of time summed for the check, which TV inventory won't need.

## 16. Module boundaries and config

One modular monolith: one FastAPI app, one worker, one database, modules with hard edges.

```
src/ad_sales/
  platform/            config, db (engines per role, UnitOfWork), loops (runner + advisory locks),
                       outbox (relay), inbox (consumer runner), idempotency, http (problems,
                       size limit, pagination, auth), cache, telemetry. Knows no module.
  booking/
    public.py          the module's interface: BookingService Protocol, DTOs, event models
    domain/            entities, value objects, policies (preemption order, separation), errors
    services/          use cases; ports.py (Protocols for repositories, cache, clock)
    adapters/          db (schema "booking", repositories), cache
    api/               the /v1/booking router
    loops/             hold sweeper, invariant check
    consumers/         makegood planner, notifier, avails projection
    wiring.py          builds the module from platform pieces
  intake/              phase 2, same shape; schema "intake"
  entrypoints/         api.py (app factory), worker.py (loops + consumers in one TaskGroup), cli.py
```

`intake` calls booking only through `ad_sales.booking.public` or by consuming booking events, never
its tables or internals. External callers use the HTTP API. The import-linter rules exist from
phase 1:

```toml
[tool.importlinter]
root_packages = ["ad_sales"]
include_external_packages = true

[[tool.importlinter.contracts]]
name = "booking is layered"
type = "layers"
layers = [
  "ad_sales.booking.wiring",
  "ad_sales.booking.api | ad_sales.booking.loops | ad_sales.booking.consumers | ad_sales.booking.adapters",
  "ad_sales.booking.services",
  "ad_sales.booking.domain",
  "ad_sales.booking.public",
]

[[tool.importlinter.contracts]]
name = "intake sees only booking's public interface"
type = "forbidden"
source_modules = ["ad_sales.intake"]
forbidden_modules = [
  "ad_sales.booking.domain", "ad_sales.booking.services", "ad_sales.booking.adapters",
  "ad_sales.booking.api", "ad_sales.booking.loops", "ad_sales.booking.consumers",
  "ad_sales.booking.wiring",
]

[[tool.importlinter.contracts]]
name = "booking doesn't know intake"
type = "forbidden"
source_modules = ["ad_sales.booking"]
forbidden_modules = ["ad_sales.intake"]

[[tool.importlinter.contracts]]
name = "the platform knows no module"
type = "forbidden"
source_modules = ["ad_sales.platform"]
forbidden_modules = ["ad_sales.booking", "ad_sales.intake"]

[[tool.importlinter.contracts]]
name = "domain and public are framework-free"
type = "forbidden"
source_modules = ["ad_sales.booking.domain", "ad_sales.booking.public"]
forbidden_modules = ["fastapi", "sqlalchemy", "redis", "aioboto3", "ad_sales.platform"]
```

The database matches: booking's tables in schema `booking`, intake's in `intake`; when intake gets
its own worker it connects as a role with no grants on `booking`.

**Config, validated together:** one `Settings` (pydantic-settings, prefix `ADS_`) whose model
validators fail startup when values that depend on each other disagree:

- connection budget: Σ processes × (pool + overflow) per role, plus one lock session per worker,
  ≤ `max_connections` − reserved − headroom. Process counts are settings read by the entrypoints,
  so Compose and CDK set only those, never pool sizes;
- `lock_timeout < statement_timeout <` request timeout `<` load balancer idle timeout;
- each loop's time limit `<` its alert threshold (3 × interval); hold-sweeper interval ≤ minimum
  hold TTL / 4;
- each consumer's time limit `<` its queue's visibility timeout; inbox retention ≥ queue message
  retention;
- replica max lag `<` avails cache TTL; idempotency TTL ≥ 24 h.

## 17. Key decisions

| Decision | Why | Given up |
| --- | --- | --- |
| Python stack from the stack notes (FastAPI, Pydantic v2, SQLAlchemy 2.1 async + Alembic, psycopg 3, structlog, uv, Ruff, ty, pytest) **without Celery** | Practice target; nothing here needs a task queue (below) | — |
| **Dual writes: transactional outbox + idempotent consumers (inbox or natural keys)** | Effectively-once effects with one database transaction per side; no broker in the booking path | At-least-once delivery to plan for; an inbox per consumer. **Rejected:** commit-then-publish with a sweeper (python-todo's Redis-restart postmortem: lost messages and a recovery sweeper); 2PC / XA (blocking, poorly supported by SNS / SQS and RDS Proxy); Celery (no transactional enqueue, asyncio glue); a custom job runner (the lesson python-todo already taught); Temporal (doesn't help synchronous contention, starting a workflow is itself a dual write, and media-processing already covers it). The makegood approval wait, which can last days, is where a durable workflow would fit, as a later option |
| Periodic loops with an advisory-lock guard, not a job queue | The background work is a few periodic sweeps; a lock per loop is all the coordination needed, and correctness never rests on it | Scheduling features (cron expressions, history per run beyond `worker_loops`) |
| Ordered row locks + guarded set-based update, READ COMMITTED | Correct with no retry loop in the common case; stable view for separation and preemption; `CHECK` backstop | Option C's one-round-trip fast path (measured in phase 3) |
| Separation, preemption order, notice and fixed as constraints | The database proves them, races included | Denormalized columns on `spots` |
| Sold terms and preemption facts are snapshots; only `airs_at` is refreshed, by one path | History stays true when breaks move or rates are renegotiated; no cascades | The DB doesn't prove the preemption snapshot matched the bumping row (one pinned statement does) |
| `spot_history` by statement-level trigger with transition tables | Complete by construction and set-based; permanent and append-only | A trigger to know about; ~3 GB / 2 years |
| Counter maintained in code, not by trigger | Explicit, set-based, easy to explain | Drift detected (invariant loop), not impossible |
| Callers name breaks; ROS placement at log build | Keeps the contention problem sharp | Station-placed inventory in the first build |
| Sweeper + clock-checked confirm + reclaim on contention | Exact where it matters, storm-friendly, no new system | ~1 s timer precision on idle breaks |
| Only confirmed spots can be preempted | Holds are short and aren't sales | A top-class buyer may wait out a hold's TTL |
| Makegood offers hold the replacement; the planner proposes them | Acceptance can't fail on capacity; reuses the hold path | Inventory tied up while the buyer decides |
| Idempotency key in the booking transaction | No in-progress state to recover | A duplicate waits for a slow first request |
| ElasticMQ locally, SNS fan-out tested on AWS | No account, SQS-compatible; fan-out tested where it runs | SNS behaviour isn't exercised locally (moto server mode could) |
| Redis for browsing only, 5 s TTL | A cache can't cause an oversell | Browse avails up to 5 s stale |
| API keys with roles | Real enough for agents; one dependency to replace | No SSO |
| CDK in TypeScript (`infra/`) | Reuses aws-deploy's constructs as they are | A second language in the repo |
| Modular monolith, import-linter from day one | Phase 2 can't erode the boundary by accident | Some ceremony with one module |

## 18. Known gaps and review decisions

**Known gaps (decided, not in phase 1):**

- **Political advertising:** lowest unit charge, reasonable access and candidate spots' preemption
  rules drive the election peak in real stations. A later phase (stretch 15).
- **Units vs seconds:** some stations sell breaks in units; seconds only here.
- **Time-based separation, ROS placement, copy checks:** the log build (stretch 12).

**Decided after review (2026-12-21):**

1. **Log build execution** is decided when phase 12 starts; Procrastinate (transactional enqueue on
   Postgres) is the candidate.
2. **Single-break fast path:** the phase 3 benchmark decides, and its numbers are recorded in
   `docs/contention.md` whichever way it goes.
3. **`spot_history` actor and reason** come from `SET LOCAL ads.*` settings set by the unit of
   work. Fallback if that proves fragile (e.g. behind RDS Proxy): `changed_by` / `change_reason`
   columns on `spots`, set in the same `UPDATE` as the change and copied by the trigger, so no
   session state is involved.
4. **Makegood planner policy:** "first eligible break" is enough for the first build, provided it
   is deterministic (candidates ordered by `airs_at`, then `id`) and respects separation and the
   line's daypart.
