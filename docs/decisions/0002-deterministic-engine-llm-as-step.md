# 0002. Deterministic engine; LLMs only as optional parts

- **Status**: Accepted
- **Context**: Blotato is a "social media API + MCP for AI agents" ([Blotato](https://www.blotato.com/)). One option is an LLM agent that reads every comment and decides what to send. The other is a customer-configured rule engine.

## Decision
The engine runs customer-configured, deterministic automations. LLMs plug in at four points only: an intent matcher for triggers, `llm_extract` and `llm_classify` steps, and the LLM adapter of the reply interpreter (v1.1, per tenant; it proposes which open question a typed message answers, and our check accepts or drops each value, [ADR 0024](./0024-independent-runs-open-questions.md)). Their outputs are stored as effect results and never re-asked.

## Why
- Volume and cost: ~1M runs/day (estimate, [README §9](../../README.md#9-scale)). An LLM call per comment adds cost and seconds of latency to every run.
- Predictability: the customer must know what their brand account will DM. A rule they wrote is auditable; a model output is not.
- Platform risk: Meta flags "bothersome or abusive" messaging (613/2018338, [Meta research §6](../research/meta-platform-constraints.md#6-rate-limits)). Free-form generated DMs raise that risk.
- Replay and tests need determinism ([Functional Core](https://www.destroyallsoftware.com/screencasts/catalog/functional-core-imperative-shell)).
- The agent value is at authoring time: agents write, validate and dry-run automations through the API and MCP ([README §10](../../README.md#10-extensibility)).

## Trade-offs
- Keyword matching misses fuzzy intent ("how much??"). The optional intent matcher covers it at a cost.
- Less "magic" than a conversational agent.

## Alternatives considered
- LLM agent per comment: flexible; expensive, slow, non-deterministic, hard to bound.
- No LLM at all: simplest; loses real value in extraction, intent and messy replies.

## Revisit when
- Customers ask for open conversations (sales assistant). Then add a `conversation_agent` step with a turn budget and handoff, still inside a run.
