# 0010. Transactional outbox; runs await critical effects; one DM in flight per contact

- **Status**: Accepted
- **Context**: A run changes state and sends messages. A crash between the two must not lose or duplicate work. DMs to one contact must arrive in order, also when the contact has several runs ([ADR 0024](./0024-independent-runs-open-questions.md)). The contact can answer before we record our own send.

## Decision
- `advance` returns effects. The engine commits them to `outbox` in the same transaction as the run state. No network call inside a transaction (I5).
- Critical effects (`private_reply`, `send_dm`, critical `http_request`) put the run in `wait = effect`. The next step starts only after the `effect_result`. Best-effort effects (`public_reply`) do not block.
- **At most one DM in flight per contact** (I2) is a sender rule: a partial unique index on `outbox (contact_id)` for DM kinds in `sending`/`ambiguous`.
- Early replies: typed messages belong to the conversation, not to a run. They wait for the settle timer, and the batch waits while a DM of ours to the contact is not terminal, so the question is open when the batch is read. A tap before its question is open is held (`due_at += 2 s`, max 5).
- Backlog bypass: if a run's first `private_reply` is still `pending` when the contact DMs us, the engine cancels it (`UPDATE ... WHERE state='pending'`) and sends the same content as `send_dm`. In `sending` or `ambiguous`, the effect result decides ([ADR 0014](./0014-private-reply-backlog-policy.md)).

## Why
- Outbox: state and intent commit together; a relay sends after commit ([microservices.io](https://microservices.io/patterns/data/transactional-outbox.html), [Brandur job drain](https://brandur.org/job-drain)).
- Awaiting gives one message in flight per run; the sender rule extends it to one per contact. So DMs keep their order, and we stay clear of Meta's per-thread throttle: sends "may be rate limited if too many messages are sent to a single thread" ([Messenger rate limits](https://developers.facebook.com/documentation/business-messaging/messenger-platform/overview/rate-limiting)).
- Failure has one place to branch: the effect result. The public reply goes out only after the private reply succeeded, so we never say "Sent you a DM!" falsely.

## Trade-offs
- One extra transaction and about a second of latency per critical send.
- A DM of run B can wait behind an `ambiguous` DM of run A (about 30 s plus a `lookup`).

## Alternatives considered
- Fire-and-forget sends with sequence numbers and ordering in the sender: more sender logic; failure handling spread out.
- Send inside the transaction: holds locks during network calls; crash semantics unclear.

## Revisit when
- Latency from awaiting matters (several DMs in a row). Then allow a batch of ordered sends per step as one effect.
