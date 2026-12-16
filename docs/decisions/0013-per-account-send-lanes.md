# 0013. Per-account send lanes: rate limit, breaker, and fair scheduling in one place

- **Status**: Accepted
- **Context**: Meta limits are per account and per call type: 750 private replies/h; Send API 100 calls/s (Instagram Login) or 300 calls/s (Facebook Login) ([rate limiting](https://developers.facebook.com/docs/graph-api/overview/rate-limiting)). Above 72,000 messages sent and received, an IG account "cannot send new messages" ([Messenger rate limits](https://developers.facebook.com/documentation/business-messaging/messenger-platform/overview/rate-limiting)). One viral account must not delay others. 429s, outages and revoked tokens must not fail runs needlessly.

## Decision
- One `send_lane` row per `(channel_account_id, rate_class)`: a token bucket set under Meta's limit, a breaker, a pause reason, a lease. `http` lanes are keyed by target host (10 in flight); the `llm` lane has a daily cost budget.
- **One writer of lane state: the leaseholder.** Senders lease ready lanes with `FOR UPDATE SKIP LOCKED`, oldest `last_served_at` first, for a slice (1 s or 50 effects). A lane is ready when it has due outbox rows, found by a loose index scan on `outbox_lane`. The engine and T-record never write the lane ([05 §3](../design/05-execution-model.md#3-unit-of-work)).
- **Pre-debit on lease**: the lease `UPDATE` refills the bucket and subtracts k = min(tokens, 50, due effects). The holder may spend only those k. Release refunds unused tokens, fenced on `lease_epoch`. Lease 10 s; the holder checks it on a monotonic clock before each call; a new holder may take over only after `lease_until + 5 s`. So two holders after a long pause can never exceed the rate.
- Errors by class ([06 §8](../design/06-reliability-concurrency.md#8-platform-failure-handling)): throttle pauses the lane; retryable backs off with full jitter, max 5 attempts; 5 failures in 30 s open the lane breaker; a token error pauses all lanes of the account. Above the lane breakers, a platform breaker per `(channel, rate_class)` is an operator hold in v1.
- **Two-level fairness**: when senders are saturated, the lease query skips tenants that already hold 8 leases. So round robin is across tenants first, then across a tenant's lanes ([AWS fairness](https://aws.amazon.com/builders-library/fairness-in-multi-tenant-systems/)).
- **Volume guard** (72k cap; window not stated by Meta, we assume 24 h, unverified): hourly roll-ups in `account_volume`. Above 80%, first messages (private replies, bypass DMs) wait while DMs of engaged runs go on; above 95%, all DM lanes of the account pause ([appendix A5](../design/appendix-a-meta-details.md#a5-rate-limits-and-the-account-volume-guard)).

## Why
- The bottleneck is per account, so the limiter must be per account. Round robin over lanes means a backlog in one lane does not block others.
- One writer per lane: no hot row, no stale token write, no distributed rate limiter, no Redis.
- Retries at one layer, with a cap and jitter ([AWS retries](https://aws.amazon.com/builders-library/timeouts-retries-and-backoff-with-jitter/)); breakers stop hammering a dead dependency ([Release It!](https://pragprog.com/titles/mnee2/release-it-second-edition/)). Paused effects stay `pending` with their deadlines.
- The volume guard protects the tenant's whole inbox, including human replies, and spends the last budget on contacts who already engaged.

## Trade-offs
- Pre-debit can leave up to k tokens unused for one lease after a crash: a little throughput, never extra rate.
- Slow lanes cost about 2 lane writes per send (~10% of the write budget at peak, estimate).
- One sender process serves an account at a time (async I/O makes 100/s easy).

## Alternatives considered
- Global queue with a shared Redis token bucket per account: more parts; fairness still needs extra logic.
- Rely on Meta 429s: wastes calls; can trigger "abusive" signals.

## Revisit when
- Lease-pick p99 grows: try a `next_due_at` hint, with release writing `LEAST(next_due_at, $x)` so it cannot lose an engine's lower value.
- Lease writes pass a few thousand per second (~10x): senders own hash ranges of lanes, fenced on a range epoch ([ADR 0020](./0020-region-and-sharding-path.md)).
- A single account needs more than one sender process.
