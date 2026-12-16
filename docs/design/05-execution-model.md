# 05. Execution model

The detail behind [README §5-7](../../README.md#5-execution-model-what-moves-a-run): the transactions in pseudocode, timers
and the deadline rule, routing of contact input, and the trace of one run. Tables: [04](./04-data-model.md). Invariants I1-I6: [README §8](../../README.md#guarantees-the-system-keeps).

## 1. What "execution model" means here

The execution model is the set of rules that move a run from one step to the next. It answers five questions:
- What wakes a run?
- What is one unit of work?
- Where does the state live while the run waits?
- In what order do concurrent events for one contact apply?
- When do side effects happen, relative to the state change?

Our model: a run is a **durable state machine in Postgres**. Only rows in the **inbox** wake it. Each wake is one short **transaction**: it locks the conversation, calls the pure `advance`, and commits the new state together with the effects. A separate **sender** performs the effects later and reports results back through the inbox. No worker holds a run between wakes. (EIP [Process Manager](https://www.enterpriseintegrationpatterns.com/patterns/messaging/ProcessManager.html), [Transactional Outbox](https://microservices.io/patterns/data/transactional-outbox.html).)

## 2. Run lifecycle

```mermaid
stateDiagram-v2
  [*] --> active: trigger matched; run inserted, first message in the outbox
  state active {
    [*] --> waiting_effect
    waiting_effect --> waiting_reply: critical effect ok, next step asks a question (open question)
    waiting_effect --> waiting_effect: effect ok, next step sends again
    waiting_effect --> waiting_delay: next step is delay
    waiting_reply --> waiting_effect: answer accepted, or reprompt sent
    waiting_delay --> waiting_effect: timer fired
  }
  active --> completed: reached end
  active --> failed: terminal effect error, unwired failed or invalid outcome
  active --> expired: wait timeout unwired, private reply or DM undeliverable (deadline passed, window closed), delivery unknown at deadline
  active --> cancelled: archived "stop now", human takeover (all runs of the contact), opt-out, account disconnected
  completed --> [*]
  failed --> [*]
  expired --> [*]
  cancelled --> [*]
```

- Runs are independent: a contact can have many active runs, and a trigger never checks them ([ADR 0024](../decisions/0024-independent-runs-open-questions.md)). Each run has its own deadlines; an expiry ends only that run.
- An `active` run has exactly one wait: `effect`, `reply`, or `delay` (stored in `run.wait_kind`). A `reply` wait is an **open question**. A new run starts waiting on its first message (the private reply).
- Steps without a wait (`branch`, `set_contact_field`, `claim_pool_item`, best-effort `public_reply`) run inside the same `advance` call and do not appear as states.
- Terminal statuses never change again. Wake events for terminal runs are logged and ignored.

## 3. Unit of work

Two kinds of transaction. No network I/O happens inside either one (invariant I5).

**Engine transaction** (one per conversation drain; READ COMMITTED; `lock_timeout = 2 s`):

```text
BEGIN
  -- 1. Claim a conversation, not a row. Lock only the contact.
  k := SELECT c.id FROM inbox i JOIN contact c
         ON (c.channel_account_id, c.platform_user_id) = (i.channel_account_id, i.platform_user_id)
       WHERE i.state = 'pending' AND i.due_at <= $now
       ORDER BY i.priority, i.due_at LIMIT 1
       FOR UPDATE OF c SKIP LOCKED                                   -- conversation lock (ADR 0007)
  -- 2. New statement = new snapshot. Read the work only now.
  rows := SELECT * FROM inbox WHERE conversation = k AND state = 'pending' AND due_at <= $now
          ORDER BY order_ts LIMIT 20                                 -- no SKIP LOCKED, no row locks needed
  conv := load contact + its active runs (run_active_by_contact) + uninterpreted messages
  for each row:
     r := route(conv, row)              -- section 6: deliveries to runs, settle timer, interpret, triggers
     for each (run, event) in r.deliveries:
        decision := advance(run, event, ctx)
        run local effects; feed results back to advance (max 5 loops)
     UPDATE runs; UPDATE contact (fields, interpret marker); upsert the settle row
     INSERT/cancel outbox rows; INSERT timer rows (future inbox rows); INSERT run_log rows
     UPDATE inbox SET state = 'done' | 'ignored' WHERE id = $id AND state = 'pending'
                                                     -- row count must be 1, else ROLLBACK
  last: upsert account_volume.received (only if the drain applied inbound messages)
COMMIT
on ROLLBACK (throw, lock timeout, row-count check):
  new short tx: UPDATE inbox SET attempts = attempts+1, due_at = $now + backoff(attempts), last_error = $e
                WHERE id = $failing_row AND state = 'pending'     -- attempts = 5 -> state = 'dead'
```

The engine never writes `send_lane`. Senders find ready lanes from the outbox itself (below).

Rules this pseudocode encodes (each one closes a real concurrency bug):

| Rule | Why |
|---|---|
| The engine never inserts a `contact`. One `InboxWriter` function, used by ingest **and** the reconciler, inserts dedupe + contact (`ON CONFLICT DO NOTHING`) + inbox row in one transaction ([ADR 0006](../decisions/0006-webhook-ingest.md), [ADR 0018](../decisions/0018-reconciliation.md)) | The claim is an inner join on `contact`, so a row without a contact is never claimed. A second write path without the upsert would strand polled leads. An engine-side `INSERT ... ON CONFLICT` waits on another engine's uncommitted insert. With a lock held, that can deadlock. Ingest holds no queue locks, so its short wait is safe |
| The claim locks the contact with `SKIP LOCKED` and returns only the conversation key | A locked conversation is skipped, not waited on: no convoy of blocked workers, no claim-rollback loop |
| The work is read by a second statement | Under READ COMMITTED, `FOR UPDATE OF c` re-checks only `c` (EvalPlanQual), not `i.state` ([Postgres docs](https://www.postgresql.org/docs/current/transaction-iso.html#XACT-READ-COMMITTED)). A new statement sees the previous drain's commit, so a row that was already applied is not read again |
| `UPDATE ... WHERE state = 'pending'` with a row-count check | Backstop for the rule above. `advance` makes a stale `timer` or `effect_result` a no-op (`wait_seq`), but not a duplicate `message`: that would send a second reprompt |
| The drain does not skip rows | Only the contact-lock holder reads this conversation's rows, so no row of the conversation is held by another worker. A drain that skipped rows held by another worker would apply a conversation's events out of order |
| `attempts` is counted in a separate transaction after a rollback, and the row backs off | A rollback also undoes an `attempts` increment made inside the drain, so a poison row would loop for ever and block its conversation. With the backoff, the next drain skips that row, so the rest of the conversation goes on (`advance` accepts any order); at 5 the row is `dead` and the conversation goes on ([06 §7](./06-reliability-concurrency.md#7-dead-rows-dead-letter-channel)) |

Order guarantee: per conversation, one drain at a time; inside a drain, rows apply in `order_ts` order; across drains, a row applies in the drain after it commits. A late-committed row with an older `order_ts` is applied after newer ones. `route` and `advance` accept any order (stale guard, the settle batch, and the deadline rule in §5). Meta does not promise order either.

Claim cost with hot contacts: the claim skips rows of locked contacts. At most one contact is locked per engine worker, so the scan skips the pending rows of at most W conversations (W = engine workers, 8-16). It does not grow with the number of hot contacts.

The inbox row's user ID is the conversation key. Identity is never re-resolved after the lock ([ADR 0021](../decisions/0021-contact-identity-alias.md)).

**Sender phases** (Stripe-style atomic phases, [Brandur](https://brandur.org/idempotency-keys)):

```text
T-lease:  $lane := a ready lane (query below), FOR UPDATE OF send_lane SKIP LOCKED
          UPDATE send_lane SET lease_epoch = lease_epoch+1, lease_until = $now+10s, leased_by = $me,
            tokens = refill(tokens) - k                                    -- pre-debit k tokens
          WHERE key = $lane AND (lease_until IS NULL OR lease_until < $now - 5s) RETURNING k, lease_epoch
          upsert account_volume.sent += k; COMMIT                          -- volume counted at pre-debit
T-claim:  UPDATE outbox SET state='sending', claim_id=gen_random_uuid(), attempt=attempt+1, lease_until=$now+60s
          WHERE state IN ('pending','ambiguous') AND due                    -- SKIP LOCKED; COMMIT
call:     check lease on the monotonic clock; gateway.execute(effect), 10 s timeout   -- no transaction open
T-record: UPDATE outbox SET state=..., platform_ref=... WHERE id=$1 AND claim_id=$c AND state IN ('sending','ambiguous')
          INSERT inbox (kind='effect_result', run_id, wait_seq, ...); COMMIT   -- never touches send_lane
          0 rows and the row is `expired` with our claim_id: write platform_ref only (evidence)
            and a run_log line "delivered after expiry"; no state change, no effect_result
release:  UPDATE send_lane SET tokens = tokens + unused, breaker, last_served_at = $now, lease = NULL
          WHERE key = $lane AND lease_epoch = $e;  account_volume.sent -= unused (same fence)
```

**Ready lanes come from the outbox, not from a hint.** A lane is ready if it has a due row. The lease query reads the `outbox_lane` partial index with a loose index scan (a recursive CTE that jumps from one `(channel_account_id, rate_class)` to the next, [Postgres wiki](https://wiki.postgresql.org/wiki/Loose_indexscan)). For each lane found, it checks `EXISTS (... not_before <= $now)`, joins `send_lane` (lease free, not paused, breaker closed), orders by `last_served_at`, and takes one with `FOR UPDATE OF send_lane SKIP LOCKED`.
- Cost: one index probe per lane that has `pending`/`ambiguous` rows, not per row. A viral lane with 50k rows costs one probe. Most of the 50k lanes are empty at any time (estimate: hundreds to a few thousand non-empty at peak), so the scan stays small. Measure lease-pick p99.
- Why no stored hint: a `next_due_at` hint has two writers (the engine lowers it, release overwrites it). Under READ COMMITTED, release can overwrite a lower value written after its snapshot, and the lane is never picked again. Without the hint the lane row has one writer, and the engine never locks a lane.

- The `claim_id = $c` check is the fencing token of the outbox row. A sender that lost its lease (long GC pause) cannot overwrite a newer claim ([DDIA ch. 8](https://dataintensive.net/)). It is a random UUID, not a counter, so an async failover that loses some commits cannot make an old claim value valid again. `attempt` stays only as the retry counter (max 5). A late sender may still record its own result if the row is only `ambiguous` (nobody re-claimed it).
- The leaseholder is the only writer of lane state. It may spend only the k tokens it pre-debited. Before each call it checks, on its monotonic clock, that `lease start + 10 s - margin` has not passed; it measures from before the lease statement, so its view ends before the DB's. A new leaseholder can take the lane only after `lease_until + 5 s`. So a paused sender that wakes up can spend at most the tokens it already debited: a double **record** is stopped by `claim_id`, a double **rate** by pre-debit ([ADR 0013](../decisions/0013-per-account-send-lanes.md)).

## 4. How waiting works

- A waiting run is a row with `status = 'active'` and `wait_kind` set. It uses no thread, no connection, no memory.
- The run wakes only when an inbox row for it (or for its conversation) becomes due.
- 1.2M waiting runs cost ~1.2M `run` rows + ~1.2M future timer rows ([README §9](../../README.md#9-scale)). Partial indexes keep the claim index to pending rows only.
- Same principle as Temporal: a waiting workflow holds no worker and wakes on a [timer](https://docs.temporal.io/workflow-execution/timers-delays) or a [Signal](https://docs.temporal.io/encyclopedia/workflow-message-passing). We build only the subset we need ([ADR 0004](../decisions/0004-own-state-machine-not-temporal.md)).

## 5. Timers

- A timer is an inbox row: `kind='timer'`, `run_id`, `wait_seq`, `due_at`. **Each wait has exactly one timer, its `deadline`**, created in the same transaction as the wait. Identity = `(run_id, wait_seq)`. So no wait can last forever. In v1 every timer lives in the `inbox`, so there is one wake path and one place to check liveness. A separate `timer` table for long timers is phase 2, added together with inbox partitioning when the inbox heap needs it ([ADR 0012](../decisions/0012-timers-as-inbox-rows.md)).

| Wait kind | `deadline` = | On fire |
|---|---|---|
| `reply` | step timeout (for example +72 h) | outcome `timeout` |
| `delay` | end of the delay | outcome `next` |
| `effect` | the effect's `expires_at` | `pending` row -> `expired`, outcome `undeliverable`; `ambiguous` row -> `expired_unknown`; `sending` -> re-arm. Full rule: [06 §6](./06-reliability-concurrency.md#6-retries-backoff-jitter) |

- So an effect wait ends even when no sender reads its lane (paused for `needs_reconnect`, breaker open). The sender still checks `expires_at` before each call.
- The `deadline` of a reply step is stored in `stepState` and stays the same across reprompts: each re-entry into the reply wait gets a new `wait_seq` and a new `deadline` timer row with the same `due_at`.
- One conversation timer: the **settle timer** (`kind='settle'`, at most one pending per conversation). Each typed message moves its `due_at` to message + 8 s, capped at first message + 30 s. Its `order_ts` is the first message's timestamp, so in a lagging drain it sorts before a question deadline that the batch beat. Bursts are one batch, so they get one decision and at most one reprompt ([ADR 0024](../decisions/0024-independent-runs-open-questions.md)).
- **Deadline vs settle**: the deadline rule below is unchanged. Settle (8 s) + LLM timeout (5 s) < grace (30 s), so a reply sent before the deadline is interpreted before its timer is due. An answer with `occurredAt` = its newest message.
- When the run leaves a wait, the same transaction marks that wait's timer `ignored`. The `wait_seq` check is the backstop if that fails.

**The deadline rule (one rule, same in the core and the DB):** a contact event counts for a wait if and only if its platform timestamp `occurred_at < deadline`.

| Part | How it enforces the rule |
|---|---|
| Timer row of a `reply` wait | `order_ts = deadline`, `due_at = deadline + grace`. Grace = 30 s by default: our guess for normal webhook latency, unverified; we measure `occurred_at` vs receive time and tune it. A reply sent before the deadline but delivered late gets 30 s to arrive before the timer is due |
| Drain | sorts by `order_ts`, so a reply with `occurred_at < deadline` applies before the timer when both are pending |
| `advance` | an `answer` with `occurredAt >= deadline` while the wait is still current (timer not applied yet) is handled as "timeout first". So the result does not depend on which row is applied first. The value is still a contact field (it passed the check), so a later question that asks it skips |
| Past the grace | a reply with `occurred_at < deadline` that arrives after the timer applied finds the wait gone. It is logged and counted (`late_reply_after_grace_total`). The phase-2 pre-expiry check reads the conversation once before the timeout ([ADR 0018](../decisions/0018-reconciliation.md)) |

- We trust Meta's timestamp, not our receive time: it comes from the platform, not from the client.
- Other waits: `delay` and `effect` timers use `due_at = deadline` (no contact event races them).
- No jitter. A viral minute creates ~10k timers with the same `due_at`; at ~5 ms per drain and 16 workers, they clear in ~3 s (estimate). The queue absorbs the herd.
- Precision: timers fire within seconds of `due_at` under normal load. Under overload they fire late, never early. Late timers are safe because of the deadline rule above.

## 6. Inbound correlation (routing)

`route` runs inside the engine transaction, after the conversation lock. Its rule for contact input: **taps route exactly; typed messages are collected until the contact pauses, then the interpreter assigns them to open questions; our checks accept or reject every value; text no question used may start a `message_received` automation** ([ADR 0024](../decisions/0024-independent-runs-open-questions.md)).

| Inbox kind | Routing |
|---|---|
| `comment` | Drop if `from.id` = account ID (own comment) or if it is our own public reply (`platform_ref` in outbox). Drop if reply-to-comment and trigger excludes replies. Match live automations; pick one ([ADR 0009](../decisions/0009-trigger-selection-and-reentry.md)). Other runs of the contact do not matter. Insert `run_claim` rows `ON CONFLICT DO NOTHING`; if new, insert the run (`active`, waiting on its private reply). If an intent trigger needs an LLM, set the row `enriching` instead (see below). |
| `message` | Update `contact.window_expires_at = max(old, occurred_at + 24h)`. Opt-out command: only if the tenant turned it on, only on an exact whole-message match (default list `STOP`, `UNSUBSCRIBE`), and only if no open question has that word as a `choice` option. Deliver `window_opened` to each run whose first `private_reply` is still `pending` (bypass). **Swipe-reply** (`reply_to` = a `platform_ref` in our outbox; IG support unverified, sandbox test): exact, like a tap, to that run's open question. Else: keep the row uninterpreted and move the settle timer (§5). |
| `settle` | If a DM of ours to this contact is `sending` or `ambiguous`, or `pending` and not a backlog private reply, or an LLM call is in flight: re-arm +2 s (max 60 s from the first message). So a question whose prompt is in flight is open before we read the batch. Else take all uninterpreted messages as one batch and call the interpreter (below). Re-check first: a message earlier in the same drain may have moved this row's `due_at` later. Apply the settle row only if its `due_at` is still `<= now`; else leave it `pending`. |
| `interpreted` | LLM result. Ignored unless `meta.key = contact.interpret_key`. Clear the marker, then apply the proposals (below). `failed`, over budget, or `interpret_deadline` passed: apply the rules adapter to the same batch. |
| `reaction` | Window only: update `window_expires_at`. Never wakes a run. |
| `edit` | Ignored and logged. Accepted values are not changed after acceptance. |
| `postback` | Payload holds a signed token `{run_id, step_id, wait_seq}`. Check signature and that the sender is the run's contact. Its run waits on that question: deliver `answer` (the option `value`, also saved as a contact field). The run is still in the effect wait of the DM that carried the button: hold the row (`due_at += 2 s`, max 5). Else (old button): log and ignore. Also extends the window. |
| `echo` | Echoes are evidence, never owners ([ADR 0011](../decisions/0011-per-effect-delivery-semantics.md)). v1 matches by exact ID only ([06 §3](./06-reliability-concurrency.md#3-idempotency-and-ambiguous-outcomes-per-effect-kind)). (1) Find our effect for this contact from the last 24 h, any state: echo `mid` = `platform_ref`, or echo `metadata` = `effect_key` ([Messenger echoes](https://developers.facebook.com/docs/messenger-platform/reference/webhook-events/message-echoes); IG unverified). (2) Found and `ambiguous`: `UPDATE ... SET state='sent', platform_ref=mid WHERE state='ambiguous'`, and feed `effect_result ok` to `advance`. Found in any other state: write `echo_mid`, log only (the sender owns `sending`; terminal rows stay). (3) Not found, but a DM of ours to this contact has unknown delivery (`sending`, `ambiguous`, or `expired` from `ambiguous` in the last 10 min): hold the echo row (`due_at += 60 s`, max 2 holds), then match again; the sender has usually recorded `platform_ref` by then. Still not found: log `echo_unresolved`, no takeover. (4) Not found and nothing of ours in flight: someone else wrote (a human in the IG app, another tool, or the tenant's own Blotato API send) -> human takeover: `control cancel (human_takeover)` to **every** active run of the contact ([08 E29](./08-edge-cases.md)). |
| `timer`, `effect_result`, `control`, `signal` | Load run by `run_id`. Deliver. Stale guard in `advance` decides. |
| `deleted` | Purge stored text for that `mid`. |

**Interpreting a settled batch.** The batch is all uninterpreted typed messages of the conversation. The open questions are the contact's runs in a `reply` wait.

```mermaid
flowchart LR
  B[settled batch] --> F{"LLM flag on and not<br/>(1 open question and rules find it)?"}
  F -->|no| R[rules adapter<br/>pure, in this tx]
  F -->|yes| L[llm_call effect<br/>set contact.interpret_key]
  L -->|interpreted event| C
  L -->|failed, budget, 5 s timeout| R
  R --> C[our check per value]
  C -->|accepted| A[save contact field,<br/>answer every open question<br/>for that field]
  C -->|none accepted| P[reprompt the newest<br/>open question, once]
  A --> T[unused text -> message_received triggers]
  P --> T
```

| Step | Rule |
|---|---|
| Rules adapter | Each open question extracts its field from the batch: an email anywhere (`email`), a whole-word or exact option match (`choice`), a number in range (`number`). Two questions want the same kind of value: the newest question (`wait_since`) wins. A `free_text` question takes the batch only if no other question took anything, and only the newest `free_text` question |
| LLM adapter (v1.1) | Input: open questions (`question_id`, field, check type, options) and the batch. Output: strict JSON `[{question_id, value, from_message_ids}]`. Unknown IDs and values that fail the check are dropped. The call runs in the account's `llm` lane with a daily budget ([ADR 0013](../decisions/0013-per-account-send-lanes.md)). The model sees only the batch and the open questions, never contact fields, and its text never goes into a DM ([ADR 0024](../decisions/0024-independent-runs-open-questions.md)) |
| Accept | Save the value as a contact field. Deliver `answer` to every open question that asks that field (two runs asking `email` both get it). Set `used_by` on the source messages |
| Reprompt | Nothing accepted: deliver `reprompt` to the newest open question only, and only if the batch has a message sent after the prompt was delivered. Compare platform timestamps on both sides (the prompt's Meta send time vs the message's Meta timestamp), never our clock against Meta's: with clock skew, a real refusal would get no reprompt. `reprompt.max` per question; past it the question takes `invalid` |
| Triggers | All batch rows get `interpreted_at`. Rows no question used are matched against `message_received` triggers; a match sets `used_by = 'trigger:<run_id>'` |

Rules interpretation is pure and runs in the transaction. The LLM result is a stored `interpreted` inbox row, so a replay of the drain never calls the model again ([ADR 0024](../decisions/0024-independent-runs-open-questions.md)).

Trigger enrichment (phase 2; the intent LLM trigger, [README §10](../../README.md#10-extensibility)): the comment row gets `state = 'enriching'` and a `classify` effect owned by the row. It is an ordering barrier: the claim skips conversations that have an `enriching` row (`NOT EXISTS` on a partial index `WHERE state = 'enriching'`), so a DM of that contact waits behind it and no worker spins on it. The classify result is applied first in the next drain, then routing runs. Deadline 3 s: no result -> no match.

Correlation: taps and swipe-replies carry their own ID (EIP [Correlation Identifier](https://www.enterpriseintegrationpatterns.com/patterns/messaging/CorrelationIdentifier.html)): exact. Typed text has only the conversation key `(channel_account_id, platform_user_id)`; the settle batch (an EIP [Aggregator](https://www.enterpriseintegrationpatterns.com/patterns/messaging/Aggregator.html) with a timeout) and the interpreter map it to open questions. With one open question, which is the common case, the result is the same as "the DM goes to the run that asked".

## 7. Per-run serialization

- All wake events for a conversation are applied under the `contact` row lock. So two events for one run never run `advance` at the same time. This gives a total order of events per conversation (linearizable per contact). There is no order across contacts; features that need it (a global pool, a per-post cap) use a row constraint, not a lock ([ADR 0017](../decisions/0017-local-effects-in-transaction.md)).
- Within one drain, events apply in `order_ts` order (platform timestamp, or deadline for timers). The deadline rule (§5) makes the reply-vs-timeout result the same in any order.
- Across drains, order is best-effort. `route` and `advance` must accept any order. They do so with the stale guard (`wait_seq`) and the settle batch, which waits for in-flight DMs.
- One drain can change several runs of one contact (one email answers two questions). They commit together, under the one contact lock.
- Lock hold time: one drain is ~5 ms (estimate). No network I/O under the lock.
- Lock order, everywhere: `contact` -> `inbox` rows -> `outbox` rows -> `send_lane` -> `account_volume`. The engine never touches `send_lane`; it upserts `account_volume` as its last statement. The sender locks a lane at T-lease and commits, then its T-claim takes outbox rows with `SKIP LOCKED`, so it never waits on a row that an engine holds; T-record locks one outbox row and nothing else. Ingest inserts `contact` with `ON CONFLICT DO NOTHING`, which does not wait on an engine's row lock on an existing contact ([06 §4](./06-reliability-concurrency.md)).

## 8. Effect execution

| Effect class | Where | When | Result path |
|---|---|---|---|
| Local (`set_contact_field`, `claim_pool_item`, timer) | engine | inside the engine transaction ([ADR 0017](../decisions/0017-local-effects-in-transaction.md)) | fed back to `advance` in the same call |
| Remote, critical (`private_reply`, `send_dm`, `http_request` critical, `check_follower`) | sender | after commit, when the lane has tokens | `effect_result` inbox row; run waits for it |
| Remote, best-effort (`public_reply`, notify) | sender | same | result is logged; run does not wait |

Why the run waits for critical effects: it gives a strict order of DMs inside a run and a clear place to branch on failure. Across runs, the sender keeps at most one DM per contact in flight (I2, [06 §3](./06-reliability-concurrency.md#3-idempotency-and-ambiguous-outcomes-per-effect-kind)). Cost: one extra transaction per send. ([ADR 0010](../decisions/0010-transactional-outbox-awaited-effects.md))

Delivery semantics, retries, and ambiguous outcomes per effect kind: [06-reliability-concurrency.md](./06-reliability-concurrency.md).

## 9. Trace: the "pricing" example

Setup: automation A1 (live version v3, [definition](./04-data-model.md#6-automation-definition-json)), IG account `ca1`. Jane (`U1`) comments "Pricing?" (comment `C1`) on post `P1`. She has no other run (other runs would not change T1). Notation: `ws` = `wait_seq`; `es` = `effect_seq`; effect key = `hash(R1, es, step_id, visit)`, written `hash(R1, es)` below for short. Only remote effects take an `es`; local effects (`set_contact_field`) run in the transaction and need no key.

| # | Who | Trigger | DB writes (one transaction) | Calls |
|---|---|---|---|---|
| T0 | ingest | webhook POST | INSERT `webhook_delivery`; INSERT `inbound_dedupe ('comment:C1')`; upsert `contact` U1 (`ON CONFLICT DO NOTHING`); INSERT `inbox` #1 (`comment`, due now) | 200 to Meta |
| T1 | engine | inbox #1 | claim conversation U1 (lock `contact`); match A1 (keyword "pricing", word mode, normalized); INSERT `run_claim` (`trigger:ca1:C1`, `A1:U1:P1`); INSERT `run` R1 `active` (step `ask_email`); `advance` -> E1 `private_reply` (es 1, `first_message`), wait `effect` ws 1; INSERT `outbox` E1 (`expires_at = min(C1.created + 7d - 1h, C1.created + max_reply_delay)`); INSERT timer (ws 1, due `expires_at`); INSERT `run_log` x3; inbox #1 `done` | - |
| T2 | sender | lane `ca1/private_reply` ready | lease lane, pre-debit tokens; UPDATE E1 `sending`, `claim_id` c1, attempt 1, lease 60 s | - |
| - | sender | - | - | `POST /<IG_ID>/messages {recipient:{comment_id:C1}}` -> `recipient_id U1`, `message_id M1` |
| T3 | sender | response | UPDATE E1 `sent`, `platform_ref M1` (fenced on `claim_id` c1); INSERT `inbox` #2 (`effect_result`, R1, ws 1). Lane tokens were pre-debited at lease | - |
| T4 | engine | inbox #2 | lock U1; `advance`: E1 ok -> step `ack` emits E2 `public_reply` (es 2, best-effort, `expires_at` +2 h, variant picked by `hash(R1, ack)`) -> step `wait_email`: `email` not on file, so open question: wait `reply` ws 2, `wait_field = email`, deadline +72 h; INSERT `outbox` E2; INSERT timer (ws 2, `order_ts` +72 h, due +72 h + 30 s grace); mark timer ws 1 `ignored`; UPDATE R1; log | - |
| T5 | sender | lane `ca1/public_reply` | claim E2, then record `sent`; INSERT `inbox` #3 (`effect_result`, logged only) | `POST /C1/replies "Check your DMs!"` |
| T6 | ingest | Jane DMs "jane@x.com" (`mid M2`) | INSERT `inbound_dedupe ('message:M2')`; INSERT `inbox` #4 | 200 |
| T7 | engine | inbox #4 | lock U1; UPDATE contact `window_expires_at = M2.ts + 24h`; `route`: plain text, no run in a bypass case -> #4 stays uninterpreted; INSERT `inbox` #5 (`settle`, `order_ts` M2.ts, due M2.ts + 8 s); #4 `done`; last: `account_volume.received +1` | - |
| T7b | engine | inbox #5 (8 s later) | lock U1; no DM in flight; batch = [M2]; one open question (R1 ws 2, `email`) and the rules adapter finds `jane@x.com` -> no LLM (fast path); check `email` ok -> UPDATE `contact.fields_enc`; M2 `interpreted_at`, `used_by = R1:2`; deliver `answer` to R1; `advance`: `captured` -> `send_link`: window open -> E3 `send_dm` (es 3), wait `effect` ws 3; INSERT `outbox` E3 (`expires_at = window_expires_at`); INSERT timer (ws 3); mark timer ws 2 `ignored`; UPDATE R1; log | - |
| T8 | sender | lane `ca1/send_dm` | claim E3 (no other DM to U1 in flight), record `sent M3`; INSERT `inbox` #6 (`effect_result`, ws 3) | `POST /<IG_ID>/messages {recipient:{id:U1}}` with URL button |
| T9 | engine | inbox #6 | lock U1; `advance` -> `end` -> R1 `completed`, `ended_at`; mark timer ws 3 `ignored`; log | - |

About 13 short transactions and 3 Meta calls. The link goes out ~8 s after her email (the settle window). Every row written in T1-T9 has `channel_account_id = ca1` (I4). Keys: E1 = `hash(R1, 1)`, E2 = `hash(R1, 2)`, E3 = `hash(R1, 3)`.

Other paths:
- **Invalid reply** ("hi" in T6): the batch [hi] has no email -> `reprompt` to R1 (newest open question) -> R#1 `send_dm` (es 3), wait `effect` ws 3. After its result: wait `reply` ws 4, new timer at the **same** +72 h. A second invalid batch: reprompt R#2 (es 4), ws 5, then reply wait ws 6. Then the email: E3 link (es 5), ws 7. Distinct keys, so `ON CONFLICT` never drops a reprompt (table test: 2 invalid batches -> 2 outbox rows, keys es 3 and 4). After `reprompt.max` (2) reprompts, the next invalid batch gives outcome `invalid` -> run `failed` (`invalid_input`).
- **Burst** ("hi", "my email is", "jane@x.com" within 2 s): each message moves the settle timer; it fires 8 s after the last one. One batch, the rules find the email: no reprompt, then the link.
- **Two answers in one message** (R1 asks `email`, R2 asks `size` with options S/M/L; Jane writes "jane@x.com, size M"): one batch; R1 takes the email, R2 takes `M`. Both runs move on in one transaction; their two DMs go out one after the other (sender rule).
- **Timeout**: the ws 2 timer fires at +72 h + 30 s grace. A reply with a Meta timestamp before +72 h still wins. Outcome `timeout` (unwired) -> run `expired`. Only R1 ends; other runs of Jane are not affected. (Phase 2: a pre-expiry check reads the conversation for a missed reply first, [ADR 0018](../decisions/0018-reconciliation.md).)
- **Private reply fails** (comment deleted, another app owns the conversation): E1 `failed` terminal -> outcome `failed` -> run `failed`. No public reply is posted, so we never say "Sent you a DM!" falsely. The run never delivered a message, so it releases its `start_key` claim.
- **Private reply expires** in a backlog: the ws 1 timer sets E1 `expired` from `pending` -> outcome `undeliverable` -> run `expired` (`reply_window_passed`); `start_key` claim released. If E1 was `ambiguous` at that time, it may have been delivered: run `expired` (`delivery_unknown`), no public reply, `start_key` kept. If the late sender then learns M1, it writes `platform_ref` and a run-log line "delivered after expiry" (§3).
- **Jane DMs while E1 waits in a backlog**: the DM opens the window; `route` delivers `window_opened` to R1. E1 is still `pending`: the engine cancels it and emits the same text as `send_dm` (es 2, `first_message`) at 100-300/s, wait `effect` ws 2. Her text waits for the settle batch; it is not an answer yet (the question is not open), so it may match a `message_received` trigger. If E1 was already `sending` or `ambiguous`, E1's result decides.
- **Jane comments "guide" on P2 (automation A2) while R1 waits for her email**: A2 starts R2 (independent run). If A2 also asks `email`, both questions are open; her one email answers both, and each run sends its own link. If she answered R1 before R2 asks, R2 skips the question (`skip_if_known`).
- **Jane comments again** on P1: claim `A1:U1:P1` exists in `run_claim` -> no new run; logged as `trigger_skipped (reentry)`.
- **Our echo arrives before T3** (echo of M1 while E1 is `sending`): no `platform_ref` yet, so no exact match; but E1 is `sending`, so the echo is held 60 s, not treated as a takeover. T3 records `sent`, `platform_ref M1`; the held echo then matches M1 and is logged. If the sender crashed instead, the sweeper sets E1 `ambiguous`; for a private reply the retry policy decides ([06 §3](./06-reliability-concurrency.md)).
