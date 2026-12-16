# 0005. Postgres as the store, the queue, and the timer wheel

- **Status**: Accepted
- **Context**: We need durable state, two queues (inbox, outbox), timers, and dedupe. Peak ~6,000 row writes/s, average ~360/s (estimates, [README §9](../../README.md#9-scale)).

## Decision
One Postgres database holds config, runs, `inbox` (events and timers), `outbox` (effects), `send_lane`, and the run log. Workers claim with `FOR UPDATE SKIP LOCKED`. No Kafka, no Redis, no separate scheduler in v1.

## Why
- One transaction covers "apply event, change state, record effects, mark event done". No dual write between a DB and a broker ([Transactional Outbox](https://microservices.io/patterns/data/transactional-outbox.html)).
- The primitives exist: `SKIP LOCKED` ([SELECT](https://www.postgresql.org/docs/current/sql-select.html)), partial unique indexes ([docs](https://www.postgresql.org/docs/current/indexes-partial.html)), `ON CONFLICT` ([INSERT](https://www.postgresql.org/docs/current/sql-insert.html)).
- The real throughput limit is Meta (750 private replies/h per account), not our queue.
- One system to run, back up, fail over, and query.

## Trade-offs
- Postgres queues degrade with dead tuples under long transactions ([Brandur](https://brandur.org/postgres-queues)). We keep claim transactions short, delete done rows, run analytics on a replica.
- Polling latency: workers poll every 200 ms. No `LISTEN/NOTIFY` on the hot path: `NOTIFY` is reported to take a global lock at commit (public report, unverified), and polling is enough. Config changes do not use it either: PgBouncer in transaction mode gives no session for `LISTEN`, so engines cache the live set with a 5 s TTL ([04 §2](../design/04-data-model.md#2-configuration-tables)).
- One primary is a write ceiling.

## Alternatives considered
- Kafka/SQS + DB: better fan-out and throughput; dual-write problem, more ops, no transactional link to state.
- Redis for timers and rate limits: fast; another stateful system to fail over; durability trade-offs.

## Revisit when
- Inbox claim p99 > 100 ms, dead tuples grow between vacuums, > ~5k claims/s sustained, or primary CPU > 60% at peak. Then follow the path: scale up, partition the queue tables, move transport to SQS/Kafka keyed by account, shard by channel account ([ADR 0020](./0020-region-and-sharding-path.md)).
