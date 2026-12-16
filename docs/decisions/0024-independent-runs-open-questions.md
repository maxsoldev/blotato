# 0024. Independent runs; answers belong to the contact; typed replies go to open questions

- **Status**: Accepted. Supersedes the earlier one-run-per-contact rule (retired ADR 0008).
- **Context**: One run per contact made routing trivial, but it needed extra rules for a second trigger and for old waits, and each lost a lead in some case: Jane in a "pricing" wait comments "guide" and gets nothing; a week-old wait is cut off and her late email is not saved. The real question was never "which run owns the contact". It was "which question does this text answer".

## Decision

One sentence: **runs are independent; answers belong to the contact; taps route exactly; typed messages are collected until the user pauses, then an interpreter assigns them to open questions; our own checks accept or reject every value.**

| Concept | Rule |
|---|---|
| **Run** | One automation in progress for one contact. A contact can have many runs at once. A trigger never checks for other runs ([ADR 0009](./0009-trigger-selection-and-reentry.md) rules still apply: one run per comment, priority, once per post). |
| **Question** | A `wait_for_reply` step that asks for one named **field** (`email`, `topic`, `size`) with a **check**: `email`, `choice(options)`, `number`, or `free_text`, plus validation. |
| **Contact fields** | Accepted answers are saved on the contact and shared by all runs. A run that reaches a question whose field is on file skips it (`skip_if_known`, default true). |
| **Open question** | A question that was asked and is not yet answered, expired, or cancelled. It is the run's `reply` wait. A contact can have several. Each has its own deadline; an expiry affects only its run. |

Routing of contact input (in the engine transaction, under the contact lock):

1. **Tap** (button, quick reply): the payload holds a signed `{run_id, step_id, wait_seq}`. Exact.
2. **Swipe-reply**: the `reply_to` message ID is matched to our outbox `platform_ref`, then to that run's open question. Exact. IG support unverified; sandbox test.
3. **Plain text**: saved, then the conversation **settle timer** moves to last message + 8 s (debounce; one timer row per conversation; at most 30 s after the first unread message). When it fires, all uninterpreted messages go to the **interpreter** as one batch. The batch waits while a DM of ours to this contact is not yet terminal (max 60 s), so a question whose prompt is in flight is open before we read the batch.
4. **Interpreter** (a port, two adapters):
   - **Rules** (v1; always on; also the fallback): each open question extracts its field from the batch (an email anywhere, an option match, a number). Two questions that want the same kind of value: the newest question wins. A `free_text` question takes the batch only if no other question took anything, and only the newest one.
   - **LLM** (v1.1; per-tenant flag): fast path first: one open question and the rules find its value -> no LLM call. Else a small model gets the open questions (id, field, type, options) and the uninterpreted messages. It returns strict JSON `[{question_id, value, from_message_ids}]`. Every value passes our check or is dropped. Timeout 5 s, over budget, or breaker open -> rules.
   - Interpretation is an effect. The LLM result is a stored inbox event, so a replay never calls the model again.
5. **Accepted answer**: saved as a contact field. Every open question that asks that field is answered. The messages are marked used.
6. **Nothing accepted**: only the newest open question reprompts, once per batch, and only if the batch has a message sent after that question was asked. `reprompt.max` per question as before.
7. **Text that no question used** may start a `message_received` (DM keyword) automation. Interpret first, then triggers.

Required changes elsewhere:
- **Sender rule: at most one DM in flight per contact.** No DM to a contact is claimed while another DM to it is `sending` or `ambiguous`. A partial unique index `outbox (contact_id) WHERE kind IN ('private_reply','send_dm') AND state IN ('sending','ambiguous')` enforces it. This keeps echo matching and `lookup` single-candidate ([06 §3](../design/06-reliability-concurrency.md#3-idempotency-and-ambiguous-outcomes-per-effect-kind)) and keeps message order per contact.
- **Two pure functions** in one engine transaction: `route(conversation, event)` returns deliveries per run; then `advance(run, event)` per affected run ([05 §3](../design/05-execution-model.md#3-unit-of-work)).
- **Conversation state**: the settle timer is one inbox row per conversation; the in-flight LLM call is a marker on `contact`; each message row has `interpreted_at` and `used_by` ([04 §3](../design/04-data-model.md#3-runtime-tables)).
- **Human takeover** stops all the contact's runs (`cancelled`, `human_takeover`), not one.
- **Deadline vs settle**: the deadline rule is unchanged: a reply counts if Meta's timestamp is before the deadline. Settle (8 s) + LLM timeout (5 s) is less than the 30 s grace, so a reply sent before the deadline is interpreted before the timer is due.

## Why
- The old rules each lost a lead in a named case. Independent runs lose none: a new trigger always runs, and an old wait just expires at its own deadline.
- "Answers belong to the contact" closes the late-answer case with no extra slot: the email answers the old question and the new one, and the run that reaches it later skips the question.
- Taps and swipe-replies carry their own correlation ID, so they are exact (EIP [Correlation Identifier](https://www.enterpriseintegrationpatterns.com/patterns/messaging/CorrelationIdentifier.html)). Only typed text is ambiguous, and only when two questions are open.
- The settle window is an EIP [Aggregator](https://www.enterpriseintegrationpatterns.com/patterns/messaging/Aggregator.html) with a timeout completion rule. People split one answer over several messages ("my email is", "jane@x.com"); reading the batch once gives one decision and at most one reprompt.
- The LLM only proposes; our check decides. Its output is limited to a schema of question IDs and values, and its text never goes into a DM. OWASP lists both as prompt-injection mitigations: a defined output format checked by deterministic code, and least privilege for the model ([OWASP LLM01](https://genai.owasp.org/llmrisk/llm01-prompt-injection/)).
- The one invariant the old rule gave for free (one DM in flight per contact, I2) moves to the sender, where the in-flight state lives.

## Trade-offs
- Every typed answer waits ~8 s before we act on it. Taps are not delayed.
- Two questions of the same type open at once ("your email?" from two runs that ask different fields of type email) are resolved by "newest wins" in the rules adapter. Rare; the LLM adapter reads context better.
- A contact can now get DMs from two runs in one conversation. Re-entry rules, the one-DM-in-flight rule and the volume guard bound it.
- Two comments by one contact while private replies wait in a backlog use two private-reply slots, not one.
- The sender's claim checks one more condition, and a rare unique-index violation makes a T-claim retry.
- LLM adapter: cost, ~1 s latency, a data processor (DPA, no training on our data), and a golden test set before every model or prompt change.

## Alternatives considered
- One run per contact: simple routing; extra rules and named lost leads (above).
- Route typed text to the newest run only: wrong for "two answers in one message" and for an old question the contact answers late.
- Ask the contact to choose ("Which question are you answering?"): bot-like; one more round trip.
- LLM as the only interpreter: no deterministic fallback; cost on every reply.

## Revisit when
- `settle` latency hurts conversion (measure answer-to-link time): settle early when one question is open and the message alone passes its check.
- `interpret_conflict_total` (two questions wanted the same value) is a visible share of batches: turn the LLM adapter on by default.
- Golden-set accuracy of the LLM adapter drops below the rules adapter on any case: block the model or prompt change.
