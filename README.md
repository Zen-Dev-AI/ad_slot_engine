# ad_slot_engine

The booking system of a TV ad sales company: a regional broadcast group sells commercial time in
its programs, and this system holds and books those spots without overselling a break, putting
competitors in the same break, or losing track of preempted spots and their makegoods.

It's a learning project built to production standards: Python 3.14, FastAPI, Postgres 18, one
modular monolith. The point is the hotel-booking-style problems: contention on the last seconds of
a hot break, holds that expire, preemption, and events that can't be lost.

**Status:** phase 1, bootstrap: tooling, health checks, containers and CI. No booking features yet.

## Run it

Needs [uv](https://docs.astral.sh/uv/), [just](https://just.systems/) and Docker.

```sh
just setup      # dependencies and git hooks
just up         # Postgres and Grafana (http://localhost:3010)
just migrate
just dev        # http://localhost:8010/docs
just check      # everything CI runs
```

Or the whole app in Linux containers: `docker compose --profile app up --build`.

## Docs

- [Design](docs/design.md): requirements, estimates, data model, invariants, the contention deep
  dive, holds, preemption, events, failure modes, decisions.
- [Plan](docs/plan.md): the phases, each with what's built, the tests that prove it and what done
  means.
- [Later](docs/later.md): optional extras, like caching and an AWS deploy.
- [AGENTS.md](AGENTS.md): how to work in this repo.

The full write-up (architecture, results, postmortems) comes in the last phase.
