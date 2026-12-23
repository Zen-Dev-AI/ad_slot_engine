# Later: optional extras

_Not part of the core build ([plan.md](plan.md)). Kept from revision 2 of the design so the detail
isn't lost; each needs its own short design pass first. In order of priority._

## 1. Redis caching and the read replica

**Rule: the cache may answer browsing; it never decides a booking.** Bookings check capacity on the
primary under the row lock, so the worst a stale cache can do is show an avail that's gone (`409`).

- Cache reference data (10 min TTL) and remaining seconds per station-day (5 s TTL), deleted after
  commit. Avails gain `consistency=browse|strong`, `as_of` and `source`.
- Replica reads are lag-checked: above 1 s, browse goes to the primary.
- Redis down: a circuit breaker sends browse to the replica, with a concurrency limit.
- Target: 2,000 avails reads/s, p95 < 100 ms cached. Test that the write path never reads Redis.
- Per-client rate limits (a Redis token bucket) fit here too.

## 2. AWS deploy

Relies on the CDK code of the `aws-platform` project (in the `aws_projects` repo), **which doesn't
exist yet**: wait for its shared foundation and ECS target.

- ALB; ECS Fargate `api` × 2 and `worker` × 2 (so a loop is taken over when a task dies); `migrate`
  as a one-off task; RDS for PostgreSQL 18 multi-AZ; Secrets Manager; a budget alarm.
- Events: SNS topic → one SQS queue per consumer with a DLQ. SNS fan-out and filter policies are
  tested here; the local ElasticMQ setup has no SNS (moto's server mode could emulate it).
- With RDS Proxy, the worker's lock session must connect to the primary directly: session-level
  advisory locks pin proxy connections and break under transaction pooling.
- Test: RDS failover under load, invariants 0 afterwards. Targets: writes unavailable ≤ 2 min, no
  confirmed booking lost, RPO ≤ 5 min, RTO ≤ 30 min.
- Rough cost: ~$290–325 a month always on (RDS ~160 with a replica), ~$10 at 20 hours a month.
  Unchecked; use the Pricing Calculator.

## 3. The remaining failure drills

A missing index under load; table bloat on `breaks` / `spots`; connection exhaustion fixed with
PgBouncer; replica lag; Postgres restarted under load; all workers down for 5 minutes; a poison
message.

## 4. Log build, as-run, invoicing, political ads

- **Log build:** places ROS and daypart orders, bumps what doesn't fit, checks copy (ISCI / Ad-ID
  and rotation). Real queued work, one job per station-day: Procrastinate is the candidate because
  it enqueues in the same transaction. Separation by time fits an exclusion constraint on
  `tstzrange(airs_at - gap, airs_at + gap)`.
- **As-run and reconciliation:** match what aired to the log; misses become makegoods.
- **Invoice + affidavit:** per order and broadcast month, at each spot's sold terms.
- **Political ads:** lowest unit charge, reasonable access, candidate spots' preemption rules.

## If orders or breaks become editable

Spots copy their sold terms, advertiser, category and air time, so every edit path has to say what
happens to existing spots:

- **Break reschedule:** under the break lock, refuse if a live spot would leave its line's flight or
  daypart; update `airs_at` on live spots only; also cap their holds' `expires_at` at the new time.
- **Rate or class revision:** new terms for live spots airing from a date; earlier spots keep what
  they were sold at.
- **Preemption facts never change:** they were true at that moment, so no `ON UPDATE CASCADE`.
- **Advertiser or category:** still refused once spots exist, because separation depends on them.
- Edits bring back `If-Match` versions, and rate cards if rates need validating.
