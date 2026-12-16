# 0019. Modular monolith with role-separated process pools; no microservices

- **Status**: Accepted
- **Context**: The system has ingest, engine, sender, reconciler, API. They share one domain model and one transaction boundary (the conversation).

## Decision
One codebase and one container image. A `ROLE` setting picks the process role: `ingest`, `engine`, `sender`, `reconciler`, `api`, `housekeeper`. Each role is a separate deployment with its own autoscaling and resources. Modules inside the code follow the ports of [ADR 0003](./0003-functional-core-ports.md); the [mock](../../mock/README.md) shows the layout.

## Why
- Bulkheads where they matter: a sender backlog or a slow customer webhook cannot starve ingest ([Release It!](https://pragprog.com/titles/mnee2/release-it-second-edition/)). Separate pools give that without network boundaries.
- One domain library: the validator, `advance`, and step types are the same code in API dry-run and in the engine.
- No cross-service transactions: the outbox, the run, and the inbox commit together ([ADR 0005](./0005-postgres-store-queue-timers.md)).
- Small team, one deploy pipeline, simple local runs.

## Trade-offs
- All roles deploy together: a bad release hits all. Mitigated by canary per role.
- Language and runtime are shared.

## Alternatives considered
- Microservices per role or per channel: independent deploys; more ops, network calls, and distributed failure modes for no current gain.
- One process doing everything: simplest; no bulkheads, no independent scaling.

## Revisit when
- Separate teams own channels or the engine, or a role needs a different runtime (e.g. a GPU LLM service). Ports are the cut lines.
