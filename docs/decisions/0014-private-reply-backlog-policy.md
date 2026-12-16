# 0014. Private-reply backlog: deadlines, FIFO, a DM bypass, tenant-visible delay

- **Status**: Accepted
- **Context**: 750 private replies/h per IG account ([rate limiting](https://developers.facebook.com/docs/graph-api/overview/rate-limiting)), within 7 days of the comment ([IG private replies](https://developers.facebook.com/docs/instagram-platform/private-replies)). A viral hour of 50k comments needs ~67 h to answer; a week allows at most 126k replies. Normal DMs allow 100-300/s, but only inside the 24 h window. Reordering the queue does not raise the 750/h; only a path around it does.

## Decision
- **Bypass**: a DM from the contact opens the window. For every run of the contact whose private reply is still `pending`, the engine cancels it and sends the same content as `send_dm` ([ADR 0010](./0010-transactional-outbox-awaited-effects.md)). If it is `sending` or `ambiguous`, the effect result decides. When the projected drain time passes 1 h, we tell the tenant and suggest a caption line ("No DM yet? Message us PRICING"), with a one-click DM-keyword trigger for contacts who have no run.
- **Deadlines**: `expires_at = min(comment + 7 d - 1 h, comment + max_reply_delay)`, default `max_reply_delay` 24 h (our choice; tune with data). An expired private reply gives outcome `undeliverable`; unwired, the run ends `expired (reply_window_passed)` and releases its `start_key`, so a new comment can start a new run ([ADR 0009](./0009-trigger-selection-and-reentry.md)).
- **Order**: FIFO. Adaptive LIFO is a tenant option to A/B test, off by default.
- **Public replies are best-effort**: `expires_at` = comment + 2 h, so their lane never builds an unbounded backlog.
- Live comments use their own rate class (100/s) and priority 0.
- API and UI show backlog size, projected drain time and per-run ETA. Metric: goodput (sent before the deadline).

## Why
- The bypass is the only lever that sends more messages, and contacts who DM are the most likely to convert.
- FIFO makes each ETA true and is fair. The SRE case for LIFO is about RPC callers who time out ([SRE cascading failures](https://sre.google/sre-book/addressing-cascading-failures/)); commenters do not, and we have no data that recent commenters reply more.
- A short deadline avoids sending 2-day-old answers (EIP [Message Expiration](https://www.enterpriseintegrationpatterns.com/patterns/messaging/MessageExpiration.html), [AWS queue backlogs](https://aws.amazon.com/builders-library/avoiding-insurmountable-queue-backlogs/)). Measure goodput, not throughput ([AWS load shedding](https://aws.amazon.com/builders-library/using-load-shedding-to-avoid-overload/)).

## Trade-offs
- With a 24 h deadline, a 50k spike gets ~17k private replies (700/h x 24 h); the rest expire unless they DM us. The account volume cap also binds: ~14k links on day one at best (estimate, [appendix A5](../design/appendix-a-meta-details.md#a5-rate-limits-and-the-account-volume-guard)). The tenant sees this before and during the spike.
- Runs are created for every comment, even if their reply will expire. Rows are cheap; counts stay true.
- The bypass DM is a normal DM, not threaded to the comment.

## Alternatives considered
- Adaptive LIFO by default: reorders, adds no goodput, makes ETAs meaningless.
- "DM us PRICING" as a public reply to every comment: the public-reply limit is not documented (unverified) and it looks like spam.
- Drop above a fixed backlog size: simpler; loses replies we could still send in time.

## Revisit when
- A/B data shows LIFO lifts reply rate, Meta changes the limit, or tenants want "first N commenters only" (a `claim_pool_item` cap gives that).
