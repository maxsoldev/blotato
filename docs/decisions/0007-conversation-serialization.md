# 0007. The conversation (contact row) is the unit of serialization; one account per transaction

- **Status**: Accepted
- **Context**: Events for one contact race: reply vs timer, two comments on two posts, duplicates, effect results. Runs of two automations can touch the same contact. We need one clear rule for "who may change what, when".

## Decision
- Every engine transaction locks exactly one `contact` row before it reads or writes any run of that conversation. The claim statement locks it with `FOR UPDATE OF contact SKIP LOCKED` and returns only the conversation key; a second statement reads that conversation's due inbox rows and applies them in `order_ts` order. Ingest creates the contact row, so the engine never inserts one ([05 §3](../design/05-execution-model.md#3-unit-of-work)).
- Invariant I4: every write transaction touches one channel account and at most one conversation.

## Why
- Helland: pick an entity as the unit of atomic update and never need a transaction across entities ([Life beyond Distributed Transactions](https://queue.acm.org/detail.cfm?id=3025012)). Here the entity is the conversation: all its runs, the window, contact fields, open questions.
- Makes races R1, R2, R6, R8 in [06 §5](../design/06-reliability-concurrency.md#5-races-catalogue) disappear by construction.
- A row lock on a real row: visible, no hash collisions, no extra lock namespace (vs advisory locks, [Postgres locking](https://www.postgresql.org/docs/current/explicit-locking.html)).
- I4 makes later sharding by `channel_account_id` a routing change ([ADR 0020](./0020-region-and-sharding-path.md)).
- READ COMMITTED is enough: all reads that matter happen after the lock ([DDIA ch. 7](https://dataintensive.net/)).

## Trade-offs
- Features that span contacts (a global counter, a coupon pool) need a separate primitive ([ADR 0017](./0017-local-effects-in-transaction.md)).
- A very chatty contact serializes on one row. Harmless: humans type slowly.

## Alternatives considered
- Optimistic `version` column on `run` only: does not cover "no run yet" (two comments creating two runs).
- Advisory lock on `hash(account, contact)`: works; less visible; collisions possible.
- Per-run lock: does not protect conversation-level state (contact fields, open questions, the settle timer, [ADR 0024](./0024-independent-runs-open-questions.md)). A contact can have many runs; one answer can close questions of two runs in one transaction.

## Revisit when
- Cross-account features appear (e.g. one contact identity across IG and FB). Then the entity grows, or a saga links two entities.
