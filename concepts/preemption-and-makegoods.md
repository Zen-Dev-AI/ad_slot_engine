# Preemption and makegoods

Some buyers pay less and accept a risk: a stronger spot may take their place. That is a preemption, or bump.
The buyer who loses gets an offer for another break, the makegood.

## Who can be bumped

Every spot has a class and a price. The new spot must be strictly stronger: a higher class, or the same class
at a higher price. An equal spot isn't enough, or two buyers could bump each other forever.

| Class | Can be bumped |
| --- | --- |
| Fixed | Never |
| With notice | Only early enough before it airs |
| Immediate | At any time before it airs |

## Who goes first

1. **Competitors.** Two car dealers can't share a break. If the new spot is from a car dealer, any other car
   dealer has to go, even when the break has room. If one of them can't be bumped, the whole request is refused.
2. **Then the weakest**, until there is room: lowest class, then lowest price, then the latest booking.

If it doesn't work out, nothing changes, and the answer says which spot was in the way and why.

## Why a bump is final at once

Everywhere else you can hold first and confirm later. Not here. Imagine that a held spot bumps someone and then
expires: a paid booking is gone, and nobody has paid for its place. So a bump books a **confirmed** spot or
nothing at all.

The price of this choice: a seller can't say "let me hold that for you while you think" for a bump.

## A moment of disorder

A bumped spot records who took its place, so the new spot has to exist first. For a moment, both competitors
are in the break, which the database forbids. The rule can be told to wait until both changes are done. It is
then checked at once, still inside the transaction, so nobody else ever sees that moment.

## The makegood

Nobody has to remember the bumped buyer. The bump sends an event, and a planner reacts to it: it takes the first
break that fits, with room, without a competitor, and at least a day away so that there's time to answer. It
**holds** those seconds and then makes the offer. So accepting can't fail because the break has filled up.

If no break works, or the offer expires, the spot goes back on a list that people look after.

## Next

- Code: [`booking/services/`](../src/ad_sales/booking/services/README.md)
- How the event travels: [outbox and inbox](outbox-and-inbox.md)
- Decision and limits: [design, section 9](../docs/design.md#9-preemption-and-makegoods)

## Questions

<details>
<summary>The break has 60 seconds free. A car dealer with a strong spot wants 30. Can someone still lose their spot?</summary>

Yes: another car dealer in that break. There is enough room, but competitors can't share it.

</details>

<details>
<summary>A held, not yet confirmed spot is the weakest in the break. Can it be bumped?</summary>

No. Only confirmed spots can be bumped. A held one ends by itself soon, or becomes a confirmed one that can be.

</details>

<details>
<summary>What does it cost that an offer holds its seconds?</summary>

Those seconds can't be sold while the buyer decides, which may take days. That is the price for an offer that
is still true when the buyer says yes.

</details>
