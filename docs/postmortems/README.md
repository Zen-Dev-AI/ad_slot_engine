# Failure drills

Four failures, caused on purpose under load on the Compose stack
([how it's sized](../load-test.md)), each checked by [verify.sql](../../loadtest/verify.sql)
afterwards. Run one with `just load up`, then `just drill <name>`.

| Drill | What broke | What it changed | Oversells |
| --- | --- | --- | --- |
| [The guard is removed](guard-removed.md) | Requests for a full break answered `500` | A regression test; a clean `500` body | 0 |
| [Deadlock](deadlock.md) | 90 deadlocks; 2 of 500 holds succeeded | Nothing: the lock order already prevents it | 0 |
| [Hold-expiry storm](expiry-storm.md) | Nothing | Nothing: reclaim and the sweeper kept up | 0 |
| [A migration locks `breaks`](migration-lock.md) | With a careless migration, 225 of 850 holds failed and waits reached 3.8 s | **Our own migration timeout was wrong: fixed** | 0 |

**These weren't blind.** One author wrote the code, the drill and the expected outcome, so they test
the defences and the alerts, not how fast someone finds an unknown cause.
