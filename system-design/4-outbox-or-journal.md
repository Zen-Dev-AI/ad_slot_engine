# Outbox, or a journal?

[Outbox and inbox](../concepts/outbox-and-inbox.md) explains the problem and the pattern. In short: a change and the
message about it go to two systems, and a crash between them loses one. The outbox saves both in one transaction, and a
relay sends the message afterwards. This page follows one real message, and then looks at the best argument against
the pattern.

## One bump, with real times

From the demo: a $500 spot bumps a $100 one.

| Time | Where | What |
| --- | --- | --- |
| 21.454 | API | One transaction: the new spot, the bumped spot and the message in the outbox |
| 21.684 | Consumer | Has received the message and starts its own transaction |
| 21.686 | Relay | Marks the message as sent |
| 21.702 | Consumer | Has written the inbox row, the new hold and the offer |

A quarter of a second in all, most of it until the relay looked again, which it does every 0.2 seconds.

Look at the two lines in the middle: **the message was being handled before it was marked as sent.** Had the relay
crashed between them, the message would have gone out a second time. That moment is the reason for the inbox.

"Sent" can also mean "nobody wanted it". Only the bump has a listener today, so the relay marks all other
events as sent without sending them anywhere.

## Outbox or journal

Not everybody likes the pattern. Vaughn Vernon argues against the usual form of it in
[Why I Hate the Outbox Pattern](https://www.youtube.com/watch?v=3nZLU3b47iU). He keeps the main idea, one transaction
for the change and its event. What he replaces is how delivery is tracked: events stay forever in a **journal**, and
each reader remembers how far it has read.

```text
Outbox:   each message has a mark        1 ✓   2 ✓   3 –

Journal:  each reader has a bookmark     1   2   3   4   5   6
                                                 ▲       ▲
                                             pricing   reports
```

Kafka works like the journal: a log, and an offset for each group of readers.

| | Outbox with a mark | Journal with bookmarks |
| --- | --- | --- |
| Many independent readers | Needs a queue behind it that copies the message to each | Built in |
| Reading old events again | Awkward: here the inbox would also skip them, since it remembers ids for 14 days | Move the bookmark back |
| Old events | Deleted, here after 7 days | Kept, so the table grows |
| Easy to get wrong | Little | **A bookmark can jump over an event** |

That last line needs care. Numbers are given out before the commit, so a reader can see 6 while 5 is still being
saved. It moves its bookmark to 6 and never sees 5. A safe journal lets writers take turns, or reads only up to a
point where nothing can still be missing.

**This project keeps the outbox:** there is one listener, and the past of every spot is in `spot_history` anyway.
With several readers, or a need to replay, the journal or Kafka would be the better choice.

## In an interview

"I used an outbox, because there was one consumer and the change and its event had to be saved together. With many
consumers, or a need to replay, I'd use a log with an offset for each consumer. Then I'd watch for transactions that
commit out of order."

## Next

- Code: [`platform/`](../src/ad_sales/platform/README.md) for the relay and the consumer
- Decision: [design, section 10](../docs/design.md#10-events-and-background-work)

## Questions

<details>
<summary>Why not send the message to the queue directly, inside the transaction?</summary>

The queue doesn't take part in the transaction. If the message goes out and the commit then fails, the planner
offers a replacement for a bump that never happened. Sending after the commit has the opposite problem: a crash in
between, and nobody hears about the bump.

</details>

<details>
<summary>How does the relay here avoid the problem of the jumping bookmark?</summary>

It has no bookmark. It asks for everything that isn't marked as sent, so a message that commits late is found on the
next round.

</details>
