# ad_slot_engine

The booking system of a TV ad sales company: a regional broadcast group sells commercial time in
its programs, and this system holds and books those spots without overselling a break, putting
competitors in the same break, or losing track of preempted spots and their makegoods.

It's a learning project built to production standards: Python 3.14, FastAPI, Postgres 18, one
modular monolith. The point is the hotel-booking-style problems: contention on the last seconds of
a hot break, holds that expire, preemption, and events that can't be lost.

**Status:** phase 0, design. No code yet.

- [Design](docs/design.md): requirements, estimates, data model, invariants, the contention deep
  dive, holds, preemption, events, failure modes, decisions.
- [Plan](docs/plan.md): the phases, each with what's built, the tests that prove it and what done
  means.
- [Later](docs/later.md): optional extras, like caching and an AWS deploy.
- [AGENTS.md](AGENTS.md): how to work in this repo.

The full write-up (architecture, results, postmortems) comes in the last phase.
