# AGENTS.md

Rules for working in this repo (people and coding agents). The design is
[docs/design.md](docs/design.md), the phases are [docs/plan.md](docs/plan.md).

**Status:** phase 0 (design). The commands and layout below are what phase 1 sets up; until then
the repo holds only docs.

## Commands

```sh
just setup            # uv sync, pre-commit install
just up               # infra in Compose: Postgres (primary + replica), Redis, ElasticMQ, Grafana
just dev              # API on the host with reload
just worker           # the worker on the host: periodic loops + SQS consumers
just migrate          # alembic upgrade head
just test             # unit tests (no Docker)
just test-all         # unit + integration (testcontainers, Docker needed)
just check            # everything CI runs: Ruff format check + lint, ty, import-linter,
                      # Squawk on migrations, all tests, coverage threshold
docker compose --profile app up -d --build   # the whole system, for load tests and break-it
```

Before finishing a change, `just check` must pass. Develop inside WSL2 (the repo lives in
`~/code`, never on `/mnt/c`; see the stack notes).

## Layout

- `src/ad_sales/platform`: shared kernel: config, db, loop runner, outbox relay, inbox and
  consumer runner, idempotency, HTTP pieces, cache, telemetry. Imports no module.
- `src/ad_sales/booking`: the booking module. `public.py` is its interface for other modules;
  `domain/` (no framework imports), `services/` (use cases, `ports.py`), `adapters/`, `api/`,
  `loops/`, `consumers/`, `wiring.py`.
- `src/ad_sales/intake`: phase 2. Uses booking only through `booking.public` or booking events.
- `src/ad_sales/entrypoints`: API app factory, worker, CLI (`ads`). Thin.
- `migrations/`: Alembic. `loadtest/`: k6 and results. `bench/`: contention benchmark and
  results. `chaos/`: fault setups. `infra/`: CDK (TypeScript). `docs/`: design, plan, results,
  postmortems, generated OpenAPI / errors / event schemas.

## Rules

- Python 3.14, uv only (never `pip install`). Ruff formats and lints; ty type-checks;
  `# type: ignore` needs a reason.
- **Module boundaries are enforced by import-linter** (contracts in `pyproject.toml`, from design
  section 16). Never weaken a contract to make an import work; change the design first.
- **Invariants live in the database where they can** (design section 6). A new invariant gets a
  constraint and a test that writes the violating row directly, or a written reason why not.
- **Locks:** take row locks only through the lock helpers, in the global order
  `order_lines → breaks → holds → spots`, each sorted by id. No network calls (HTTP, Redis, SQS)
  while a transaction holds row locks. Batch DB work set-based.
- **No job queue.** Background work is either a periodic loop or an event consumer:
  - **Loops** run through the one loop runner: an advisory lock per loop (one copy at a time),
    batched set-based work under a time limit from `Settings`, no network calls while holding
    row locks. A loop must stay correct if two copies ever overlap.
  - **Event-driven work** goes outbox → SNS / SQS → a consumer run by the one consumer runner.
    Every consumer is idempotent: an inbox row in the same transaction as its effect, or a
    natural unique key / version-guarded upsert.
  - Retryable or not is declared on the error type; the runners only ask it.
- **Writes that other systems care about emit an outbox event** in the same transaction. Never
  publish to SNS / SQS from a request handler or inside a transaction.
- **Spot history is automatic** (a trigger on `spots`); never write to `spot_history` by hand,
  never update or delete it. Copied values on spots change only through the reschedule and line
  revision paths, and only on live spots (design section 6.2).
- **Config** comes from `ADS_*` environment variables through `Settings` only. Values that depend
  on each other (pool sizes × process counts, timeouts, loop and consumer time limits, visibility
  timeouts, TTLs) are validated together there.
  Compose and infra set process counts and endpoints, never pool sizes.
- **Metrics:** gauges are set for every label combination on each collection, 0 when empty.
- **Schema changes** go through an Alembic migration that passes Squawk (`CONCURRENTLY`, `NOT
  VALID` then `VALIDATE`, a `lock_timeout`, expand then contract).
- Log with structlog, as events with fields: `log.info("hold_placed", hold_id=...)`.
- **Docs are claims.** If code and docs disagree, fix one of them in the same change. Load-test,
  benchmark and chaos results are committed raw, or the doc says they're local only.
- Ask before committing or pushing. Conventional Commits.
