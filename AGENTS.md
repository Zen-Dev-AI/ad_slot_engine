# AGENTS.md

Rules for working in this repo (people and coding agents). The design is
[docs/design.md](docs/design.md), the phases are [docs/plan.md](docs/plan.md). Anything in
[docs/later.md](docs/later.md) is out of scope: don't build it unasked.

**Status:** see the table at the end of [docs/plan.md](docs/plan.md).

## Commands

```sh
just setup            # uv sync, pre-commit install
just up               # Postgres (5435), ElasticMQ (9334), Grafana (http://localhost:3010)
just migrate          # ads migrate: to the newest revision
just dev              # API on http://localhost:8010 with reload
just worker           # the worker: periodic loops and the event consumer
just seed             # 5 stations, 52 weeks of breaks, development API keys
just docs             # regenerate docs/openapi.json and docs/events; a test fails when stale
just load up          # the load-test stack, apart from development; then: just load all | down
just drill guard      # break it on purpose: guard, deadlock, storm, migration
just bench            # locking options A-D, then row lock vs conditional update in pgbench
just test             # unit tests (no Docker)
just test-all         # unit + integration (testcontainers) + coverage threshold
just lint             # Ruff format check + lint, ty, import-linter, Squawk on the migrations
just fix              # apply Ruff's fixes and formatting
just check            # lint + test-all: everything CI runs
docker compose --profile app up -d --build --wait   # the whole app in Linux containers
```

Before finishing a change, `just check` must pass. Everyday coding and tests run on
native Windows; the `app` profile checks the app on Linux whenever needed, and CI runs `just check`
on Linux, so code must work on both. Create event loops only through the
shared factory (psycopg's async mode doesn't work with Windows' default loop).

## Layout

- `src/ad_sales/platform`: config, db, loop runner, outbox relay, queue, consumer runner, HTTP
  pieces, telemetry. Imports no module.
- `src/ad_sales/booking`: the booking module. `public.py` is its interface for other modules;
  `domain/` (no framework imports), `services/` (use cases, `ports.py`), `adapters/` (locks
  and writes, also the inbox and idempotency keys), `api/`, `loops/`, `consumers/`, `wiring.py`.
- `src/ad_sales/intake`: empty until the wider project's phase 2. Uses only `booking.public` or
  booking events.
- `src/ad_sales/entrypoints`: API app factory, worker, CLI (`ads`). Thin. `demo/` holds two
  pages at `/demo`, only when `ADS_ENV=dev`: static files, no build step, clients of the public API.
- `migrations/`: Alembic. `bench/`: contention benchmark. `loadtest/`: k6 scenarios, drills
  and raw results. `docs/`: design, plan,
  results, postmortems, generated OpenAPI and event schemas.
- `concepts/`: the ideas, without source code; its README is the start page. A `README.md` in
  `services/`, `adapters/`, `platform/`, `demo/`, `migrations/` and `loadtest/` explains that code.
- `system-design/`: longer lessons, with quoted code: context, alternatives and what goes wrong.

## Rules

- Python 3.14, uv only (never `pip install`). Ruff formats and lints; ty type-checks;
  `# type: ignore` needs a reason.
- **Module boundaries are enforced by import-linter** (design section 13). Never weaken a contract
  to make an import work; change the design first.
- **Invariants live in the database where they can** (design section 6). A new invariant gets a
  constraint and a test that writes the violating row directly, or a written reason why not.
- **Locks:** take row locks only through the lock helpers, in the global order `order_lines →
  breaks → holds → spots → makegood_offers`, each by id. No network calls while holding them.
- **A break's seconds change only through the one write path** (design section 7.2): lock, reclaim,
  guarded update with seconds **summed per break**. Expired seconds come back only through
  `free_expired`, which must also find holds already marked expired.
- **Preempting confirms at once.** Never create a held spot that has bumped someone.
- **Time** in booking decisions is one `clock_timestamp()` read after the locks, never the app's
  clock. Nothing may be held, confirmed, preempted, cancelled or offered in an aired break.
- **Orders, lines and break times have no update path**, because spots copy their values.
- **No job queue.** Background work is a periodic loop (through the loop runner, correct even if two
  copies overlap) or the event consumer (through the consumer runner, idempotent through the inbox).
- **Events go through the outbox**, in the same transaction as the change. Never publish from a
  request handler or inside a transaction.
- **Errors declare `retryable` on their type**; the runners and the API only ask it.
- **`spot_history` is written by triggers.** Never insert, update or delete it by hand.
- **Config** comes from `ADS_*` variables through `Settings` only, with related values validated
  together. Compose sets process counts and endpoints, never pool sizes.
- **Metrics:** gauges are set for every label value on each collection, 0 when empty.
- **Schema changes** go through `ads migrate`, which gives up on a table lock after 500 ms and
  tries again. Keep them safe for a busy table (`CONCURRENTLY` alone in its revision, `NOT VALID`
  then `VALIDATE`, expand then contract); Squawk checks the SQL. Never raise `LOCK_TIMEOUT` near
  the bookings' own 2 s.
- Log with structlog, as events with fields: `log.info("hold_placed", hold_id=...)`.
- **Docs are claims.** If code and docs disagree, fix one of them in the same change. Load-test,
  benchmark and chaos results are committed raw, or the doc says they're local only.
- **Source snippets live only in feature READMEs and `system-design/`**, under a line like ``From `locks.py`:``.
  `tests/unit/test_snippets.py` checks them, and every relative link.
- Ask before committing or pushing. Conventional Commits.
