# Start here

This project sells seconds in commercial breaks. That sounds simple until 100 people want the last 30
seconds at the same moment. These pages explain the ideas; each one says which code to open next.

You don't need to know the TV business. Five words are enough:

| Word | Meaning |
| --- | --- |
| **Break** | A block of commercials, with a fixed number of seconds |
| **Spot** | One commercial in one break |
| **Hold** | Seconds reserved for a short time, while a buyer decides |
| **Preempt** (bump) | A stronger spot takes the place of a weaker one |
| **Makegood** | The replacement offered to the buyer who was bumped |

## Reading order

| | Read | Then open |
| --- | --- | --- |
| 1 | [One request, all the way through](one-request.md) | The files it names, in that order |
| 2 | [Preventing oversells](overselling.md) | [`booking/adapters/`](../src/ad_sales/booking/adapters/README.md): the locks and the guarded update |
| 3 | [Holds and expiry](holds-and-expiry.md) | [`booking/services/`](../src/ad_sales/booking/services/README.md): `holds.py` |
| 4 | [Preemption and makegoods](preemption-and-makegoods.md) | [`booking/services/`](../src/ad_sales/booking/services/README.md): `preemption.py`, `planner.py` |
| 5 | [Outbox and inbox](outbox-and-inbox.md) | [`platform/`](../src/ad_sales/platform/README.md): `outbox.py`, `consumer.py` |
| 6 | [Safe migrations](safe-migrations.md) | [`migrations/`](../migrations/README.md): `env.py` |

To see it work first, run the [demo pages](../src/ad_sales/entrypoints/demo/README.md). For the proof under
load, see [`loadtest/`](../loadtest/README.md) and [the results](../docs/load-test.md). Why each choice was
made, and what was rejected, is in the [design](../docs/design.md). For longer lessons, go on to
[system design](../system-design/README.md).

Each page ends with questions. Answer them before you open the answer.

## Rebuild it

Reading feels like understanding; rebuilding shows whether it is. Make a branch, delete the part, and write
it again until its tests pass. Look at the tests, not at the old code.

1. **The bumping rules** (easiest, no Docker). Empty the two functions in
   `src/ad_sales/booking/domain/preemption.py`. Done when this passes:

   ```sh
   uv run pytest tests/unit/test_preemption.py
   ```

2. **The makegood planner** (medium). Empty `propose` in `src/ad_sales/booking/services/planner.py`. The hard
   part is trying the next break when one is refused.

   ```sh
   uv run pytest tests/integration/test_planner.py
   ```

3. **The outbox relay** (hardest). Empty `run_batch` in `src/ad_sales/platform/outbox.py`. Think about a crash
   after each line before you write it.

   ```sh
   uv run pytest tests/integration/test_outbox.py
   ```
