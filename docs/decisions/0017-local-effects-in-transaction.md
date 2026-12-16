# 0017. Local effects (DB-only) run inside the engine transaction; shared pools use SKIP LOCKED

- **Status**: Accepted
- **Context**: Some steps change shared DB state across runs: a unique coupon pool, a "first 100" giveaway, contact fields. They must not double-issue under viral concurrency, and a crash must not waste an item. `advance` is pure and cannot touch the DB.

## Decision
- An effect is **local** if it touches only our DB. The engine runs local effects inside the same transaction, then calls `advance` again with their results (max 5 loops).
- `claim_pool_item` (one code per contact, also across runs and retries):
  1. If the contact already holds an item of this pool, return it (idempotent).
  2. Else `SELECT id FROM pool_item WHERE pool_id = $1 AND state = 'free' ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED`, then `UPDATE ... SET state = 'claimed', claimed_by_contact = $contact, claimed_by_run = $run`. `UNIQUE (pool_id, claimed_by_contact)` and `UNIQUE (pool_id, value_hash)`. No row -> outcome `empty`.
  The code is stored in run vars, and the outbox payload is fixed at commit, so a retry or an ambiguous resend sends the **same** code.
- **Release only on proof of non-delivery**, in the engine transaction that handles the effect result: the DM went `pending -> expired` or `cancelled` (no sender called Meta), or Meta returned a terminal "not sent" error (outside window, blocked). Then `state = 'free'`, logged.
- **Never release from `ambiguous`** (maybe delivered; the engine sees `expired_unknown` instead of `expired`, [06 §6](../design/06-reliability-concurrency.md#6-retries-backoff-jitter)): the item becomes `quarantined`; the tenant can release it by hand. So every state we release from has no in-flight sender and no possible delivery.
- "First N" means first engine commit, not first comment. The tenant UI says so for giveaways.
- `set_contact_field` updates the locked `contact` row.

## Why
- Atomic with the run state: a crash rolls back both; the item stays free (no lost codes).
- `SKIP LOCKED` lets 100 concurrent runs take 100 different items without waiting on each other ([Postgres SELECT](https://www.postgresql.org/docs/current/sql-select.html)).
- The core stays pure: it only asks for "claim" and receives "item X" or "empty".
- No outbox round trip for DB-only work: lower latency, fewer states.

## Trade-offs
- A pool is shared across conversations of one channel account, so v1 pools belong to one channel account (keeps I4). A tenant-wide pool across accounts is not supported in v1.
- The engine transaction grows a little.

## Alternatives considered
- Pool claim as a remote effect via the outbox: one more hop; same SQL.
- Counter column (`remaining = remaining - 1`): a hot row under viral load; no unique codes.

## Revisit when
- Pools must span shards. Then pools become their own service with reservations.
