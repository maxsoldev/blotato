# 0020. One region, multi-AZ; warm standby region in phase 2; shard by channel account when needed

- **Status**: Accepted
- **Context**: We need to survive an AZ failure and a DB failover now, a plan for region loss, and a plan for 10x growth (~60k row writes/s peak, estimate, [README §9](../../README.md#9-scale)).

## Decision
- v1: one region, three AZs. Managed Postgres with a synchronous standby in another AZ (RPO 0; on RDS Multi-AZ "failover times are typically 60–120 seconds", [RDS failover](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/Concepts.MultiAZ.Failover.html)). Region loss: restore from cross-region backups (RTO hours, estimate).
- **Phase 2**, when an SLA asks for region RTO: a warm standby region (async replica + images at minimum scale). Manual promote by the incident commander, decided by minute 15 (Meta disables a failing webhook after 1 h). Target RTO 30 min, RPO seconds. The old region fences itself: senders send only with a fresh lane lease and a fresh global `active_region` flag. Runbook: [06 §10](../design/06-reliability-concurrency.md#10-database-failover).
- **Growth path**: scale up -> partition the queue tables -> move transport to SQS/Kafka keyed by account -> shard by `channel_account_id` with a directory.
- **Cells at 10x-100x**: a cell is the full v1 stack, sized for ~3x today's peak. A thin global layer holds the directory `channel_account_id -> cell`, tenants, auth and billing. Ingest stays global and stateless: verify, look up the cell, forward. Senders move from per-lane leases to range leases ([ADR 0013](./0013-per-account-send-lanes.md)).

## Why
- Invariant I4 (one account per transaction, [ADR 0007](./0007-conversation-serialization.md)) means a shard or home region per account needs no cross-shard transactions ([Helland](https://queue.acm.org/detail.cfm?id=3025012)).
- A conversation needs a single writer. Active-active would need home regions anyway, which is the sharding directory, built when needed.
- Region outages are rare; a manual promote with a tested runbook is cheaper than active-active.

## Trade-offs
- Region loss: minutes of downtime and seconds of committed data lost (async). Polling recovers lost comments; a few DMs may be lost or repeated ([06 §10](../design/06-reliability-concurrency.md#10-database-failover)).
- A manual promote needs regular drills.

## Alternatives considered
- Active-active multi-region now: complex conflict handling for one conversation; no requirement justifies it.
- Distributed SQL (CockroachDB, Spanner-like) from day 1: global writes; higher latency per transaction and a new ops model.

## Revisit when
- An SLA demands region RTO in minutes, or data residency (EU tenants) requires home regions. The shard directory then becomes a region directory.
