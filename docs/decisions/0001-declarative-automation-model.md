# 0001. Declarative, versioned automation: trigger + typed steps + named outcomes

- **Status**: Accepted
- **Context**: The assignment lets us choose the generality level. Customers (and their AI agents) build many funnels: link drop, email gate, coupon, quiz, CRM. Blotato uses a fixed pipeline of optional steps ([API](https://help.blotato.com/rest-api-reference/dm-automations)).

## Decision
An automation version is immutable JSON: one trigger plus a graph of typed steps. A step exits by a named outcome (`next`, `captured`, `timeout`, ...). Cycles are allowed only through a wait step, with a visit cap. No parallel branches, no joins, no code steps.

## Why
- Covers 20 of 20 catalogued use cases with config or one plugin ([README §10](../../README.md#10-extensibility)).
- A conversation is sequential by nature: one message at a time. A graph with one cursor matches that.
- Static validation is easy: reachability, wired outcomes, window checks, capabilities ([ADR 0016](./0016-window-aware-validation.md)). Agents get precise errors.
- Few general step types over many special ones: deep modules ([Ousterhout](https://web.stanford.edu/~ouster/cgi-bin/book.php)).

## Trade-offs
- More complex than Blotato's pipeline: the validator and the UI must handle a graph.
- No "do A and B in parallel". A follow-up and a webhook run one after another.

## Alternatives considered
- Hardcoded flow: fastest to ship; every new funnel is a deploy.
- Fixed pipeline (Blotato): easy UI; no branches (quiz, coupon `empty`, follow gate `unknown`).
- Full DAG / workflow language: parallel sends in one conversation break ordering; hard to validate; few use cases need it.

## Revisit when
- Customers need parallel branches or joins (e.g. wait for payment OR reply, whichever first, with different paths). A multi-event wait step may cover it first.
