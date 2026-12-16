# Appendix A. Meta integration details

The Meta-specific values behind the channel rules in [README §1](../../README.md#the-platform-rules-that-shape-the-design).
Facts and sources: [meta-platform-constraints.md](../research/meta-platform-constraints.md).

Why this is an appendix: the assignment says the system "already supports receiving comments and messages, replying to comments, and sending messages". The main design is the automation engine. It depends only on that platform layer (receive, reply, send) and on the channel rules as data. This page holds the Meta values and mappings behind them.

## A1. Webhooks

| Topic | Meta detail | Our handling | Source |
|---|---|---|---|
| Signature | `X-Hub-Signature-256`: HMAC-SHA256 of the raw body with the app secret | constant-time compare, before parse; bad signature -> 403, 1-in-100 sample kept ([ADR 0006](../decisions/0006-webhook-ingest.md)) | [Meta research §1](../research/meta-platform-constraints.md#1-webhooks) |
| Verify token | subscription `GET` with a verify token | compare and echo the challenge | same |
| Ack time | 200 within 5 s (Messenger doc) | ack < 1 s p99; DB budget 1.5 s, else 503 | [Messenger webhooks](https://developers.facebook.com/docs/messenger-platform/webhooks) |
| Retries (Graph) | retries "over the next 36 hours", then drops | `inbound_dedupe` kept 7 days (> 36 h) | [Webhooks](https://developers.facebook.com/docs/graph-api/webhooks/getting-started) |
| Retries (Messenger, IG messaging) | a few retries; after 1 h of failure the app is unsubscribed | reconciler checks the subscription each hour and re-subscribes; failover catch-up ([06 §9](./06-reliability-concurrency.md#9-reconciliation)) | [Messenger webhooks](https://developers.facebook.com/docs/messenger-platform/webhooks) |
| Ordering | not guaranteed; use the event `timestamp`, not envelope `time` | inbox `order_ts` = platform timestamp | [Meta research §1](../research/meta-platform-constraints.md#1-webhooks) |
| Dedupe keys | no envelope event ID; comment `id` / `comment_id`, `message.mid`, `postback.mid` | `comment:<id>`, `message:<mid>` | same |
| Payload shape | IG `comments` field: `id` or `comment_id` by login type; host `graph.instagram.com` or `graph.facebook.com`. FB Page: `feed`, `item=comment`; only `verb=add` starts a run | the `EventSource` adapter normalizes | [Meta research §2](../research/meta-platform-constraints.md#2-comment-webhooks), [§10](../research/meta-platform-constraints.md#10-other-surprises) |
| Fields | app-wide: every tenant gets every field | ingest routes each event by its account ID | [Meta research §10](../research/meta-platform-constraints.md#10-other-surprises) |

## A2. Error-class map

The adapter maps Meta codes to classes with an **error map in config** (a versioned file per channel, hot-reloaded), not in code. On-call can reclassify a code without a deploy. The engine and sender see only the class ([06 §8](./06-reliability-concurrency.md#8-platform-failure-handling)).

| Meta error | Class | Source |
|---|---|---|
| 4, 17, 32, 613, 80001, 80002, 80006 | throttle | [rate limiting](https://developers.facebook.com/docs/graph-api/overview/rate-limiting) |
| 5xx, connect error, timeout before the request is sent | retryable | - |
| timeout after the request is sent | ambiguous | - |
| 190, 102, subcodes 458-467 | token | [error handling](https://developers.facebook.com/docs/graph-api/guides/error-handling) |
| 10, 200-299 (permission) | account config | same |
| 10 / 2018278, 2534022 (outside window) | terminal-effect | [Messenger error codes](https://developers.facebook.com/docs/messenger-platform/error-codes) |
| 551, 551/1545041, 2018108, 100/2018001 (blocked, unavailable) | terminal-contact | same |
| 613 / 2018338 (bothersome or abusive) | terminal-contact + slow lane | same |
| Blotato 30101 / 32101 (another app controls the conversation) | terminal-effect | [ERR](https://help.blotato.com/support/errors) |
| app restricted, app-level rate limit | platform hold (on-call) | exact codes unverified |
| any code not in the map | unclassified | - |

Usage headers: `X-App-Usage` and `X-Business-Use-Case-Usage`. Above 80% the sender slows the lane. At a throttle code it pauses the lane until `estimated_time_to_regain_access` (or 60 s). Phase 2: the automatic platform-breaker ramp stops if `X-App-Usage` passes 80% ([Meta research §6](../research/meta-platform-constraints.md#6-rate-limits)).

## A3. Echoes and own-content filters

| Topic | Meta detail | Our handling | Source |
|---|---|---|---|
| DM echoes | IG: `messages` with `is_echo: true`. Messenger: separate `message_echoes` field. Echoes also show DMs that a human sends in the IG app | ingest stores them as kind `echo`, never as contact input | [IG webhook examples](https://developers.facebook.com/docs/instagram-platform/webhooks/examples) |
| Exact match on `metadata` | we send `metadata = effect_key` on every DM; documented for Messenger echoes; **unverified for IG** | match tier 1 also uses `mid` = `platform_ref`, which works without `metadata` | [Messenger echoes](https://developers.facebook.com/docs/messenger-platform/reference/webhook-events/message-echoes) |
| Own comments | IG sends a webhook for our own public reply (`from.id` = account ID). FB doc is silent | drop comments with `from.id` = account ID; drop known `platform_ref` | [Meta research §2](../research/meta-platform-constraints.md#2-comment-webhooks), [IG self messaging](https://developers.facebook.com/documentation/instagram-platform/self-messaging) |
| Lookup | Conversations API, 2 calls/s per account | `send_dm` ambiguous policy ([06 §3](./06-reliability-concurrency.md#3-idempotency-and-ambiguous-outcomes-per-effect-kind)) | [Meta research §6](../research/meta-platform-constraints.md#6-rate-limits) |

The echo rules (exact match, hold while our DM is in flight, unmatched = human takeover) are generic and stay in [06 §3](./06-reliability-concurrency.md#3-idempotency-and-ambiguous-outcomes-per-effect-kind).

## A4. Contact identity

- IG: Meta's changelog (2021-10-20) says the `comments` webhook `from.id` is the "IGSID of the Instagram user who created the comment" ([IG changelog](https://developers.facebook.com/documentation/instagram-platform/changelog)). So the comment author ID equals the messaging ID.
- FB Pages: whether comment `from.id` equals the PSID is **unverified**.
- v1: the contact key is the raw platform user ID. The sender compares the private-reply `recipient_id` with the contact key and counts `identity_mismatch_total` (an assertion, not a mechanism).
- FB comment-to-DM ships only after a sandbox test (A8). If IDs differ, phase 2 adds `contact_alias`, resolved at ingest, before any lock. Full decision: [ADR 0021](../decisions/0021-contact-identity-alias.md).

## A5. Rate limits and the account volume guard

Meta values behind the rate classes of the channel rules. Our defaults are set under Meta's limits ([ADR 0013](../decisions/0013-per-account-send-lanes.md)).

| Rate class | Meta limit | Our default | Source |
|---|---|---|---|
| `private_reply` (IG posts, reels) | 750/h per account | 700/h, burst 20 | [rate limiting](https://developers.facebook.com/docs/graph-api/overview/rate-limiting) |
| `private_reply` (FB posts) | not documented (unverified) | configured, conservative | [Messenger rate limits](https://developers.facebook.com/documentation/business-messaging/messenger-platform/overview/rate-limiting) |
| `private_reply_live` | 100/s, only while on air | 80/s; `expires_at` = broadcast end | same |
| `send_dm`, IG with Instagram Login | 100/s | 80/s | [rate limiting](https://developers.facebook.com/docs/graph-api/overview/rate-limiting) |
| `send_dm`, IG with Facebook Login | 300/s | 200/s | same |
| `send_dm`, FB Page | Page cannot send above 40 msg/s | 30/s | [Messenger rate limits](https://developers.facebook.com/documentation/business-messaging/messenger-platform/overview/rate-limiting) |
| `public_reply` | not documented (unverified) | 300/h, adaptive | - |
| account volume (IG) | above 72,000 messages sent + received, the account "cannot send new messages"; window not stated | volume guard (below) | [Messenger rate limits](https://developers.facebook.com/documentation/business-messaging/messenger-platform/overview/rate-limiting) |

`send_dm` limits depend on `login_type`, so the capability record is keyed by `(channel, login_type)`.

**Volume guard** (generic mechanism, Meta value). The `account_volume` table holds hourly roll-ups of messages sent and received ([04 §4](./04-data-model.md)). The lane leaseholder reads it. Above 80% of the cap it stops first messages (private replies, bypass DMs). Above 95% it pauses all DM lanes. Why stop first messages first: DMs to engaged contacts are worth more than new conversations ([ADR 0013](../decisions/0013-per-account-send-lanes.md), [ADR 0014](../decisions/0014-private-reply-backlog-policy.md)).

Sizing for a 50k-comment spike (estimate): ~17k private replies in 24 h, plus ~6k bypass contacts, before the guard stops first messages at 80% of 72k. So ~14k links on day one at best. The volume cap, not the DM lane rate, is the second limit ([ADR 0014](../decisions/0014-private-reply-backlog-policy.md)). The arithmetic: 17k private replies + 8.5k answered flows x 2 messages (email in, link out; if half answer) = ~34k messages; the 80% mark (57.6k) leaves ~23k, so ~6k bypass contacts at 4 messages each.

## A6. Message tags, Human Agent, App Review

- `HUMAN_AGENT` tag: a separate 7-day window "to manually respond". We do not use it for bot sends. The doc does not ban automation in those words (unverified), so we take the safe reading ([Meta research §4](../research/meta-platform-constraints.md#4-messaging-window)).
- Effect on design: no automated follow-up after the 24 h window. The validator rejects such steps ([ADR 0016](../decisions/0016-window-aware-validation.md)); a booking reminder more than 24 h after the contact's last message is an example.
- App Review: `comments` and `live_comments` webhooks need Advanced Access, an app in Live mode, and business verification ([Meta research §1](../research/meta-platform-constraints.md#1-webhooks)). Meta lists "the Human Agent feature" among prerequisites for private replies on the FB Login path; check it in App Review ([IG private replies](https://developers.facebook.com/documentation/business-messaging/instagram-messaging/features/private-replies)).
- Other prerequisites: the account's Connected Tools toggle must be on; a human escalation path is mandatory for IG messaging apps ([Meta research §10](../research/meta-platform-constraints.md#10-other-surprises)).

## A7. Private-reply specifics

- Calls: IG `POST /<IG_ID>/messages`, FB `POST /<PAGE_ID>/messages`, both with `recipient.comment_id`. The response has `recipient_id` and `message_id` ([IG private replies](https://developers.facebook.com/docs/instagram-platform/private-replies)).
- "Already has a reply": `error_subcode 2534023` (third-party report, [Adeli](https://www.tryadeli.com/blog/instagram-private-replies-api); not on Meta's error page). Only this error means "sent" in the ambiguous policy ([06 §3](./06-reliability-concurrency.md#3-idempotency-and-ambiguous-outcomes-per-effect-kind)). Errors for a late reply (> 7 days) are not documented.
- No idempotency key is documented for the Send API or private replies (absence, Medium confidence, [Meta research §8](../research/meta-platform-constraints.md#8-idempotency)).
- Buttons in a private reply: not confirmed by Meta. Fallback: plain text with a link.

## A8. Sandbox tests still needed

| # | Test | Decides | Unverified item |
|---|---|---|---|
| 1 | FB comment `from.id` vs PSID | FB comment-to-DM in v1 or phase 2 (A4) | [Meta research, unverified #15](../research/meta-platform-constraints.md#unverified--conflicting) |
| 2 | Error for a second private reply to one comment | ambiguous policy for `private_reply` (A7) | #12 |
| 3 | Error for a private reply after 7 days | error map entry (A2) | #3 |
| 4 | `metadata` on IG echoes | echo match tier 1 on IG (A3) | #16 |
| 5 | Postback and quick-reply taps open the 24 h window | `reaction` / `postback` window rule | #4 |
| 6 | Buttons in a private reply | link-drop and opt-in-button use cases | #14 |
| 7 | Webhook retry window for IG comments (36 h or 1 h then unsubscribed) | reconciler cadence | #1 |
| 8 | Timestamp units in IG webhooks | `order_ts` parsing | #8 |
| 9 | Human Agent feature needed in App Review | launch checklist (A6) | #13 |
| 10 | IG message webhooks carry `reply_to.mid` when the contact swipe-replies to our DM | exact swipe-reply routing to an open question ([ADR 0024](../decisions/0024-independent-runs-open-questions.md)) | #17 |
