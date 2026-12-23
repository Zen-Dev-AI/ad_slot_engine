# Implementation plan

_Last updated: 2026-12-21. Status: approved 2026-12-21 (revision 2)._

The booking system of a TV ad sales company, built as phase 1 ("booking") of the
[ad-sales-platform](../../zen_dev_projects_planning/projects/ad-sales-platform/README.md) project.
The design is [design.md](design.md). The phases follow the learning loop (design → build →
deploy → load test → break it → tear down → write it up). **The project is done at phase 11**;
phases 12–15 are stretch.

## Rules for every phase

- **Done means:** the listed tests pass in `just check`, design.md is updated where the build
  differed (same commit), and the status table below is filled in.
- **Docs are claims:** what design.md says the code does must be true when the phase that builds
  it closes. Mechanical checks where possible: committed OpenAPI, error codes and event schemas
  each have a drift test; metric names in design section 13 are checked against the metrics
  registry by a test.
- **Raw results are committed:** k6 summaries (`--summary-export`), benchmark CSVs and chaos
  measurements go in `loadtest/results/` and `bench/results/`; anything too big is named in the
  doc as local only.
- **Branch per phase**, Conventional Commits, merged to `main` when done.

## Stack

| Concern | Pick |
| --- | --- |
| Runtime | Python 3.14 (standard build) |
| Web | FastAPI, Uvicorn, Pydantic v2, pydantic-settings |
| Database | Postgres 18, SQLAlchemy 2.1 (async), Alembic, psycopg 3 |
| Background work | Periodic `async` loops guarded by advisory locks; SQS consumers. No task queue |
| Events | Transactional outbox → ElasticMQ locally, SNS → SQS on AWS (aioboto3 behind a port); inbox for consumers |
| Cache | Redis 8 locally, ElastiCache Valkey on AWS |
| Logs, telemetry | structlog, OpenTelemetry → `grafana/otel-lgtm` |
| Tooling | uv, Ruff, ty, import-linter, Squawk (migration lint), pytest, pre-commit, gitleaks, pip-audit, `just` |
| Tests | pytest, anyio plugin, testcontainers (Postgres 18, Redis, ElasticMQ), hypothesis (incl. stateful), polyfactory, time-machine, coverage.py |
| Load, faults | k6, Toxiproxy, PgBouncer |
| Infra | AWS CDK in TypeScript (`infra/`), reusing aws-deploy's constructs |

Versions are pinned in `pyproject.toml` / `uv.lock` at bootstrap, after checking each library's
current docs.

## Phases

### 0. Design ← this phase

- **Built:** `docs/design.md`, this plan, `AGENTS.md`, `README.md`.
- **Done:** reviewed and approved; open questions answered or accepted.

### 1. Bootstrap

- **Prerequisites:** the repo moved into WSL2 (`~/code/zen_dev_ad_slot_engine`, not `/mnt/c`), with
  Docker Desktop's WSL integration, `uv`, `just` and k6 installed there, and the editor and Claude
  Code opened from WSL.
- **Built:** uv project (src layout, package `ad_sales`), `.python-version`, `.gitattributes`
  (`* text=auto eol=lf`), `.gitignore`, `.env.example`. Ruff, ty, import-linter with the contracts
  from design section 16 (empty modules exist so they bind), Squawk, pre-commit (Ruff, `uv lock
  --check`, gitleaks). `justfile`: `setup`, `up`, `down`, `dev`, `worker`, `migrate`, `test`,
  `test-all`, `check`. `Settings` with the cross-field validators and per-role pool sizes in one
  place. structlog JSON logs. App factory with lifespan, `/healthz`, `/readyz`. Alembic with an
  initial migration creating schema `booking`. Multi-stage non-root Dockerfile; `compose.yaml` with
  Postgres 18, Redis, ElasticMQ, otel-lgtm, and the app under `--profile app`. A GitHub Actions
  workflow running `just check` + pip-audit + the Docker build (committed; no remote CI yet).
- **Tests:** every `Settings` validator refuses its bad combination with a clear message;
  `/healthz` and `/readyz` (also with Postgres stopped); migrations up → down → up; import-linter
  passes, and a fixture package with a forbidden import fails it.
