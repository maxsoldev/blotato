# 0004. Own durable state machine on Postgres, not Temporal

- **Status**: Accepted
- **Context**: Runs wait hours to days and must survive crashes. Durable execution frameworks (Temporal and similar) solve this generally ([DDIA 2nd ed. ch. 5, "Durable Execution and Workflows"](https://www.oreilly.com/library/view/designing-data-intensive-applications/9781098119058/)).

## Decision
Build a small durable state machine: run row + inbox (events, timers) + outbox (effects) in Postgres, driven by the pure `advance`.

## Why
| Need | Temporal | Own state machine |
|---|---|---|
| Durable waits, timers, no held worker | yes ([timers](https://docs.temporal.io/workflow-execution/timers-delays)) | yes (inbox rows) |
| Flows defined by customers as data | interpreter workflow; versioning of interpreter code still needed | native: versions are data |
| Inbound DM -> which run | ours anyway (signal routing needs our correlation table) | same table |
| Per-account rate limits across all runs | ours anyway (Meta limits are per account, not per workflow) | lanes ([ADR 0013](./0013-per-account-send-lanes.md)) |
| Query runs (list waiting runs, stats, timeline) | visibility API, limited | plain SQL |
| Ops | new cluster (or cloud cost per action), new skills | Postgres we already run |
- The hard parts here (correlation, lanes, platform windows) are not what Temporal solves. What it solves (durable timers, retries) is ~3 tables for our narrow case.

## Trade-offs
- We own bugs Temporal has already fixed (timer drift, retries, history). Mitigated by the narrow scope and pure core tests.
- No built-in replay debugger; we have the run log.

## Alternatives considered
- Temporal (self-hosted or cloud); AWS Step Functions (per-transition cost, 1 MB-style payload and history limits, unverified); a job queue library with delayed jobs (no correlation, no state model).

## Revisit when
- Steps become general code (loops, sub-flows, compensation across services), or several teams need durable workflows. `advance` can then run inside a Temporal workflow ([ADR 0003](./0003-functional-core-ports.md)).
