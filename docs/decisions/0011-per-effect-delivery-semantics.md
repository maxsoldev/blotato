# 0011. Delivery semantics chosen per effect kind; explicit ambiguous state

- **Status**: Accepted
- **Context**: Meta documents no idempotency key for the Send API or private replies ([Meta research §8](../research/meta-platform-constraints.md#8-idempotency)). A timeout or crash after the call leaves the outcome unknown. Exactly-once delivery is impossible ([Treat](https://bravenewgeek.com/you-cannot-have-exactly-once-delivery/)). We must pick a side per effect.

## Decision
- Sender phases: claim (`sending`, new random `claim_id`, `attempt+1`, lease) -> call -> record fenced on `claim_id` ([Brandur](https://brandur.org/idempotency-keys)). A random UUID cannot repeat after an async failover; a counter can. `effect_key = hash(run_id, effect_seq, step_id, visit)`.
- Timeout after send, or lease expiry -> `ambiguous`, `not_before = now() + 30 s`. The sender re-claims it like a `pending` row and runs the policy below under its new claim.
- **Echoes are evidence, not owners.** An echo that matches one of our effects by exact ID writes `echo_mid` in any state and changes the state only if the row is `ambiguous`. Unmatched while a DM of ours to that contact has unknown delivery: held 60 s and matched again. Unmatched with nothing of ours in flight: someone else wrote, so human takeover. Rules: [06 §3](../design/06-reliability-concurrency.md#3-idempotency-and-ambiguous-outcomes-per-effect-kind).
- Every outbox transition has one owner and one fence. Each move of a critical effect to a terminal state writes its `effect_result` in the same transaction.

| Kind | Policy on an unknown outcome | Net |
|---|---|---|
| `private_reply` | retry; only the "already has a reply" error = sent ([appendix A7](../design/appendix-a-meta-details.md#a7-private-reply-specifics)); unknown at `expires_at` -> run `expired (delivery_unknown)`, no public reply, `start_key` kept | effectively once (Meta allows 1 per comment) |
| `send_dm` | an echo in the first 30 s resolves it; else look up our message in the conversation; not found -> retry | at-least-once |
| `public_reply` | look up our reply on the comment; not found -> retry once; lookup fails -> give up | at-most-once leaning |
| `http_request` | retry with `Idempotency-Key: <effect_key>` | at-least-once + receiver dedupe |
| `llm_call`, `check_follower` | retry | no external side effect |

## Why
- Choose by the cost of each failure: a missing link DM loses the lead; a duplicate link is minor. A duplicate public comment is visible spam; a missing one is minor.
- Use the platform's natural idempotency where it exists (1 private reply per comment).
- A deterministic `effect_key` makes intents unique and gives customers a dedupe key ([AWS idempotent APIs](https://aws.amazon.com/builders-library/making-retries-safe-with-idempotent-APIs/), [Stripe](https://stripe.com/blog/idempotency)).
- Fencing stops a paused sender from overwriting a newer attempt ([DDIA ch. 8](https://dataintensive.net/)).

## Trade-offs
- `app_id` alone does not prove a message is from a run: the tenant's own API sends share the app. Only effect-specific evidence counts.
- Lookups use the Conversations API (2 calls/s per account). Fine: ambiguous outcomes are rare.
- The "already replied" subcode comes from a third-party report, not a Meta page. Only that subcode maps to success; any other error on retry keeps its normal class, so a throttle never gives a false "Sent you a DM!".
- Customer webhooks are retried, unlike Blotato (15 s, no retry, [API](https://help.blotato.com/rest-api-reference/dm-automations)). Receivers must dedupe.

## Alternatives considered
- One global policy (always retry, or never retry): simpler; spam for public replies or lost leads for DMs.

## Revisit when
- Meta adds an idempotency key, or IG echoes are shown to carry `metadata` reliably ([Messenger echoes](https://developers.facebook.com/docs/messenger-platform/reference/webhook-events/message-echoes)). Then DMs become effectively once.
