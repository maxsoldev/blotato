# 0003. Functional core: pure `route` and `advance`, with ports and adapters

- **Status**: Accepted
- **Context**: Most bugs in this domain are about order, duplicates, and crashes. We need to test those cheaply, and to add channels without touching the logic.

## Decision
All flow logic is two pure functions: `route(conversation, event)` decides which runs an event reaches, and `advance(run, event, ctx) -> Decision{run, effects, log}` moves one run (invariant I6). No I/O, no clock, no randomness inside. The shell owns I/O through ports: `EventSource`, `ChannelGateway`, `Interpreter`, `RunStore`, `Queue`, `Scheduler`, `Clock` ([README §2](../../README.md#the-two-pure-functions)).

## Why
- Every strain round becomes a table test: (state, event sequence, clock) -> expected state and effects ([Bernhardt, FCIS](https://www.destroyallsoftware.com/screencasts/catalog/functional-core-imperative-shell)).
- Crash safety is simple: a decision is data; it is committed with the state, or not at all ([ADR 0010](./0010-transactional-outbox-awaited-effects.md)).
- Channels are adapters behind ports ([Cockburn, Hexagonal](https://alistair.cockburn.us/hexagonal-architecture)). Dependencies point inward ([Clean Architecture](https://blog.cleancoder.com/uncle-bob/2012/08/13/the-clean-architecture.html)).
- Dry-run for agents is free: run `advance` with a fake gateway.
- Portable: the same `advance` could run inside a Temporal workflow later ([ADR 0004](./0004-own-state-machine-not-temporal.md)).

## Trade-offs
- Steps that need data (follower check, LLM) need two hops: emit effect, wait for result. More states than inline calls.
- Developers must keep discipline: no "quick" network call inside a step.

## Alternatives considered
- Steps that call APIs directly (classic job handlers): less code; crash and retry semantics spread over every step.

## Revisit when
- A step type cannot be expressed as effects + results. None found in the catalogue.