- **Done:** `just check` green from a clean clone; `just up` healthy; `docker compose --profile app
  up` serves `/readyz`.

### 2. Core model and invariants

- **Built:** reference data, orders, lines, breaks, spots, holds and `spot_history` with every
  constraint and index in design section 5, and the history trigger (statement-level, transition
  tables, actor / reason / trace id from `SET LOCAL`). Seed CLI (`ads seed`): 5 stations, dayparts,
  programs, classes, categories, rate cards, 52 weeks of breaks; idempotent. Repositories + Unit
  of Work. Platform: RFC 9457 errors and the error registry, API-key auth with roles, size-limit
  middleware, cursor pagination, `If-Match` / `ETag`, idempotency keys (in-transaction, savepoint
  for domain errors, `expires_at`). Order and line endpoints; reference-data reads.
  `docs/openapi.json` and `docs/errors.md` generated and committed.
- **Tests:**
  - one per DB-enforced invariant, writing the violating row directly (capacity, separation,
    bookends, preemption order, fixed, notice, rate-card overlap, copy codes);
  - `spot_history`: every insert and status change of a set-based update writes one row each;
    `UPDATE` / `DELETE` on it fail;
  - every foreign key has an index (catalog query);
  - idempotency: replay; different body → `422`; 20 concurrent requests with one key → one effect;
    an expired key is reusable;
  - `If-Match` → `412` / `428`; cursor pages stay stable while rows are inserted (hypothesis);
  - size limit: declared and chunked bodies over 256 KB → `413` without reading the rest;
  - broadcast date across midnight and both DST changes.
- **Done:** a seeded database; orders and lines through the API; drift tests pass.

### 3. Holds and contention

- **Built:** `/avails` (primary only for now), `POST /holds` (lock helper, guarded set-based
  update, separation, spots per week under the line lock), confirm, release, cancel, reclaim on
  contention. Transaction retry decorator (`40P01`, `40001`); `lock_timeout` → `503`. **The loop
  runner** (advisory lock on a dedicated session, time limit, `worker_loops.last_success_at`,
  classify through the error type) with its first loops: `hold_sweeper` and `purge` (idempotency
  keys). `bench/contention.py`: options A–D from design 7.1 on the same hot-break workload
  (throughput, p50 / p99, aborts, retries).
- **Tests:**
  - 100 concurrent holds on one break (real Postgres, `asyncio.TaskGroup`): exactly ⌊remaining /
    length⌋ succeed, the rest `409 break_full`; counter equals the sum of spots;
  - overlapping multi-break holds in random orders: no deadlock; with the lock helper reversed (a
    test-only switch) a `40P01` appears, proving the test can see one;
  - confirm racing expiry at the boundary, many times: never both confirmed and expired;
  - sweeper: batches, `SKIP LOCKED` behind a busy break, a 10k-hold storm;
  - loop runner: two processes, one runs; killing the holder's session hands the loop over; two
    copies forced to overlap stay correct;
  - hypothesis stateful test (`RuleBasedStateMachine`): random holds / confirms / releases /
    cancels / expiries against a model, invariants after each step.
