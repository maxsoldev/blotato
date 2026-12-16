# 0012. Timers wake runs through the inbox; one deadline rule; `wait_seq` guards stale wakes

- **Status**: Accepted
- **Context**: Runs wait seconds (effect waits) to 30 days (button opt-in). About 1.2M timers can be pending (estimate, [README §9](../../README.md#9-scale)). A timer and a reply can race.

## Decision
- A timer is an `inbox` row with `kind='timer'`, `run_id`, `wait_seq`, `due_at`, inserted in the transaction that starts the wait. **Every wait has exactly one timer, its deadline**, including effect waits (at the effect's `expires_at`). So no run waits forever, even when no sender reads its lane.
- On an effect-wait deadline the engine expires a `pending`/`ambiguous` outbox row in the same transaction. A `sending` row re-arms the timer at `max(lease_until, now()) + 30 s`, so a dead sender cannot cause a fire loop. A terminal row: do nothing ([06 §6](../design/06-reliability-concurrency.md#6-retries-backoff-jitter)).
- A reply step keeps its deadline across reprompts: each new reply wait gets a new timer row with the same `due_at`.
- One conversation timer, the **settle timer** ([ADR 0024](./0024-independent-runs-open-questions.md)): at most one pending per conversation, moved to last message + 8 s (max 30 s after the first). Its `order_ts` is the first message's time, so it sorts before a question deadline that the batch beat.
- Leaving a wait marks its timer `ignored`. `advance` ignores a timer whose `wait_seq` is not current.
- **Deadline rule**: a contact event counts for a wait if and only if Meta's `occurred_at < deadline`. A reply timer has `order_ts = deadline` and `due_at = deadline + 30 s` grace. `advance` handles a later message as "timeout first". So any apply order gives the same winner ([05 §5](../design/05-execution-model.md#5-timers)).
- v1 keeps all timers in the inbox. Phase 2, when inbox vacuum lags: a `timer` table for timers due more than 1 h ahead, plus inbox partitions.

## Why
- One wake path for all events: same lock, ordering, dedupe and tests. The conversation drain decides the reply-vs-timeout race ([ADR 0007](./0007-conversation-serialization.md)).
- No separate scheduler to run or fail over. A partial index on pending `due_at` keeps claims fast (~0.5 GB at 12M pending, estimate).
- `wait_seq` is a cheap correctness backstop, a fencing token in spirit ([DDIA ch. 8](https://dataintensive.net/)).
- No jitter: a herd of equal `due_at` from a viral minute clears in seconds.

## Trade-offs
- Precision is "within seconds"; under overload timers fire late, never early.
- Every reply timeout is 30 s later than configured. A reply sent before the deadline whose webhook arrives more than 30 s after it is lost to the timeout (counted as `late_reply_after_grace_total`).
- Long-lived timer rows sit in the hottest table until phase 2.

## Alternatives considered
- Separate `timer` table and copy job in v1: one more moving part and a second liveness source.
- Redis sorted set, SQS delay, cron per run: extra systems or limits. Temporal timers: [ADR 0004](./0004-own-state-machine-not-temporal.md).

## Revisit when
- Measured webhook delay p99 is above the grace: raise the grace, or add a pre-expiry check ([ADR 0018](./0018-reconciliation.md)).
- Inbox vacuum lags or dead tuples grow across autovacuum runs: add the phase-2 `timer` table and partitions.
