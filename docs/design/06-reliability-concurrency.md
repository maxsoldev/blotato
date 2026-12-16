# 06. Reliability and concurrency

The detail behind [README §8](../../README.md#8-reliability-and-concurrency): delivery semantics per effect, locks, the
races catalogue, retries, platform failures, reconciliation, DB failover, and how we verify it. Invariants I1-I6: [README §8](../../README.md#guarantees-the-system-keeps).

## 1. Delivery semantics, end to end

```mermaid
flowchart LR
  A[Meta webhook<br/>at-least-once, unordered] -->|verify, dedupe, commit, then 200| B[(inbox)]
  B -->|claim, advance, commit| C[(run + outbox)]
  C -->|claim, call, record| D[Meta API / customer URL]
  D -->|result| B
```

| Hop | Guarantee | Mechanism | Source |
|---|---|---|---|
| Meta -> ingest | at-least-once | Meta retries until 200 ([Meta research §1](../research/meta-platform-constraints.md)) | [Webhooks](https://developers.facebook.com/docs/graph-api/webhooks/getting-started) |
| ingest -> inbox | effectively once | commit before 200; `inbound_dedupe` PK on platform ID | EIP [Guaranteed Delivery](https://www.enterpriseintegrationpatterns.com/patterns/messaging/GuaranteedMessaging.html), [Idempotent Receiver](https://www.enterpriseintegrationpatterns.com/patterns/messaging/IdempotentReceiver.html) |
| missed by Meta -> inbox | recovered | reconciler polls with the same dedupe key ([ADR 0018](../decisions/0018-reconciliation.md)) | |
| inbox -> run state | exactly once in the DB | one transaction: apply event + mark inbox row done | [Idempotent Consumer](https://microservices.io/patterns/communication-style/idempotent-consumer.html) |
| run state -> effect intent | exactly once in the DB | effect written in the same transaction; `outbox.effect_key` UNIQUE | [Transactional Outbox](https://microservices.io/patterns/data/transactional-outbox.html) |
| effect intent -> platform | per effect kind (§3) | claim / call / record phases; fencing; ambiguous policy | [Brandur idempotency keys](https://brandur.org/idempotency-keys) |

Exactly-once delivery to the contact is impossible: Send API has no idempotency key ([Meta research §8](../research/meta-platform-constraints.md)), and "you cannot have exactly-once delivery" over an unreliable network ([Treat](https://bravenewgeek.com/you-cannot-have-exactly-once-delivery/)). The only gap is a call that Meta executed but whose response we lost. We choose, per effect, which way to fail. ([ADR 0011](../decisions/0011-per-effect-delivery-semantics.md))

## 2. The outbox

- `advance` never calls the network. It returns effects. The engine commits them with the run state (I5).
- A crash after commit: the sender finds the `pending` row. A crash before commit: nothing happened, the inbox row is claimed again.
- The outbox is also the queue of the sender. Same table, so there is no dual write ([Brandur job drain](https://brandur.org/job-drain)).

## 3. Idempotency and ambiguous outcomes, per effect kind

`effect_key = hash(run_id, effect_seq, step_id, visit)`; only remote effects take an `effect_seq`. Re-running the same decision starts from the same committed `effect_seq`, so it makes the same keys; `ON CONFLICT DO NOTHING` drops the copy. Two reprompts in one visit get two keys. Why `step_id` and `visit` are in the key: an async failover can roll a run back, and the run can then take another branch with a reused `effect_seq`. The other step gives a new key, so a customer receiver never drops a different payload as a duplicate ([AWS idempotent APIs](https://aws.amazon.com/builders-library/making-retries-safe-with-idempotent-APIs/)).

| Effect | Value of success | Cost of duplicate | Natural idempotency | On ambiguous outcome | Net semantics |
|---|---|---|---|---|---|
| `private_reply` | high (only way to reach the contact) | none: Meta rejects a 2nd reply to the same comment | **yes**: 1 per comment ([IG private replies](https://developers.facebook.com/docs/instagram-platform/private-replies)) | retry. Only the "already has a reply" error means sent (Meta code: [appendix A7](./appendix-a-meta-details.md#a7-private-reply-specifics); third-party report, sandbox test). Any other error goes through the normal classes (§8): throttle waits, token pauses, terminal fails. Still unknown at `expires_at` -> `expired` with `delivery_unknown` (§6): no public reply, `start_key` kept | at-least-once attempts, at-most-once delivery = effectively once |
| `public_reply` | low | visible spam under the post | no | `lookup`: read replies of the comment for ours; found -> `sent`; not found -> retry once; lookup fails -> give up. `expires_at` = comment + 2 h | at-most-once (leaning), best-effort |
| `send_dm` (link, reprompt) | high (the value delivery) | low (same link twice) | no | first check `echo_mid` on the row (an echo seen in any state, below): set -> `sent`, no call. Else the row waits 30 s as `ambiguous`; an echo in that time resolves it. Then the sender re-claims it and runs `lookup` in the conversation (Conversations API, 2 calls/s): a message from the account, inside the claim window, whose text equals the payload; found -> `sent` with its `mid`; else retry | at-least-once |
| `http_request` (CRM) | high | duplicate CRM row | via header `Idempotency-Key: <effect_key>` | retry | at-least-once + receiver dedupe |
| `llm_call` | medium | cost only | n/a (no side effect) | retry; for the interpreter, no retry past its 5 s deadline: rules fallback | at-least-once; result stored (run vars, or an `interpreted` inbox row), never re-asked |
| `check_follower` | medium | none (read) | read-only | retry | at-least-once |
| local effects | - | - | in the transaction | n/a | exactly once in the DB |

Ambiguous detection: the sender times out after sending bytes, or it crashes and the lease (`lease_until`) passes. A sweeper moves such rows to `ambiguous` with `not_before = now() + 30 s`. The sender then re-claims the row like a `pending` one (new `claim_id`, new lease) and runs the policy above in its call phase. So the policy always runs under a lease and the fence covers it.

**Echo correlation, v1: exact IDs only** (how an echo finds its outbox row; first match decides). No fuzzy matching on text: a wrong match would hide a human takeover.

| Step | Match | False positive |
|---|---|---|
| 1 | echo message ID = `platform_ref`, or echo `metadata` = `effect_key` (we send `effect_key` as metadata on every DM; IG support unverified, [appendix A3](./appendix-a-meta-details.md#a3-echoes-and-own-content-filters)) | none: exact |
| hold | no exact match, but a DM of ours to this contact has unknown delivery (`sending`, `ambiguous`, or `expired` from `ambiguous` in the last 10 min): hold the echo 60 s (max 2 holds) and match again. The sender records `platform_ref` in seconds, so a held echo of our own DM then matches tier 1. Still no match: `echo_unresolved`, logged, no takeover | a human who writes in the IG app while our DM is in flight: we miss one takeover. Rare; accepted |
| none | no row matches and nothing of ours is in flight | it is someone else: human takeover ([08 E29](./08-edge-cases.md)) |

A matched echo always writes `outbox.echo_mid` (any state; it is evidence, not a state change). It changes `state` only when the row is `ambiguous`.

**Sender rule: at most one DM in flight per contact (I2).** A contact can have many runs ([ADR 0024](../decisions/0024-independent-runs-open-questions.md)), so "one run, awaited effects" no longer gives this for free. T-claim takes a `private_reply` or `send_dm` row only if no other DM to the same contact is `sending` or `ambiguous` (`NOT EXISTS` on `outbox_contact`, and `DISTINCT ON (contact_id)` inside one claim batch). Two senders on two lanes can still race under READ COMMITTED; the partial unique index `outbox_one_dm_in_flight` stops the second, and its T-claim rolls back and retries without that row. `pending` rows do not block: a backlog private reply does not hold up another run's DM. Why: the echo hold and the `lookup` keep one candidate, and DMs reach the contact in claim order. Cost: a DM can wait behind an `ambiguous` one (~30 s plus a `lookup`).

Who may move an outbox row. Each transition has one owner and one fence; nothing else writes the row:

| From -> to | Owner | Fence | Writes `effect_result`? |
|---|---|---|---|
| `pending` -> `sending` | sender T-claim | `state IN ('pending','ambiguous')`, `SKIP LOCKED`; DM kinds: no other DM to the contact in flight (`outbox_one_dm_in_flight`) | - |
| `sending` -> `sent` / `failed` / `pending` (retry later) | sender T-record | `claim_id = $c AND state IN ('sending','ambiguous')` | yes, for terminal states |
| `sending` -> `ambiguous` | sweeper (housekeeper, every 30 s) | `state = 'sending' AND lease_until < now()` | - |
| `ambiguous` -> `sending` | sender T-claim (policy run) | as the first row | - |
| `ambiguous` -> `sent` | engine, on a matching echo | `state = 'ambiguous'` | fed to `advance` in the same tx |
| `pending` / `ambiguous` -> `expired` | engine, effect-wait deadline (§6) | row locked, `state IN ('pending','ambiguous')`; the old state is kept | fed to `advance` in the same tx: `expired` from `pending`, `expired_unknown` from `ambiguous` |
| `expired` (evidence only) | late sender T-record | `claim_id = $c AND state = 'expired'` | no: writes `platform_ref` and a run-log line "delivered after expiry"; state stays |
| `pending` -> `cancelled` | engine (bypass, run cancelled) | `state = 'pending'` | - (the run already moved on) |
| `pending` / `sending` -> `ambiguous` | async-promote runbook, once (§10) | `state IN ('pending','sending') AND (created_at or claimed_at) > last replicated commit - margin` | - |

An echo never touches a `sending` row, and the deadline timer never expires one. So the sender always records its own call.

## 4. Locks and keys

| Mechanism | Protects | Where |
|---|---|---|
| `contact` row `FOR UPDATE` | one drain at a time per conversation: all its runs, contact fields, open questions, settle timer | engine tx ([ADR 0007](../decisions/0007-conversation-serialization.md)) |
| `outbox_one_dm_in_flight` partial unique index | I2: at most one DM per contact `sending`/`ambiguous`, also when two lanes claim at once | sender T-claim |
| `inbox_one_settle` partial unique index | one pending settle timer per conversation | engine |
| `contact.interpret_key` | a late or duplicate LLM result applies at most once | engine (`route`) |
| `run_claim` primary key (trigger claim, `start_key` claim) | I3; re-entry rule | DB |
| `inbound_dedupe` PK | duplicate webhooks, webhook vs poll | ingest, reconciler |
| `outbox.effect_key` UNIQUE | duplicate effect intents | engine |
| `outbox.claim_id` fencing (random UUID per claim) | stale sender overwriting a newer claim, also after an async failover | sender |
| `send_lane` lease + `FOR UPDATE SKIP LOCKED`; tokens pre-debited at lease; `lease_epoch` fencing on release; takeover only after `lease_until + 5 s` | one writer of lane state; a paused sender can spend only tokens already debited, so no 2x rate | sender |
| `pool_item` `SKIP LOCKED` + `UNIQUE (pool_id, claimed_by_contact)` | one unique item per contact, no double issue | engine local effect ([ADR 0017](../decisions/0017-local-effects-in-transaction.md)) |
| `inbox` `UPDATE ... WHERE state='pending'`, row count 1 | a stale snapshot applying a row twice | engine ([05 §3](./05-execution-model.md#3-unit-of-work)) |
| `wait_seq` | stale timers and stale effect results | `advance` |

Lock order (all roles): `contact` -> `inbox` rows -> `outbox` rows -> `send_lane` -> `account_volume`. The engine claims a conversation by locking its contact (`SKIP LOCKED`), updates its inbox rows, inserts or cancels outbox rows, and as its last statement adds to `account_volume`. **The engine never touches `send_lane`**: senders find ready lanes from the outbox index ([05 §3](./05-execution-model.md#3-unit-of-work)). T-lease locks one lane (`SKIP LOCKED`), then `account_volume`, and commits. T-claim, in a new transaction, takes outbox rows with `SKIP LOCKED`, so it never waits on them. T-record locks one outbox row and inserts one inbox row; it never touches the lane. Release writes the lane, then `account_volume`. Ingest and the reconciler write through one `InboxWriter`: dedupe, then contact (`ON CONFLICT DO NOTHING`), then inbox, with the events of one delivery sorted by `(channel_account_id, platform_user_id)` so that two deliveries never insert the same new contacts in opposite order. The engine never inserts contacts, so it never waits on another transaction's uncommitted insert. Every role takes locks in the same order, so there is no cycle. If a deadlock still happens (a bug in order), Postgres aborts one side; the inbox row is retried; `deadlocks` in `pg_stat_database` is alerted on.

We use row locks, not advisory locks: the lock target (`contact`) is a real row we read anyway, it is visible in `pg_locks` by table, and there is no hash collision ([Postgres explicit locking](https://www.postgresql.org/docs/current/explicit-locking.html)).

## 5. Races catalogue

| # | Race | Resolution |
|---|---|---|
| R1 | Two workers want two events of one conversation | The claim locks the contact with `SKIP LOCKED`: the second worker takes another conversation. No convoy, no rollback loop ([05 §3](./05-execution-model.md#3-unit-of-work)) |
| R2 | Reply sent just before the deadline, delivered after it | Deadline rule: a reply counts if `occurred_at < deadline`. The timer is due at `deadline + 30 s` grace; `advance` treats a post-deadline message as "timeout first". Same result in any apply order ([05 §5](./05-execution-model.md#5-timers)) |
| R3 | Contact replies before our prompt's result is recorded | Typed text waits for the settle batch, and the batch waits while a DM to the contact is in flight, so the question is open when it is read. A tap before its question is open is held 2 s (max 5) ([05 §6](./05-execution-model.md#6-inbound-correlation-routing)) |
| R4 | Same comment delivered twice at once | `inbound_dedupe` PK: one insert wins; also the `run_claim` trigger key |
| R5 | Webhook and reconciler poll see the same comment | Same dedupe key `comment:<id>` |
| R6 | Two comments by one contact on two posts, two automations, at once | Contact lock serializes; each starts its own run (independent runs, [ADR 0024](../decisions/0024-independent-runs-open-questions.md)). Their private replies go out one at a time (I2) |
| R7 | Sender paused (GC) past its lease; another sender retries | Fencing on `claim_id`: the old record update matches 0 rows. Ambiguous policy covers the double call. |
| R8 | Timer fires while the run waits on an effect | `wait_seq` mismatch -> no-op |
| R9 | Publish v4 while a trigger is being processed | The run pins whichever version the engine read; both are valid |
| R10 | Archive "stop now" while a trigger is processed (5 s cache) | The cancel sweep runs twice: at once and after the cache TTL |
| R11 | Two runs claim the last coupon | `SKIP LOCKED` gives each a different row or none -> `empty` outcome |
| R12 | Our own DM echo arrives before `platform_ref` is recorded (or after a sender crash) | Our DM is in flight, so an unmatched echo is held 60 s, never a takeover. After T-record it matches `platform_ref` exactly and only logs. After a crash the row is `ambiguous`; the `lookup` resolves it ([05 §6](./05-execution-model.md#6-inbound-correlation-routing), §3) |
| R13 | Token refresh during a send | Sender reads the token per call; the old token stays valid until it expires |
| R14 | DB failover during an engine transaction | Transaction aborts; inbox row is claimed again; idempotent |
| R15 | Contact comments on two posts while her first private reply waits in a backlog | Two runs, two private replies in the FIFO. A DM from her bypasses both (`window_opened` to each run); the two DMs go out one at a time (I2) |
| R16 | Effect-wait deadline fires while a sender holds the row | Timer sees `sending`, re-arms at `max(lease_until, now()) + 30 s`; the sender's result or the sweep decides. No fire loop after a sender crash |
| R17 | Bypass cancel races a T-claim on the same private reply | Both are fenced on `state`. If the engine's `WHERE state='pending'` wins, the claim skips the row and the DM goes out as `send_dm`. If T-claim wins, the cancel matches 0 rows and the private reply's result decides; her text waits for the settle batch as usual. The contact gets one first message either way |
| R18 | Echo and T-record for one effect | The echo changes state only on `ambiguous` rows (it may write `echo_mid` on any row); T-record writes only its own claim. At most one commits a result |
| R19 | Worker B's claim snapshot is older than worker A's drain commit | The claim returns only the conversation key; the work is read by a new statement; `UPDATE ... WHERE state='pending'` with a row-count check ([05 §3](./05-execution-model.md#3-unit-of-work)) |
| R20 | Two engines see the first event of a new contact | Ingest already inserted the contact; engines only lock it. No insert under a held lock, so no deadlock |
| R21 | Lane leaseholder paused 90 s; a new leaseholder takes over (split-brain) | Pre-debit: each holder spends only tokens it debited in Postgres; monotonic lease check before each call; takeover only after `lease_until + 5 s`. Worst overlap = k debited tokens, inside the headroom under Meta's limit ([ADR 0013](../decisions/0013-per-account-send-lanes.md)) |
| R22 | Async failover loses some commits; a fence value repeats | `claim_id` is a random UUID, so it cannot repeat. `effect_key` includes `step_id` and `visit`. The promote runbook marks recent non-terminal outbox rows `ambiguous` (§10) |
| R23 | Two senders on two lanes (`private_reply`, `send_dm`) claim DMs to one contact at once | `outbox_one_dm_in_flight` unique index: the second claim fails and retries without that row (I2) |
| R24 | A new message arrives while the LLM interpret call is in flight | It stays uninterpreted and moves the settle timer; the settle waits for the marker to clear, then reads the next batch. A late result whose key is not `contact.interpret_key` is ignored |
| R25 | Settle fires just after a question's deadline | The settle row sorts by its first message's `order_ts`; the deadline rule decides (`occurredAt < deadline`). Settle 8 s + LLM 5 s < grace 30 s |

## 6. Retries, backoff, jitter

- One retry point: the sender. Gateways and adapters do not retry. Retrying at many layers multiplies load ([AWS timeouts and retries](https://aws.amazon.com/builders-library/timeouts-retries-and-backoff-with-jitter/)).
- Backoff: exponential, full jitter, base 2 s, cap 5 min ([AWS backoff and jitter](https://aws.amazon.com/blogs/architecture/exponential-backoff-and-jitter/)). Stop at 5 attempts or at `expires_at`, whichever is first.
- Retry budget (phase 2): per lane, retries at most 10% of the lane's recent calls, kept by the leaseholder ([SRE Handling Overload](https://sre.google/sre-book/handling-overload/), [Brooker](https://brooker.co.za/blog/2022/02/28/retries.html)). v1 has the 5-attempt cap, backoff, and breakers; add the budget when retry storms show in metrics.
- Throttle errors are not effect failures. They pause the whole lane (§8).
- Deadlines: every effect has `expires_at` (private reply: `min(comment + 7 d - 1 h, comment + max_reply_delay)`; public reply: comment + 2 h; DM: `window_expires_at`, read again from `contact` at claim time because a later message can extend it; Live: broadcast end; `http_request`, `check_follower`, `llm_call`: created + 1 h, step config can override). A stale effect is `expired`, not sent late (EIP [Message Expiration](https://www.enterpriseintegrationpatterns.com/patterns/messaging/MessageExpiration.html)).

**Deadline enforcement (the one place for this rule; other docs link here).** Three enforcers, one rule:
1. The sender checks `expires_at` before each call and does not call after it.
2. The effect wait's `deadline` timer (at `expires_at`) ends the wait even when no sender reads the lane (paused, breaker open). The engine locks the outbox row and reads its state: `pending` -> `expired`, `advance` takes `undeliverable`; `ambiguous` -> `expired`, `advance` gets `expired_unknown` (maybe delivered: run `expired (delivery_unknown)`, no public reply, `start_key` kept, a coupon in the payload is `quarantined`, [ADR 0017](../decisions/0017-local-effects-in-transaction.md)); `sending` -> re-arm at `max(lease_until, now()) + 30 s`; terminal -> nothing (that transition wrote its own `effect_result`). For `send_dm`, if `contact.window_expires_at` moved later, re-arm at the new value.
3. Best-effort effects (`public_reply`) have no wait and no deadline timer, so enforcer 2 never sees them. The sender's sweep sets every non-critical row that is `pending` or `ambiguous` past `expires_at` to `expired`. Without it, a public reply stuck in a paused lane stays `pending` forever.

## 7. Dead rows (dead-letter channel)

| Where | Becomes dead when | Then |
|---|---|---|
| `webhook_delivery` | signature fails or body cannot parse | `status='invalid'`; never retried (EIP [Invalid Message Channel](https://www.enterpriseintegrationpatterns.com/patterns/messaging/InvalidMessageChannel.html)); alert on rate |
| `inbox` | the drain rolls back 5 times on this row (a bug, a poison payload). `attempts` is counted in a separate transaction after each rollback, with backoff ([05 §3](./05-execution-model.md#3-unit-of-work)) | `state='dead'`; the conversation continues with the next rows; alert |
| `outbox` | 5 attempts used, or terminal error | `state='dead'`/`failed`; `effect_result` terminal goes to the run; run branches or fails |

Operators replay dead rows with a tool that sets `state='pending'` (after a fix). Replay is safe: all consumers are idempotent (EIP [Dead Letter Channel](https://www.enterpriseintegrationpatterns.com/patterns/messaging/DeadLetterChannel.html)).

## 8. Platform failure handling

Error classes. The adapter maps platform codes to classes with an **error map in config** (a versioned file per channel, hot-reloaded), not in code. On-call can reclassify a new code without a deploy. The engine and the sender see only the class. Meta codes per class: [appendix A2](./appendix-a-meta-details.md#a2-error-class-map).

| Class | Example | Action |
|---|---|---|
| throttle | rate-limit codes | pause the lane until the platform's "retry after" (or 60 s); keep effects `pending` |
| retryable | 5xx, connect error, timeout before the request is sent | backoff + budget; counts for the breaker |
| ambiguous | timeout after the request is sent | §3 policy |
| token | token expired or revoked | channel account `needs_reconnect`; all its lanes paused; tenant notified; effects stay `pending` until `expires_at` |
| account config | permission missing | same as token |
| terminal-effect | outside the messaging window; another app controls the conversation | outcome `undeliverable`; for the second, run `failed` and a config error to the tenant |
| terminal-contact | contact blocked us or is unavailable | run `failed` (`contact_unavailable`) |
| terminal-contact + slow lane | "bothersome or abusive" signal | stop this contact; halve the lane rate for 1 h; alert |
| **unclassified** | any code not in the map | default policy below |

**Unclassified (unknown code) default:** handle it as `retryable` (backoff, max 5 attempts, stop at `expires_at`), count it for the breaker, log the full Meta error body, and count `unclassified_errors_total{channel, kind, code}` (codes are a bounded set). A new code opens a ticket. Why this default: a wrong "terminal" kills runs for good on a transient change; a wrong "retryable" costs at most 5 calls per effect, and the breaker and deadline bound it. Exception: for `send_dm`, an error after the request was sent with no body is `ambiguous`, as before.

- **Circuit breaker per lane**: opens after 5 retryable or unclassified failures in 30 s; half-open probe after 30 s, doubling to 10 min, each delay multiplied by a random 0.5-1.5 so that 1,000 breakers that opened in one minute do not probe in sync ([Release It!](https://pragprog.com/titles/mnee2/release-it-second-edition/), [AWS backoff and jitter](https://aws.amazon.com/blogs/architecture/exponential-backoff-and-jitter/)). While open, effects wait in the outbox. Ingest and engine keep working (bulkheads).
- **Platform breaker, v1 = operator hold**: one `platform_breaker` row per `(channel, rate_class)`, `open` or `closed`. On-call opens it (the "platform degraded" hold) when the alert "> 20% of busy lanes have open breakers" pages, or on an app-level error class (app restricted or app rate limit; exact Meta codes unverified). While open, no sender leases those lanes. Every tenant sees one status ("Meta is limiting sending for our app; your automations are paused, not lost"), in the UI, the API and MCP. On-call closes it after a manual probe. The lane breakers and buckets still pace each lane, and `expires_at` drops stale work, so the backlog cannot flood Meta.
- **Phase 2**: open the platform breaker automatically on the 20% rule, and reopen it in 10 ramp steps (one per minute, by `hash(channel_account_id) mod 10`, stop if the platform's app-usage header passes 80%, [appendix A2](./appendix-a-meta-details.md#a2-error-class-map)). Add when a human hold proves too slow in a real Meta incident (cost today: 5-10 min more of errors). Inside each lane, effects to contacts who already engaged go first (higher outbox `priority`), then private replies FIFO with their deadlines.
- Runs keep their state during any outage; deadlines decide what is still worth sending when Meta returns.
- Token revoked: runs are not failed at once. They wait. If the tenant reconnects in time, sending resumes. Else the `deadline` timer of each effect wait fires (the engine needs no token and no lane), the effect is `expired`, and the run ends `failed` (`token_revoked`).

## 9. Reconciliation

Webhooks can be late, dropped after Meta's retries end, or disabled after a long failure (Meta windows: [appendix A1](./appendix-a-meta-details.md#a1-webhooks)). Blotato also reports posts whose comment webhooks Meta never delivers ([GUIDE](https://help.blotato.com/web-app-features/dm-automations)). The reconciler ([ADR 0018](../decisions/0018-reconciliation.md)):
Every reconciler write goes through the same `InboxWriter` as ingest: dedupe + contact upsert + inbox row in one transaction. So a polled comment from a new commenter has its contact row and can be claimed.

1. **Comment poll**: for posts with live automations and recent activity, read recent comments every 5 min (backing off for quiet posts). Insert with the same dedupe key. Runs started from polled comments are normal runs.
2. **Subscription health**: once an hour per account, check the app subscription; re-subscribe and alert if it is missing.
3. **Pre-expiry check** (phase 2): before a `reply` wait times out, read the last messages of that conversation once; insert any missed message as an inbox row with its real `mid`.
4. **Ambiguous effects**: the `lookup` calls in §3.
5. **Stuck work**: alert on pending inbox rows older than 5 min, pending inbox rows with no matching contact (must be 0), `sending` rows past lease, lanes with due rows and no lease for 2 min.
6. **Failover catch-up**: after a DB failover or an ingest outage, for each account, read conversations updated in the outage window (Conversations API) and insert missed messages with their real `mid`. Comment poll covers comments. This replaces the ingest spool ([ADR 0006](../decisions/0006-webhook-ingest.md)).

## 10. Database failover

Two failover types, with different replication:

| Type | Replication | RPO | RTO (estimate) | Decided by |
|---|---|---|---|---|
| In-region (AZ or instance loss) | synchronous standby in another AZ | 0 | 60-120 s ([RDS failover](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/Concepts.MultiAZ.Failover.html)) | managed service, automatic |
| Region DR (phase 2) | asynchronous replica in the DR region | seconds (replica lag) | 30 min target | incident commander, manual ([ADR 0020](../decisions/0020-region-and-sharding-path.md)) |

Setup: managed Postgres, primary + synchronous standby in another AZ ([ADR 0020](../decisions/0020-region-and-sharding-path.md)).

| Role | During failover | After |
|---|---|---|
| Ingest | Connect timeout 1 s, statement timeout 1.5 s (inside Meta's 5 s). On timeout or error -> 503; we never ack what we did not commit. A slow DB is handled the same way: the budget is time, not "down". Meta retries ([Meta research §1](../research/meta-platform-constraints.md)). | Retried deliveries dedupe. Deliveries Meta gave up on are recovered by the comment poll and the failover catch-up (§9) |
| Engine | Transaction aborts; worker reconnects with backoff | Inbox rows are claimed again |
| Sender | Calls done but not recorded -> lease expires | Ambiguous policy (§3) |
| API | 503 with `Retry-After` | - |

- RPO is 0 with a synchronous standby. Committed decisions survive.

**Async promote runbook (region DR, phase 2: ships with the warm standby region).** The last seconds of commits can be lost: acked webhooks, `sent` transitions, claims. Steps, in this order:

1. **Fence the old region.** We cannot stop workers in a region we cannot reach, so the old region must stop itself. Every sender may call Meta only while (a) it holds a lane lease it renewed in its own DB in the last 10 s (monotonic check, [05 §3](./05-execution-model.md#3-unit-of-work)), and (b) the global `active_region` flag, read at most 30 s ago, names its region. If either check fails, it stops sending (fail closed). The runbook flips `active_region` first, then waits 60 s. The old primary is never reopened for writes: it is rebuilt as a replica of the new primary. Failback is a planned event.
2. **Promote** the async replica. Record `T_lost` = last replicated commit time.
3. **Mark ambiguous, once**: every outbox row in `pending` or `sending` that was created or claimed after `T_lost - 30 s` becomes `ambiguous`. So each kind runs its own policy (§3) instead of a blind resend: private replies dedupe at Meta, public replies and DMs are looked up first, webhooks carry the same `Idempotency-Key`. Stale timers are dropped by `wait_seq`.
4. **Catch up inputs** before lanes open: comment poll and Conversations API for `[T_lost - margin, now]`, inserted with the same dedupe keys (§9).
5. **Open lanes**: on-call closes the platform hold (§8), one call type at a time. Move the webhook DNS; re-subscribe accounts whose subscription Meta disabled. (DNS TTL 60 s; how fast Meta's resolvers follow is unverified.)

Public replies need step 3 most: without it they are resent blindly, and a duplicate public reply is visible spam.

## 11. Verification: invariants, simulation, drills

The four invariants that matter most, each with a production check and a pre-production check:

| Invariant | Production check (continuous) | Before production |
|---|---|---|
| No lost acked event | every `inbox` row reaches `done`/`ignored`/`dead`: alert on `pending` older than 5 min; `comments_recovered_by_poll`; daily sample audit of the Conversations API vs `inbound_dedupe` | crash between commit and 200; dropped webhooks; failover drill |
| Every active run has exactly one pending deadline (liveness) | SQL every 5 min: active runs with no pending `inbox` timer row for `(run_id, wait_seq)` -> alert; the housekeeper re-arms it. One table to read: v1 keeps all timers in the inbox | invariant query after every simulated step |
| No send after `expires_at` | `count(*) FROM outbox WHERE state='sent' AND call_started_at > expires_at` = 0 | fake clock that jumps over a deadline during a lane pause |
| No duplicate beyond policy (one private reply per comment, one code per contact) | `duplicate_send_detected_total` (two echoes for one effect); Meta "already replied" count; `pool_item` constraint | crash after Meta accepts; duplicated and reordered echoes |

**Simulation harness (v1, small).** Not full deterministic simulation: a fake DB would hide the Postgres lock bugs we care about.
- All roles in one test process against a **real Postgres**, with N concurrent workers.
- A fake clock passed into every query as `$now`. App SQL must not call `now()`; a lint enforces it.
- A seeded fake Meta: drop, duplicate, reorder, delay, 429, accept-then-timeout, unknown error codes, Meta's limits and latency profile.
- Crash injection at named points: before commit, after commit before 200, after call before T-record, after lease before claim.
- The four invariant queries after every step. 50 seeds per PR, 5,000 nightly. A failing seed prints its fault schedule.
- It would have caught: the late-reply-vs-timer bug, the chatty-contact reorder, the new-contact deadlock, and the echo-while-`sending` gap. It does not catch fence reuse after an async failover: that needs the drill below.
- The same fake gateway, with replayed webhook traces, is the load test for a viral spike (no Meta calls).

**Drills (game days, each quarter, on a production-like stack with our own test accounts):**

| Drill | Break | Seed | Measure | The drill fails if |
|---|---|---|---|---|
| In-region failover | force a DB failover under synthetic load | 1,000 comments, 500 DMs with known IDs | RTO; events lost then recovered; recovery time | any seeded event not recovered; any duplicate private reply; RTO > 5 min |
| Region DR (phase 2) | black-hole the primary region (DB included) | same | time to detect, decide, promote, first 200 in DR; RPO by LSN; duplicates per synthetic contact; subscription state | RTO > 30 min; any seeded comment lost; any duplicate private reply; more duplicate DMs than the RPO window explains; any send from the old region after the fence; a subscription still disabled; a step needed someone not on the rota |
| Replica lag | async promote with 2 s lag | in-flight sends | fence rejections; `ambiguous` count; duplicates | any stale sender write accepted |