- **Done:** benchmark results committed with `docs/contention.md` (numbers, and whether the
  design's pick stands); tests green.

### 4. Preemption, makegoods and schedule changes

- **Built:** `on_full: "preempt"` (victim order, notice windows, fixed spots, the snapshot written
  from the bumping row in SQL); manual makegood offers (held replacement; accept → confirm; reject
  → release with a credit flag; expiry inside the sweeper); the backlog query; `GET
  /makegood-offers`. Break reschedule and capacity change (design 6.2), line revisions. Copy
  registry and rotation.
- **Tests:** victim order as a parametrized table (class, then rate, then most recent); a
  with-notice spot inside its window is never chosen, and the `CHECK` catches a bypass; preemption
  racing a hold on the same break; accept after expiry → `410`; one open offer per preempted spot
  under concurrent offers; a reschedule moves live spots' `airs_at` and leaves terminal spots
  untouched; a rate revision after a preemption doesn't affect the preemption's record; `409
  spots_outside_flight`; ISCI / Ad-ID formats (hypothesis).
- **Done:** avails → hold → confirm → preempt → offer → accept / reject runs end to end in an
  integration test and as a scripted `curl` walkthrough.

### 5. Outbox, events and consumers

- **Built:** outbox rows in every booking transaction (with `traceparent`); the `outbox_relay` loop
  (read without locks, publish outside the transaction, mark `WHERE published_at IS NULL`); the
  publisher port with ElasticMQ (local fan-out to one queue per consumer) and in-memory adapters.
  The inbox and **the consumer runner** (inbox insert + effect in one transaction, retryable →
  visibility backoff, non-retryable → DLQ). Consumers: `makegood_planner`, `notifier`,
  `avails_projection` (natural-key upsert guarded by version). `purge` extended to the outbox and
  inbox. Event models, CloudEvents envelope, JSON Schemas in `docs/events/`.
- **Tests:** a rolled-back booking emits nothing; a relay crash between publish and mark re-sends
  and the consumer applies once; a late-committing event (smaller UUIDv7) is still published; a
  duplicate delivered concurrently to two consumer processes applies once; a poison message lands
  in the DLQ without retries; a retryable failure is redelivered after backoff; the projection
  ignores stale versions; publisher down → events wait and go out after; event schema drift.
- **Done:** every event in design 10.5 is emitted by the path the table names, and a preemption
  produces a makegood offer through the planner, each with a test; one trace shows request →
  outbox → consumer.

### 6. Caching and read replicas

- **Built:** Redis for reference data, break skeletons and browse avails (TTL, version, delete after
  commit), singleflight, circuit breaker, `consistency=browse|strong`, `as_of` / `source`. A
  streaming replica in Compose and the lag-checked router. Per-client rate limit (Redis token
  bucket, local fallback).
- **Tests:** the write path never touches Redis (a fake cache that raises there); stale cache →
  `409` with the true remaining seconds; Redis stopped → `source: replica`; lag above the limit →
  `source: primary`; rate limit with Redis up and down.
- **Done:** avails p95 targets met on a short local run (recorded; the real test is phase 8).

### 7. Observability

- **Built:** OTel traces (FastAPI, SQLAlchemy, the relay and consumers linked by `traceparent`);
  every metric in design 13, gauges set for every label combination (0 when empty); the
  `invariant_check` loop; SQS depth and DLQ samplers; Postgres samplers (`pg_stat_statements`,
  locks, wait events, dead tuples); the dashboard as code; alert rules.
- **Tests:** gauges drop to 0 when a bucket empties; loop last-run age rises when a loop stops;
  the metric-names-in-docs test.
- **Done:** `docs/observability.md` with the dashboard during a small burst and one end-to-end
  trace.

### 8. Load test

- **Built:** k6 scenarios against Compose with fixed CPU and memory limits:
  1. **hot break:** 100 VUs racing for one break, over 50 breaks;
  2. **upfront rush:** 200 VUs × 20-break holds over 100 hot breaks; confirm 70%, release 10%,
     let 20% expire;
  3. **wide holds:** 100-break holds overlapping in random orders (deadlock bait);
  4. **browse:** 2,000 avails reads/s with a booking trickle;
  5. **preemption wave:** higher-class holds into full breaks, so the makegood planner is under
     load;
  6. **mixed:** all of them for 10 minutes.
  After every run `loadtest/verify.sql` checks the invariants and the run fails on any non-zero.
- **Tests:** the verify script finds seeded violations.
- **Done:** `docs/load-test.md` compares latency percentiles, throughput, lock wait, retries,
  errors, outbox and consumer lag with design section 3; **zero oversells in every run**; raw
  summaries committed; estimates corrected where measurement disagrees.

### 9. Break it

Run blind where possible: Claude injects, I find it from dashboards, logs and traces, fix it, and
write a postmortem in `docs/postmortems/`.

| Scenario | Injected by |
| --- | --- |
| Race: the guarded `WHERE` removed from one path | A patch on a throwaway branch |
| Deadlocks: one path locks in a different order | Patch |
| Hold-expiry storm: 10k holds expiring together under the rush | k6 + seed |
| Missing index under load (avails or sweeper) | `DROP INDEX` |
| A migration that locks a hot table | A naive `ALTER TABLE breaks …` during k6 |
| Connection exhaustion, fixed with PgBouncer | More processes, validator bypassed |
| Replica lag serving stale avails | `recovery_min_apply_delay`, or the lag check disabled |
| Table bloat on `breaks` / `spots` / `holds` | Simulated week of churn, autovacuum off on one table |
| Consumer poison message / DLQ growth | A malformed event or a handler bug |
| Postgres restart under load; Redis down; all workers down for 5 minutes | `docker compose stop` / Toxiproxy |

- **Tests:** each fix gets a regression test (the doc says which need Docker).
- **Done:** a postmortem per scenario (what users saw, how it was found, root cause, fix, the
  test); `docs/chaos.md` lists them.

### 10. Deploy on ECS

- **Built:** `infra/` CDK app (TypeScript) reusing aws-deploy's constructs: VPC, ALB, ECS `api` and
  `worker`, the migrate task, RDS 18 multi-AZ + replica, RDS Proxy (worker lock sessions direct to
  the primary), ElastiCache Valkey, SNS topic + SQS queues + DLQs with filter policies, Secrets
  Manager, ADOT, budget alarm, cdk-nag. The SNS publisher adapter. A deploy workflow (OIDC) if a
  remote CI exists by then.
- **Tests:** `cdk synth` + cdk-nag in `just check`; a smoke test against the stage, including
  **SNS fan-out**: one event reaches every subscribed queue and filter policies drop what they
  should; k6 rush scenario against the stage; FIS RDS failover under load with invariants verified
  after.
- **Done:** stage numbers next to the local ones in `docs/load-test.md`; the cost estimate replaced
  with the Pricing Calculator figure and the session's actual bill; `cdk destroy` confirmed.

### 11. Write it up

- **Built:** README as the deep-dive story: problem and users, my role, one architecture diagram,
  2–3 key decisions with trade-offs (contention strategy, sweeper vs durable timer, outbox +
  inbox), what broke and how I found it (postmortems), results with numbers (load test, zero
  oversells, failover), cost, "at 10×", what I'd do differently. Practice questions with answers
  in `docs/deep-dive.md`.
- **Done:** a 5-minute walkthrough rehearsed and timed; every number in the README links to a
  committed result. **This is the end of the project.**

### Stretch (not part of "done")

| # | Phase | Done means |
| --- | --- | --- |
| 12 | **Log build** | Per station-day: ROS / daypart placement, time-based separation (the exclusion constraint), bumps as preemptions with makegoods, missing-copy flags. Its execution model (Procrastinate is the candidate) is decided at the start of the phase |
| 13 | **As-run and reconciliation** | Import a generated as-run file, match it to the log; misses and wrong copy become makegood-needed; a reconciliation report |
| 14 | **Invoice + affidavit** | Per order and broadcast month: lines from aired spots at their sold terms, credits for rejected makegoods, an affidavit with air times and ISCI / Ad-ID |
| 15 | **Political advertising** | Lowest unit charge, reasonable access, candidate-spot preemption rules |

## Status

| Phase | Status |
| --- | --- |
| 0 | Done: approved 2026-12-21 (revision 2) |
| 1–11 | Not started |
| 12–15 (stretch) | Not started |

## Decided

- 2026-12-21: Python stack from the stack notes, without Celery, and CDK in TypeScript (design
  section 17).
- 2026-12-21: No job runner or `jobs` table. Event-driven work goes outbox → SNS / SQS → idempotent
  consumers (inbox or natural keys); periodic work runs as advisory-lock-guarded loops.
- 2026-12-21: Holds expire by sweeper + clock-checked confirm + reclaim on contention, not a durable
  timer.
- 2026-12-21: Only confirmed spots can be preempted, never held ones.
- 2026-12-21: ElasticMQ locally; SNS fan-out tested on AWS (moto's server mode noted, not adopted).
- 2026-12-21: Permanent append-only `spot_history`, written in the same transaction as each spot
  change.
- 2026-12-21: Political-ad rules are a known gap and a stretch phase.
- 2026-12-21: Callers name breaks in the first build; ROS placement comes with the log build.
- 2026-12-21: The repo moves into WSL2 before phase 1.
