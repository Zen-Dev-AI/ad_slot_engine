# System design lessons

What this project teaches about system design, in more depth than the code can show: why it is built this way, what
goes wrong otherwise, and what else would have worked. Each page ends with questions, and each answer is hidden until
you open it.

| | Page | The interview question behind it |
| --- | --- | --- |
| 1 | [A tour of the database](1-database.md) | How would you model inventory that must not be sold twice? |
| 2 | [One hold through the code](2-one-hold-through-the-code.md) | Walk me through a request, from the API to the commit |
| 3 | [Waiting for a lock](3-waiting-for-a-lock.md) | Many people want the same row. What happens, and what if a server dies? |
| 4 | [Outbox, or a journal?](4-outbox-or-journal.md) | How do you save a change and tell another system about it? |

New to the project? Start with the words and the short pages in [`concepts/`](../concepts/README.md). For the
decisions and the numbers, see the [design](../docs/design.md).

## See it first

Run the [demo](../src/ad_sales/entrypoints/demo/README.md), and do this in one break:

1. Hold 30 seconds and let the hold end. It takes a minute.
2. Hold again and confirm.
3. Try a second auto dealer: refused, because two competitors can't share a break.
4. Bump the first one with the $500 buyer, and look at the replacement it's offered.
