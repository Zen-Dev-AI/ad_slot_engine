# Implementation plan

_Last updated: 2026-12-23. Status: approved 2026-12-23 (revision 3)._

The booking core of a TV ad sales company, from the ad-sales-platform planning note (kept outside
this repo). The design is [design.md](design.md). The focus is contention, holds, preemption and
reliable events. **The project is done after phase 6**; everything else is in [later.md](later.md).

## Rules for every phase

- **Done means** the listed tests pass in `just check`, design.md is updated where the build
  differed (same commit), and the status table is filled in.
- **Docs are claims.** OpenAPI and event schemas are committed with drift tests; a test checks the
  metric names in design.md against the code.
- **Raw results are committed** in `bench/results/` and `loadtest/results/`.
- A branch per phase, Conventional Commits.

## Stack

Python 3.14, FastAPI, Pydantic v2, SQLAlchemy 2.1 (async), Alembic, psycopg 3, Postgres 18,
structlog, OpenTelemetry → `grafana/otel-lgtm`. uv, Ruff, ty, import-linter, pre-commit, `just`.
pytest, testcontainers, hypothesis. From phase 4: ElasticMQ. From phase 5: k6, Squawk. Versions are
pinned at bootstrap after checking current docs.

## Phases

### 1. Bootstrap

- **Prerequisites:** a current `uv`, `just` and Docker Desktop on Windows. WSL2 was
  considered and dropped: without Celery, little here needs it.
- **Two ways to run it:** everyday coding and tests on Windows (`just dev`, `just test`) with
  Postgres and Grafana in Docker; the whole app in Linux containers (`docker compose --profile app
  up`) to check it works on Linux, and later for load tests and drills.
- **Built:** the uv project (package `ad_sales`, empty modules so the import contracts bind), Ruff,
  ty, import-linter, pre-commit (Ruff, gitleaks), `.gitattributes` (LF), the `justfile`, `Settings`
  with the connection-budget and timeout validators (the others come with their settings), JSON logs, `/healthz` and `/readyz`, Alembic creating schema `booking`, and
  Compose with Postgres and otel-lgtm, on ports the other projects don't use. One event-loop
  factory for the API, worker and tests, because psycopg's async mode doesn't work with Windows'
  default loop. A multi-stage, non-root Dockerfile, and the API, worker (idle until phase 2) and
  migrations under Compose's `app` profile. A GitHub Actions workflow running `just check` on Linux.
- **Tests:** each `Settings` validator refuses its bad combination; `/readyz` with Postgres stopped;
  migrations up → down → up; a forbidden import fails the contracts; on Linux, the worker exits
  cleanly on a stop signal.
- **Done:** `just check` green from a clean clone on Windows, and on Linux in GitHub Actions;
  `just up` healthy; `docker compose --profile app up` serves `/readyz`.

### 2. Holds and contention

- **Built:** the design section 5 schema (offers come in phase 3; outbox and inbox in phase 4) with
  its constraints and history triggers; seed data (5 stations, 52 weeks of breaks); minimal order
  and line creation; API keys, problem errors, size limit, cursors, idempotency keys; `/avails`;
  hold, confirm, release, cancel; the lock helpers and retry decorator; `free_expired` in the
  sweeper and in reclaim; the loop runner with `hold_sweeper`, `purge` and `invariant_check`; the
  phase 2 metrics in design section 12; `bench/contention.py` with options A–D on the full booking
  flow, and a pgbench script comparing A and C on the database alone.
- **Tests:**
  - **constraints:** the violating row written directly for each one, including preemption order,
    fixed, notice and airing; history rows for set-based inserts and updates;
  - **hot break:** 100 concurrent holds, exactly ⌊remaining / length⌋ succeed, the rest `409`;
  - **bookends:** a pair from one advertiser fits and adds 60 seconds for two :30s, not 30; a
    same-category competitor is refused;
  - **expiry:** confirm racing expiry never ends both confirmed and expired; a hold over two breaks,
    one locked during the sweep, returns all its seconds by a later sweep, and separately after a
    reclaim; its status changes to expired once; a 10k-hold storm;
  - **aired breaks:** holding, confirming and cancelling are refused; `expires_at` is capped at the
    earliest air time;
  - **deadlocks:** overlapping holds in random orders give none; with the lock helper reversed, a
    `40P01` appears;
  - **order terms:** the app role can't update an order's advertiser or category;
  - **idempotency:** replay, a different body, 20 concurrent requests with one key, an expired key;
  - **loops:** the lock is taken over when its session dies; two overlapping copies stay correct;
  - **stateful (hypothesis):** random hold / confirm / release / cancel / expire against a model,
    invariants after every step.
- **Done:** benchmark numbers in `docs/contention.md`, with whether the design's pick stands.

### 3. Preemption and makegoods

- **Built:** `POST /preemptions` (conflicts first, then room; the deferred swap; confirmed at once);
  makegood offers created by hand, held, accepted, rejected and expired; the backlog and its metric.
