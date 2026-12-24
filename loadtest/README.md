# `loadtest/`

Load tests and failure drills against the whole app in containers. After every run, SQL checks that no rule
was broken. The results and what they mean are in [the load test](../docs/load-test.md) and
[the drills](../docs/postmortems/README.md).

## Files

| File | What it does |
| --- | --- |
| `run.py` | Prepares the data, runs k6, checks the rules, writes the result |
| `stack.py` | Starts and stops the containers, creates lines and empty breaks |
| `compose.yaml` | Its own project name, ports and volumes, apart from development |
| `hot_break.js` | 100 clients want one break at the same moment |
| `rush.js` | Holds and avails reads at a steady rate over many breaks |
| `wide_holds.js` | Each hold takes 100 breaks, in a random order |
| `lib.js` | What the scenarios share: requests, outcomes, the summary |
| `verify.sql` | One row per rule. Anything but 0 fails the run |
| `drills.py` | Breaks something on purpose, under load |
| `results/` | Raw results, committed |

## Data flow

```text
just load hot_break
  run.py ─► new lines, 10 empty breaks ─► .data/scenario.json
         ─► k6 ─► API containers ─► Postgres
         ─► verify.sql, once the queue is empty
         ─► results/hot_break-<time>.json, with the commit it measured
```

## Key code

### All at the same moment

From `hot_break.js`:

```js
const wait = start + __ITER * ROUND_MS - Date.now();
if (wait > 0) sleep(wait / 1000);
```

Clients that simply loop drift apart, and then nobody fights over a row. Each round starts at a fixed time.

### Never trust the counter alone

From `verify.sql`:

```sql
SELECT 'counter differs from the spots', count(*)
FROM booking.breaks b LEFT JOIN live l ON l.break_id = b.id
WHERE b.booked_seconds <> coalesce(l.seconds, 0)
```

The app decides with `booked_seconds`. If that number were wrong, every check that uses it would look fine.
So this one adds up the spots again.

### A result says what it measured

From `stack.py`:

```python
return commit.strip() + ("-dirty" if changed.returncode else "")
```

A number without its code version is worth little. `-dirty` marks a run with changes that weren't committed.

### Breaking the code for a drill

From `stack.py`:

```python
source = (ROOT / "src/ad_sales" / module).read_text(encoding="utf-8")
assert source.count(old) == 1, f"the drill no longer matches {module}"
```

A drill replaces one piece of a file in the API container only. If the code has changed and the piece isn't
there any more, the drill stops instead of testing nothing.

## Not obvious from the code

- **"Full" is a success.** In the hot-break scenario 96 of 100 buyers should be refused. Only unexpected
  answers fail a run.
- **`verify.sql` waits for the queue**, up to a minute, because it also checks that every event was handled.
- **Wide holds get more room.** Their breaks have a very large capacity, so the test measures waiting for
  locks and not full breaks.
- **The load generator shares the computer with the app.** The limits this puts on the numbers are listed in
  [the load test](../docs/load-test.md#limits-of-these-numbers).

## Try it

In `verify.sql`, change `<>` to `>` in the rule above. The file still runs and still returns a row per rule.
Would anyone notice? Then run:

```sh
uv run pytest tests/integration/test_verify.py
```

A checker that finds nothing looks the same as a correct system, so that test breaks each rule on purpose and
expects it to be found. With `<` instead, it would still pass: its broken break has more spots than the
counter says, so only that direction is tested. Undo it with `git restore loadtest/verify.sql`.

With 10 minutes and Docker, run the real thing: `just load up`, `just load hot_break`, `just drill guard`, and
`just load down` at the end.
