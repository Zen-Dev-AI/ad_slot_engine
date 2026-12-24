# Load test results

How the tests are built: [`loadtest/`](../loadtest/README.md).

_Measured 2026-12-23 on one laptop: Windows 11, Docker Desktop with 12 CPUs and 24 GB. The app runs
in the Compose stack with fixed limits: one CPU per API process, 4 CPUs and 2 GB for Postgres 18
(default settings, `fsync` on), 262,080 breaks. k6 runs on the same machine._

**Zero oversells in every run**, checked by [verify.sql](../loadtest/verify.sql) after each one: ten
rules, from capacity and separation to "every preemption reached the makegood planner".

**The latency target needs 6 API processes, and the margin is thin:** met in 5 of 6 runs. With the
default 4, the API runs out of CPU between 150 and 200 hold requests a second.

## Against the targets

Targets are from [design section 2](design.md#2-requirements). Milliseconds, as seen by k6.

| Property | Target | Result | |
| --- | --- | --- | --- |
| Holds at 200/s, 6 API processes | p95 < 150, p99 < 400 | 5 of 6 runs: p95 77–117, p99 137–179. **One run: p95 230, p99 636** | ⚠️ [runs](#the-rush-run-by-run) |
| Holds at 200/s, 4 API processes | the same | p95 1,985 and 1,115 × `503` | ❌ [raw](../loadtest/results/rush-20261223T220151Z.json) |
| Holds at 150/s, 4 API processes | — | p95 127, p99 195 | [raw](../loadtest/results/rush-20261223T220322Z.json) |
| Avails at 100/s in the 6-process runs, 4 weeks each | p95 < 250 | p95 48–122 | ✅ |
| Hot break: 100 clients, room for 4, ten times | exactly 4 succeed, all within 1 s, no 5xx | exactly 4 each time, slowest 495, no 5xx | ✅ [raw](../loadtest/results/hot_break-20261223T215917Z.json) |
| Events published after commit, 6-process runs | p99 < 5 s | p99 ≤ 0.3 s | ✅ |
| Seconds of expired holds given back | 10 s | 10,000 holds in ~4.1 s | ✅ [drill](postmortems/expiry-storm.md) |

## The scenarios

- **[Hot break](../loadtest/hot_break.js):** 100 clients ask for the same break at the same moment,
  ten times.
- **[Rush](../loadtest/rush.js):** hold requests of 1 to 20 breaks out of 5,000, avails reads, and 5
  preemptions a second. One hold in ten is confirmed and the rest released, so breaks stay contended
  instead of just filling up. That makes about 400 writes a second at 200 holds a second. Most
  preemptions find a break with room, so few of them bump anyone.
- **[Wide holds](../loadtest/wide_holds.js):** 100 clients each hold the same 100 breaks, in their own
  random order, five times.

## The rush, run by run

200 hold requests and 100 avails reads a second, 6 API processes:

| Run | Holds p50 | p95 | p99 | |
| --- | --- | --- | --- | --- |
| [21:42](../loadtest/results/rush-20261223T214242Z.json) | 28 | 85 | 142 | |
| [22:05](../loadtest/results/rush-20261223T220501Z.json) | 50 | **230** | **636** | Misses; the cause wasn't found |
| [22:06](../loadtest/results/rush-20261223T220633Z.json) | 23 | 77 | 137 | |
| [22:16](../loadtest/results/rush-20261223T221622Z.json) | 32 | 117 | 179 | |
| [22:17](../loadtest/results/rush-20261223T221754Z.json) | 25 | 89 | 139 | |
| [22:19](../loadtest/results/rush-20261223T221924Z.json) | 31 | 104 | 160 | |

**A set of runs doesn't count here:** those from 21:52 to 21:55
([hot break](../loadtest/results/hot_break-20261223T215254Z.json),
[wide holds](../loadtest/results/wide_holds-20261223T215327Z.json),
rush [1](../loadtest/results/rush-20261223T215358Z.json),
[2](../loadtest/results/rush-20261223T215444Z.json),
[3](../loadtest/results/rush-20261223T215535Z.json)). Another project's test suite was running on the
same laptop. The hot break then took 3.2 s and answered 220 × `503`, on the same commit that took 0.5 s
with none a few minutes later. Nothing was oversold there either. The later runs started only
when no other test containers were running, and none appeared during them.

## What limits it: Python's CPU

At 200/s the 4 API processes used all 4 of their CPUs while Postgres used about 1.6 of its 4
(watched with `docker stats`, not committed). So the work went into the API:

- each SQL text is parsed once instead of on every use;
- avails (670 rows, 290 KB) are checked and serialized in bulk;
- uvloop on Linux;
- no pool overflow: those connections were opened and closed again on every use;
- under load, 1 request in 10 is traced.

A local profile showed a hold and its release going from 6.8 to 5.9 ms of CPU and an avails read from 9.9
to 7.6 ms. That wasn't enough: with 4 processes, 200/s stayed out of reach
([before](../loadtest/results/rush-20261223T213359Z.json),
[after](../loadtest/results/rush-20261223T220151Z.json): p95 about 2 s in both). Past saturation a queue
grows for as long as the test runs, so small savings don't show in the latency. Two more processes
solved it. With 12 connections each they still fit the connection budget: 85 of 87.

## Wide holds: the lock queue

Every request locks the same 100 rows, so they run strictly one at a time. With 100 clients waiting
about 2.3 s each, that is roughly 24 ms per request. No deadlocks. 5 of 998 requests got a retryable `503` ([raw](../loadtest/results/wide_holds-20261223T220036Z.json)).

[Design section 3](design.md#3-scale-estimates) guessed 10–20 ms under the lock for 20 breaks, and that
100 overlapping holds would queue past the target. They do, and that's why a request may name at most
100 spots.

## One trace, from bump to offer

![A trace in Grafana: a preemption request, its events in the outbox, and the makegood planner](img/trace.png)

One preemption on the idle stack. The request takes 16 ms. Its event leaves the outbox 32 ms after it was
written, and the planner's offer is in the database **58 ms after the request began**. An
earlier trace showed the planner spending 80 ms on finding candidate breaks: the query sorted all
15,000 breaks of the daypart to use 5. It now stops at the fifth, in about 2 ms.

## The dashboard

![The Grafana dashboard during these runs and the drills](img/dashboard.png)

The last runs and the [four drills](postmortems/README.md). The top row is what must stay at zero; the
deadlocks are the drill's.

## Limits of these numbers

One machine, with the load generator on it, and runs of 30 to 40 seconds. They show what limits the app
and that it stays correct; they aren't a capacity promise. Results since 21:52 name the commit they
measured; the earlier ones come from the code just before that commit.