- **Tests:**
  - victim choice as a table: class, rate, most recent, fixed, notice window, held spots;
  - a preempting request never leaves a bumped victim without a confirmed bumper, including when it
    fails or crashes halfway;
  - a higher-class spot bumps a same-category competitor, in a full break and in one with room; both
    spots of a competitor's bookend pair go; one ineligible competitor refuses the request;
  - a multi-break request that can't win one break changes nothing;
  - preempting racing a hold and a cancel on the same break; an aired break is refused;
  - offers: late accept, one open offer under concurrent creation, no offer in an aired break;
  - the stateful test gains preempt, offer, accept and reject.
- **Done:** avails → hold → confirm → preempt → offer → accept / reject in one integration test.

### 4. Outbox and the makegood planner

- **Built:** outbox rows in every booking transaction, event models and schemas, the `outbox_relay`
  loop, the ElasticMQ publisher, the consumer runner with the inbox, the `makegood_planner`, `purge`
  for both tables, `traceparent` end to end.
- **Tests:** a rolled-back booking emits nothing; `hold.expired` is sent once for a hold freed over
  two sweeps; a relay crash between publish and mark applies once; a late commit with a smaller id
  is still sent; concurrent duplicates apply once; retryable and poison messages; failing publisher;
  worker stopped mid-message and restarted (on Linux); the planner is deterministic, respects
  separation and daypart, and leaves the spot on the backlog when nothing fits.
- **Done:** a preemption produces a held makegood offer through the queue.

### 5. Load test and break it

- **Built:** fixed CPU and memory limits on the Compose `app` profile. k6 scenarios: **hot
  break** (100 clients, one break), **rush** (200 clients, 20 breaks each, avails reads alongside)
  and **wide holds** (100 breaks in random orders). `loadtest/verify.sql` fails a run on any
  violated invariant. One Grafana dashboard, as code. Squawk in `just check`.
- **Four drills**, run blind where possible, each fixed and written up in `docs/postmortems/`:

  | Drill | Injected by | Expect |
  | --- | --- | --- |
  | The guard is removed | Patch dropping the guard's `WHERE` | The `CHECK` stops it: 500s, no oversell |
  | Deadlock | Patch locking breaks in another order | `40P01`, retries, the alert |
  | Hold-expiry storm | 10k holds with one expiry during the rush | Expiry lag, reclaim working |
  | A migration locks `breaks` | A naive `ALTER TABLE` during the rush | Bookings stall; redo it safely |

- **Tests:** `verify.sql` finds seeded violations; each drill's fix has a regression test.
- **Done:** `docs/load-test.md` compares results with design sections 2 and 3, **zero oversells in
  every run**; the dashboard and one trace (preemption → outbox → planner → offer) are shown.

### 6. Write it up

- **Built:** the README as a deep-dive story: the problem, my role, one diagram, 2–3 decisions with
  trade-offs, what broke and how I found it, results, "at 10×", what I'd do differently.
- **Done:** a 5-minute walkthrough rehearsed; every number links to a committed result. **The
  project is done.**

### Added after phase 6: the demo pages

- **Built:** one static page at `/demo`, only in development, that uses the public API: hold, confirm,
  bump, answer the makegood offer, and 100 buyers at the same moment. That burst starts on the server,
  because a browser opens about 6 connections at a time.
- **Built next:** `/demo/how-it-works` shows what happens inside, from real measurements: when each of
  the 100 requests waited for a connection and for the row lock, which spots a bump takes and why it is
  refused, and the way of the event from the outbox to the makegood offer. The timings come from
  SQLAlchemy's hooks, so the booking code has no demo code in it.
- **Tests:** the pages don't exist outside development; a rush fills the break and no more; the lock has
  one owner at a time; the event path shows one spot only.

### Added after phase 6: docs to learn from

- **Built:** `concepts/` explains the ideas without code, a README next to the code explains each main
  folder, and the design keeps the decisions. `tests/unit/test_snippets.py` fails when a quoted snippet no
  longer matches its file, or a link leads nowhere.

### Optional extras, in order ([later.md](later.md))

1. **Redis caching and the read replica:** faster browsing that can't cause an oversell.
2. **AWS deploy:** waits for aws-platform's CDK code, which doesn't exist yet.
3. **The remaining failure drills:** missing index, bloat, connections, replica lag, restarts.
4. **Log build, as-run, invoicing, political ads.**

## Status

| Phase | Status |
| --- | --- |
| 0. Design | Done: revision 3 approved 2026-12-23 |
| 1. Bootstrap | Done 2026-12-23 |
| 2. Holds and contention | Done 2026-12-23 |
| 3. Preemption and makegoods | Done 2026-12-23 |
| 4. Outbox and the makegood planner | Done 2026-12-23 |
| 5. Load test and break it | Done 2026-12-23 |
| 6. Write it up | Written 2026-12-23; the 5-minute walkthrough is still to rehearse |
