# Drill: 10,000 holds expire at the same moment

_2026-12-23. Raw result: [drill-storm](../../loadtest/results/drill-storm-20261223T221259Z.json)._

**Summary.** 10,000 holds filling 2,500 breaks expired together during a rush of 100 hold requests a
second. All seconds were back after about 4 s (target: 10 s), and buyers who wanted one of those breaks
didn't wait for that.

| | Target | Seen |
| --- | --- | --- |
| All seconds given back | 10 s | ~4.1 s |
| Holds during the storm run | p95 < 150 ms, p99 < 400 ms | p95 55 ms, p99 192 ms |
| Oversells | 0 | 0 |

**What happened.** Nobody noticed. A probe asking for one of the full breaks every 100 ms got
`break_full` until the expiry and `201` from then on, because a booking takes back expired seconds in its
own breaks first. The sweeper woke up 2.8 s after the expiry and cleared the rest in five batches
of up to 500 breaks.

**The surprise: the clock went backwards.** Between two samples 0.2 s apart, the time since the expiry
went from 3.45 s to 1.91 s. Docker Desktop had set the database's clock back by about 1.8 s. So the
database's own count says 2.35 s where about 4.1 s really passed.

Nothing broke, and that is by design. Every decision uses one clock, the database's, read after the locks are
held. After such a jump a hold can look alive again for a moment, but it can only be confirmed while its
seconds are still its own. Our own tests did need a fix: they now expire holds by an hour, not a second.

**Kept from it.** `test_a_storm_of_10_000_expired_holds`, with overlapping sweepers, on every run of the
test suite.
