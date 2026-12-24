# Holds and expiry

A buyer needs a few minutes to decide. Meanwhile the seconds are reserved for them: a hold. If they never
answer, the seconds must come back. That raises two different questions:

1. **May this buyer still confirm?** The answer must be exact. Otherwise two buyers may own the same seconds.
2. **When can someone else have the seconds?** A few seconds late is fine.

Most trouble with expiry comes from giving both questions the same answer: "when the cleanup job has run".

## The clock decides, not the cleanup job

Every hold stores the time when it ends. Confirming compares that time with the database's clock, while the
hold is locked. If the time has passed, the answer is no, even if the hold still looks active because the
cleanup job is behind, or down.

It's always the **database's** clock. Several app servers have slightly different clocks, and then the answer
would depend on which server you reached.

## Two ways for seconds to come back

- **The sweeper** looks every few seconds for expired holds and frees them in batches. It skips breaks that
  are locked, so it never stands in line during a rush.
- **Reclaim.** A booking that has locked a break first frees whatever has expired there. So where somebody
  really wants the seconds, they are back at once.

Together: exact where it matters, and simple everywhere else.

## Why not a timer for each hold?

A durable timer would free each hold at the right second. But then 10,000 holds that end together are 10,000
separate jobs, all competing with real bookings, and starting a timer is a second write that can get lost. The
sweeper frees them in a few large batches. [A drill](../docs/postmortems/expiry-storm.md) shows how long that
takes.

## A hold over several breaks

A hold can cover breaks A and B. The sweeper may find A free and B locked by someone else. It frees A now and
B later. Two things must stay true:

- **B isn't forgotten.** After the first visit the hold is already "expired", so a search for active holds
  would never find it again. The search starts from held spots instead.
- **It's announced once.** The event is sent only by the visit that changed the hold from active to expired.

## Next

- Code: [`booking/services/`](../src/ad_sales/booking/services/README.md)
- Decision and limits: [design, section 8](../docs/design.md#8-holds-and-expiry)

## Questions

<details>
<summary>The sweeper has been down for an hour. What is broken?</summary>

Nothing is wrong, but the list of free seconds looks too full. Late confirms are still refused, and a booking
for a break takes back its expired seconds by itself. An alert fires because the loop hasn't run.

</details>

<details>
<summary>Can a buyer confirm a hold for a break that has already aired?</summary>

No, and no separate check is needed. A hold ends at the latest when its first break airs, so the check on the
end time covers it.

</details>

<details>
<summary>What if the database's clock jumps back?</summary>

It happened in a drill. An expired hold can become confirmable again, but only while nobody has taken its
seconds back. So a buyer may get a second chance, but the seconds are never sold twice.

</details>
