# ad_slot_engine

The booking core of a TV ad sales company. It sells the seconds in commercial breaks, and it must never
oversell a break, never put two competitors in the same one, and never lose track of a buyer whose spot
got bumped.

Python 3.14, FastAPI, Postgres 18, one modular monolith. A learning project, built to production standards.

![The demo page: 100 buyers want one break with room for 4, and 4 get a spot](docs/img/demo.jpg)

_The demo, at `/demo` in development: 100 buyers ask for the same break at the same moment._

![One line per buyer: they wait for the row lock, and only one has it at a time](docs/img/how-it-works.jpg)

_The same moment from the inside, at `/demo/how-it-works`: the row lock has one owner at a time._

## The problem

Two account executives sell the last 30 seconds of the late news at the same moment. Two car dealers land
in the same break. A higher-paying spot bumps a cheaper one, and nobody offers that buyer a replacement
(a *makegood*). The volume is small, about 60 holds a day; the hard part is staying correct when 100
requests want the same row.

**My role:** a solo project, built with Claude Code. I set the scope and took the design through three
reviewed revisions before any code was written.

```mermaid
flowchart LR
    client([AE tools / agents / k6]) -->|HTTP| api[api<br/>FastAPI]
    api -->|bookings: row locks| pg[(Postgres<br/>booking + outbox + inbox)]
    worker[worker<br/>periodic loops + consumer] -->|sweep holds,<br/>read outbox| pg
    worker -->|publish| q[[queue + DLQ<br/>ElasticMQ]]
    q -->|makegood planner| worker
    api & worker -.->|OTLP| otel[Grafana]
```

## Three decisions

**1. Lock the breaks in one order, then update with a guard, with a `CHECK` behind it.** I measured four
ways to sell the last seconds ([contention](docs/contention.md)). Row locks, a conditional update and
advisory locks are equally fast (169–174 bookings a second on one break), because each waits for the
same commit. Optimistic versions manage 12. Row locks won because they also give a stable view of the
break, which separation and preemption need. *Given up:* nothing measurable in the full flow.

**2. The clock decides when a hold expires, not the cleanup job.** Confirming checks the database's clock,
so an expired hold can't be confirmed even if the sweeper is down, and a booking takes back expired
seconds itself. *Given up:* seconds nobody asks for come back a few seconds late.

**3. A transactional outbox instead of writing to the database and a queue.** The booking and its events
commit together; the consumer records each message in the same transaction as its effect. *Given up:*
events arrive a little later (p99 0.3 s or less in the 6-process runs) and may arrive twice, which the
consumer handles.

The [design](docs/design.md) has the rest, with what was rejected and why.

## What broke, and how I found it

- **Our migrations could stop all bookings.** A drill ran an `ALTER TABLE` behind a long report. The
  migration gave up after 3 s, but bookings queued behind it give up after 2 s: 43 of 851 holds failed
  and the migration never applied. It now gives up after 500 ms and tries again: 0 of 851 failed.
  [Postmortem](docs/postmortems/migration-lock.md)
- **The API ran out of CPU before Postgres did.** At 200 holds a second, 4 processes had a p95 of 2 s.
  Tuning Python wasn't enough; 6 processes were. [Load test](docs/load-test.md)
- **The planner sorted 15,000 breaks to use 5.** One trace showed it: 80 ms, now 2 ms.
- **The database's clock went backwards** by about 1.8 s during a drill, a Docker Desktop effect. Bookings
  stayed correct, because every decision reads one clock after taking its locks.
  [Postmortem](docs/postmortems/expiry-storm.md)

All [four drills](docs/postmortems/README.md), including a deadlock and the capacity guard deleted from
the code: zero oversells.

## Results

| | Target | Measured |
| --- | --- | --- |
| Oversold breaks, in every load test and drill | 0 | **0** |
| 100 buyers, one break, room for 4 | 4 succeed, all answered in 1 s | **4 succeed, slowest [0.5 s](loadtest/results/hot_break-20261223T215917Z.json)** |
| Holds at 200 a second, p95 | < 150 ms | **77–117 ms in 5 of 6 runs**, 230 ms in one, with [6 API processes](docs/load-test.md#the-rush-run-by-run) |
| 10,000 holds expiring at once | seconds back in 10 s | [**~4 s**](docs/postmortems/expiry-storm.md) |

One laptop, load generator included; [how it was measured](docs/load-test.md).

## At 10×

50 stations is 8 million breaks and still one Postgres primary, with monthly partitions, and more API
processes behind a connection pooler. One thing doesn't scale by adding machines: a hot break is one row,
and with a disk commit under its lock it takes about [170 bookings a second](docs/contention.md). That is far
above the 40 attempts expected in the worst rush.

## What I'd do differently

- **Load-test in phase 2, not phase 5.** The API's CPU was the real limit, and I spent the early effort on
  locking options that turned out equal.
- **Measure on a machine that does nothing else.** Another project's tests made one set of results useless,
  and one slow run is still unexplained.
- **Have someone else choose the drills.** I knew what would break, so they tested the defences, not the
  diagnosis.

## Run it

Needs [uv](https://docs.astral.sh/uv/), [just](https://just.systems/) and Docker; the load tests also need
[k6](https://k6.io/).

```sh
just setup      # dependencies and git hooks
just up         # Postgres, ElasticMQ and Grafana (http://localhost:3010)
just migrate
just seed       # stations, 52 weeks of breaks, development API keys
just dev        # the demo: http://localhost:8010/demo, the API: http://localhost:8010/docs
just worker     # in another terminal: sweeper, outbox relay, makegood planner
just check      # everything CI runs
just load up    # a separate stack for load tests; then: just load all, just drill migration
just load down  # remove it, with its data
```

Or the whole app in Linux containers: `docker compose --profile app up --build`.

## Docs

- **[Start here](concepts/README.md)** to learn from the project: the ideas, one request traced through every
  file, and what to rebuild yourself. The main folders have a README next to the code.
- [System design lessons](system-design/README.md): longer pages on the database, locks and the outbox, with the
  alternatives.
- [Design](docs/design.md): requirements, estimates, data model, invariants, contention, holds,
  preemption, events, failure modes, decisions.
- [Contention](docs/contention.md), [load test](docs/load-test.md) and
  [postmortems](docs/postmortems/README.md): measurements, with raw results in the repo.
- [Plan](docs/plan.md): the phases and the tests that prove each one. [Later](docs/later.md): what was
  left out.
- [AGENTS.md](AGENTS.md): how to work in this repo.
