# Meta platform constraints (Instagram + Facebook Pages)

Scope: the hard Meta rules that drive the comment-to-DM design ([README §1](../../README.md#the-platform-rules-that-shape-the-design); how we map them: [appendix A](../design/appendix-a-meta-details.md)).
Sources: developers.facebook.com only. Fetched 2026-12-14.
Confidence: **High** = direct quote from the doc. **Medium** = doc implies it, or docs differ. **Low** = inference.

Note: Meta is moving pages from `/docs/...` to `/documentation/...`. Both paths worked on the fetch date.

## Summary table

| Constraint | Value | Design impact | Source |
|---|---|---|---|
| Webhook delivery | At-least-once. "Your server should handle deduplication." | Dedupe every inbound event by a natural key. | [Webhooks getting started](https://developers.facebook.com/docs/graph-api/webhooks/getting-started) |
| Webhook retries | Graph doc: retry "over the next 36 hours", then dropped. Messenger doc: alert after 15 min, unsubscribed after 1 h of failure. | Ingest must stay up; it only verifies, stores, and returns 200. Monitor subscription state. Reconcile by polling after outages. | [Getting started](https://developers.facebook.com/docs/graph-api/webhooks/getting-started), [Messenger webhooks](https://developers.facebook.com/docs/messenger-platform/webhooks) |
| Webhook response time | 200 OK "within 5 or less seconds" (Messenger). | Ack first, process async. | [Messenger webhooks](https://developers.facebook.com/docs/messenger-platform/webhooks) |
| Batching | Up to 1000 updates per request; batching "cannot be guaranteed". | Split `entry[]` / `changes[]` / `messaging[]` into single events at ingest. | [Getting started](https://developers.facebook.com/docs/graph-api/webhooks/getting-started) |
| Ordering | Messages "may not be delivered in the order they were sent". | Never rely on arrival order. Use `timestamp`. State machine must accept late or stale events. | [Messenger webhooks](https://developers.facebook.com/docs/messenger-platform/webhooks) |
| Signature | `X-Hub-Signature-256: sha256=<HMAC-SHA256(payload, app secret)>`. | Verify on raw body before parse. Reject on mismatch. | [Getting started](https://developers.facebook.com/docs/graph-api/webhooks/getting-started) |
| No history | "Webhooks do not provide a historical notification store." | Persist raw events ourselves. | [IG webhooks](https://developers.facebook.com/docs/instagram-platform/webhooks) |
| Own comments | IG sends a `comments` webhook for the account's own comments (`from.id` = account ID, plus `self_ig_scoped_id`). | Drop events where `from.id == entry.id`. Else our public reply can trigger our own automation (loop). | [IG self messaging](https://developers.facebook.com/documentation/instagram-platform/self-messaging) |
| Private reply | 1 message per comment, within 7 days of comment creation. IG Live: only during broadcast. | Private reply is a one-shot effect: one run per comment (unique claim); a retry cannot send a second one. | [IG private replies](https://developers.facebook.com/docs/instagram-platform/private-replies), [FB private replies](https://developers.facebook.com/docs/messenger-platform/discovery/private-replies) |
| After private reply | "Follow-up messages can only be sent if the recipient responds", within 24 h of the response. | The private reply does NOT open a window. The opening DM must invite an action (button, question). | [IG private replies](https://developers.facebook.com/docs/instagram-platform/private-replies) |
| Standard window | 24 h for most user actions. Up to 7 days after a Click-to-Direct ad. | Store `window_expires_at` per contact. Each inbound user event extends it. Timers past it must end or tag. | [Messenger policy](https://developers.facebook.com/docs/messenger-platform/policy/policy-overview) |
| Human Agent tag | Separate 7-day window for manual (human) replies. Needs Human Agent feature in App Review. | Not usable for bot follow-ups. Every automated DM must fit inside the 24 h window. | [Policy](https://developers.facebook.com/docs/messenger-platform/policy/policy-overview), [IG App Review](https://developers.facebook.com/documentation/instagram-platform/app-review) |
| Button template (IG) | 1-3 buttons, `web_url` or `postback`. Text max 640 chars. Postback tap -> `messaging_postbacks` with `payload`. | Put a correlation token in the postback payload. | [IG button template](https://developers.facebook.com/docs/instagram-platform/instagram-api-with-instagram-login/messaging-api/button-template) |
| Quick replies (IG) | Max 13, text only, title 20 chars, not on desktop. Tap -> `messages` event with `quick_reply.payload`. | Desktop users must be able to type a reply. Do not depend on quick replies alone. | [IG quick replies](https://developers.facebook.com/docs/instagram-platform/instagram-api-with-instagram-login/messaging-api/quick-replies) |
| IG Send API rate | 100 calls/s per IG account (text, links, reactions, stickers). 10/s for audio/video. | Per-account token bucket. Viral post on one account is the bottleneck. | [Rate limiting](https://developers.facebook.com/docs/graph-api/overview/rate-limiting) |
| IG private replies rate | Posts/reels: **750 calls per hour** per IG account. Live: 100/s. | Hardest limit. A viral post with 10k comments needs ~13 h. Queue per account; tell the customer; drop if > 7 days. | [Rate limiting](https://developers.facebook.com/docs/graph-api/overview/rate-limiting) |
| Other limits | IG platform: 4800 x impressions / 24 h. Pages: 4800 x engaged users / 24 h. Messenger: 200 x active users / 24 h. | Read `X-App-Usage` / `X-Business-Use-Case-Usage`; back off before 100%. | [Rate limiting](https://developers.facebook.com/docs/graph-api/overview/rate-limiting) |
| Throttle errors | 4 (app), 17 (user), 32 (Pages), 613 (custom), 80002 (IG BUC), 80006 (Messenger BUC). | Classify as retryable with delay. Use `estimated_time_to_regain_access`. | [Rate limiting](https://developers.facebook.com/docs/graph-api/overview/rate-limiting) |
| Token lifetime | IG Login token: 60 days, refresh when >= 24 h old and not expired. Long-lived Page token: no expiry, but can be invalidated. | Refresh job for IG tokens. Token errors pause the account's runs, not fail them. | [IG refresh token](https://developers.facebook.com/docs/instagram-platform/reference/refresh_access_token), [Long-lived tokens](https://developers.facebook.com/docs/facebook-login/guides/access-tokens/get-long-lived) |
| Idempotency key | None documented for Send API or private replies. | Crash after send and before commit can cause a duplicate DM. Use outbox + "sending" state; choose the policy per effect kind. | Not in [IG Send API](https://developers.facebook.com/docs/instagram-platform/instagram-api-with-instagram-login/messaging-api) (absence; Medium) |
| Inbox access | IG account must turn on "Allow Access to Messages" (Connected Tools). | Onboarding check; surface clear error. | [IG messaging get started](https://developers.facebook.com/documentation/business-messaging/instagram-messaging/get-started) |
| Human escalation | IG messaging apps "must have an escalation path to a human agent". | Need a handoff / pause-automation step. | [IG messaging overview](https://developers.facebook.com/documentation/business-messaging/instagram-messaging/overview) |

## 1. Webhooks

- Retries (Graph): "we will retry immediately, then try a few more times with decreasing frequency over the next 36 hours." "Unacknowledged responses will be dropped after 36 hours." High. [source](https://developers.facebook.com/docs/graph-api/webhooks/getting-started)
- Retries (Messenger, also covers IG messaging): "immediately try a few more times". Alert after 15 min. After 1 h of failure: "Webhooks Disabled" alert and the app is unsubscribed. You must subscribe again. High. [source](https://developers.facebook.com/docs/messenger-platform/webhooks)
- Response: 200 OK within 5 s. High (Messenger doc). The Graph doc gives no timeout.
- Batching: max 1000 updates; not guaranteed. High.
- Ordering: not guaranteed; use `timestamp`. High.
- Envelope `time` = when Meta sent the notification, not when the change happened. High. [IG setup](https://developers.facebook.com/documentation/instagram-platform/webhooks/setup)
- Timestamps in examples have 13 digits (ms). Units not stated. Low. [examples](https://developers.facebook.com/docs/instagram-platform/webhooks/examples)
- Dedupe keys (no envelope event ID exists):
  - Comment: comment `id` (IG Business Login) or `comment_id` (IG Unified/FB Login, FB `feed`).
  - Message: `message.mid`. Postback: `postback.mid`. Reaction: `reaction.mid` + `action`. Seen: `read.mid`.
  - High for field names; Medium that they are stable across retries (doc does not say "use mid for dedupe").
- Requirements: app Live; Advanced Access (App Review) for `comments` and `live_comments`; business verification. High. [IG setup](https://developers.facebook.com/documentation/instagram-platform/webhooks/setup)
- Private IG accounts that own media get no comment webhooks. Our customers are professional (public) accounts, so this is rarely an issue. High.

## 2. Comment webhooks

| Field | Instagram (`comments`) | Facebook Page (`feed`, `item=comment`) |
|---|---|---|
| Comment ID | `id` or `comment_id` (login type) | `comment_id` |
| Author | `from.id` (IGSID), `from.username` | `from.id`, `from.name` |
| Text | `text` | `message` |
| Post | `media.id`, `media.media_product_type` | `post_id` |
| Reply-to | `parent_id` (only if reply to a comment) | `parent_id` (post or comment) |
| Ads | `ad_id`, `ad_title`, `original_media_id` on boosted/ad posts | Webhooks sent for comments on ad posts |
| Edit/delete | Not documented | `verb`: add, edited, remove, hide, delete, ... |

Sources: [IG examples](https://developers.facebook.com/docs/instagram-platform/webhooks/examples), [IG for webhooks (legacy)](https://developers.facebook.com/docs/graph-api/webhooks/getting-started/webhooks-for-instagram/), [Page reference](https://developers.facebook.com/docs/graph-api/webhooks/reference/page).

Design notes:
- Top-level vs reply: `parent_id` present = reply. Decide per automation whether replies trigger.
- Own account: IG sends own comments (`from.id` = account ID). Filter them. High. FB: doc is silent; filter `from.id == page_id` anyway. Low.
- FB: only `verb=add` should start a run. `edited` must not start a second run.
- IG edit/delete: no event found. Treat as unverified.
- Public reply on IG: `POST /{ig-comment-id}/replies?message=...`. Only top-level comments (a reply to a reply goes to the top-level comment). Not on hidden comments. Not on live video. High. [source](https://developers.facebook.com/docs/instagram-platform/instagram-graph-api/reference/ig-comment/replies)
- Album comments lack album ID; dynamic-ad comments lack ad ID. High. [IG setup](https://developers.facebook.com/documentation/instagram-platform/webhooks/setup)

## 3. Private replies

- IG: `POST /<IG_ID>/messages` with `{"recipient":{"comment_id":"..."},"message":{"text":"..."}}`. Returns `recipient_id` (IGSID) and `message_id`. High. [source](https://developers.facebook.com/docs/instagram-platform/private-replies)
- FB: `POST /<PAGE_ID>/messages`, recipient `comment_id` or `post_id`. Cannot private-reply to another Page. High. [source](https://developers.facebook.com/docs/messenger-platform/discovery/private-replies)
- One message per comment. 7 days from comment creation. High.
- IG Live: only during the broadcast. High.
- Does not open the 24 h window. Next message needs a user response. High.
- Error when repeated or late: not documented. Unverified.
- Permission (IG): `instagram_manage_messages` / `instagram_business_manage_messages`. High.
- Design: the private reply returns `recipient_id`. Store it: it is the contact key (IGSID) for the rest of the run.

## 4. Messaging window

- Standard window: "For most user actions, it lasts 24 hours." Up to 7 days after first message from a Click-to-Direct / Click-to-Messenger ad. High. [policy](https://developers.facebook.com/docs/messenger-platform/policy/policy-overview)
- Actions that open it (listed): user sends a message; user taps a call-to-action like Get Started; user reacts to a message; user taps an m.me / ig.me link with `ref` on an existing thread. High.
- Postback button tap and quick reply tap: not listed by name. Medium. A quick reply tap sends a normal `messages` event (posts the title as text), so it very likely counts as a message. A postback tap is a CTA tap. Treat both as window-opening but verify in test.
- Story reply: arrives as a `messages` event with `reply_to.story`. Medium that it opens the window (it is a message).
- Human Agent: separate 7-day window, for manual replies. Needs the Human Agent feature (App Review). Not for bots. High for 7 days; Medium for "bots forbidden" (doc says "manually respond").
- IG: one-time notifications, sponsored messages, and news messaging are not available. Some tags are Messenger-only. High.
- Out-of-window error: code 10, subcode 2018278 or 2534022, "This message is sent outside of allowed window." High. [error codes](https://developers.facebook.com/docs/messenger-platform/error-codes)
- Design: a wait may last longer than 24 h, but any DM we send (reminder, reprompt, link) must be inside the window. If the window closes first, the run cannot send until the contact writes again (no automated tag).

## 5. Buttons, quick replies, postbacks (IG)

- Button template: 1-3 buttons; `web_url` or `postback`; text <= 640 chars. Requires `messages` and `messaging_postbacks` subscriptions. High. [source](https://developers.facebook.com/docs/instagram-platform/instagram-api-with-instagram-login/messaging-api/button-template)
- Postback webhook: `messaging_postbacks` with `payload`, `title`, `mid`. High. [examples](https://developers.facebook.com/docs/instagram-platform/webhooks/examples)
- Quick replies: max 13, text only, title 20 chars, not on desktop. Email/phone quick replies disabled on IG. High. [source](https://developers.facebook.com/docs/instagram-platform/instagram-api-with-instagram-login/messaging-api/quick-replies)
- Payload length: IG pages do not say. Messenger: quick reply payload 1000 chars. Medium for IG. [Messenger quick replies](https://developers.facebook.com/docs/messenger-platform/send-messages/quick-replies)
- Correlation: put `run_id` + step + nonce (or a signed token) in the payload. Payload is echoed back to us, so it is usable as a correlation ID. Do not trust it alone: check that the sender IGSID matches the run's contact.
- Quick replies "disappear after the next message". Old postback buttons stay tappable. Medium. So a stale button tap can arrive for a finished run: ignore it idempotently.

## 6. Rate limits

| Limit | Value | Source |
|---|---|---|
| IG Send API (text, links, reactions, stickers), Instagram API with Instagram Login | 100 calls/s per IG pro account | [Rate limiting](https://developers.facebook.com/docs/graph-api/overview/rate-limiting) |
| IG Send API, Messenger API for Instagram (Facebook Login) | 300 calls/s per account. Not a conflict with 100/s: the limit depends on login type | same |
| IG high volume | Above 72,000 messages sent and received, "the account cannot send new messages until the volume decreases". Window not stated | [Messenger Platform rate limits](https://developers.facebook.com/documentation/business-messaging/messenger-platform/overview/rate-limiting) |
| FB Page high volume | Above 40 messages/s, the Page "cannot send new messages" | same |
| FB Page private replies | Page lists "750 calls per hour per Facebook Page for private replies to comments on Instagram posts". No limit given for comments on FB posts. Unverified | same |
| IG Send API (audio, video) | 10 calls/s per account | same |
| IG Conversations API | 2 calls/s per account | same |
| IG private replies, posts and reels | 750 calls/hour per account | same |
| IG private replies, Live | 100 calls/s per account | same |
| IG Platform (non-BUC) | 4800 x impressions per 24 h, per app-user pair | same |
| Pages | 4800 x engaged users per 24 h | same |
| Messenger API | 200 x active users per 24 h | same |
| IG public comment replies | Not documented on the endpoint page. Unverified. | [replies](https://developers.facebook.com/docs/instagram-platform/instagram-graph-api/reference/ig-comment/replies) |

Headers:
- `X-App-Usage`: `call_count`, `total_time`, `total_cputime` (percent).
- `X-Business-Use-Case-Usage`: per business ID and type: `call_count`, `total_cputime`, `total_time`, `estimated_time_to_regain_access` (minutes).

Throttle codes: 4 (app), 17 (user), 32 (Pages), 613 (custom; 613/2534040 = "Calls to this api have exceeded the rate limit"), 80002 (IG BUC), 80006 (Messenger BUC), 80001 (Pages BUC). High. [Rate limiting](https://developers.facebook.com/docs/graph-api/overview/rate-limiting), [error codes](https://developers.facebook.com/docs/messenger-platform/error-codes)

Abuse signal: 613/2018338 "behavior that may be considered bothersome or abusive". Treat as a stop signal for that contact. High.

Design: limits are per IG account (= per tenant channel). Use a per-account rate limiter and a per-account queue. One viral account must not slow other tenants.

## 7. Tokens

- IG Login long-lived token: valid 60 days from refresh; refresh when >= 24 h old and not expired; needs `instagram_business_basic`. High. [source](https://developers.facebook.com/docs/instagram-platform/reference/refresh_access_token)
- FB long-lived user token: ~60 days. Long-lived Page token: no expiry, but "only expire or are invalidated under certain conditions". High. [source](https://developers.facebook.com/docs/facebook-login/guides/access-tokens/get-long-lived)
- Errors: 190 (token expired/invalid), 102, subcodes 458 (app not installed), 459 (checkpoint), 460 (password changed), 463/467 (expired/invalid), 464 (unconfirmed user), 492 (user lacks Page role). 10 and 200-299 = permission missing or revoked. High. [error handling](https://developers.facebook.com/docs/graph-api/guides/error-handling)
- Messenger 200 with "until pages_messaging permission is reviewed" = app not reviewed / not live. High. [error codes](https://developers.facebook.com/docs/messenger-platform/error-codes)
- Design: token errors are not retryable. Mark the channel "needs reconnect", pause its runs, notify the customer. Runs past their window then expire.

## 8. Idempotency

- No idempotency key is documented for the Send API or private replies. Medium (absence of evidence). [IG Send API](https://developers.facebook.com/docs/instagram-platform/instagram-api-with-instagram-login/messaging-api)
- Consequences:
  - Timeout after send = unknown outcome. A retry can send a duplicate DM.
  - Private reply: a retry after a success that we did not record will likely fail (one per comment). Exact error is unverified. Treat that error as "probably sent".
  - Mitigation: record intent before the call; record `message_id` after. On unknown outcome, check `message_echoes` / `is_echo` events (they carry our `mid`) to reconcile. Choose at-most-once for low-value messages if needed.

## 9. Ordering, echoes, read, delete, block

- Echoes: IG sends echoes in `messages` with `is_echo: true` "when the message was sent by your app user". Messenger has a separate `message_echoes` field. High. [examples](https://developers.facebook.com/docs/instagram-platform/webhooks/examples), [Messenger webhooks](https://developers.facebook.com/docs/messenger-platform/webhooks)
  - Must filter echoes, or our own DM looks like the user's answer.
  - Echoes also show messages sent by a human in the IG app. Use them to detect "human took over" and pause the run.
- Read: `messaging_seen` with `read.mid`. High.
- Reactions: `message_reactions` with `react` / `unreact`. A reaction opens the window (policy). High.
- Edits: `message_edit` with `mid`, `text`, `num_edit`. High. Decide: ignore edits after a step consumed the original text.
- Deleted: `messages` with `is_deleted: true`. Meta Platform Terms require deleting stored message data on this notification. High. [IG messaging overview](https://developers.facebook.com/documentation/business-messaging/instagram-messaging/overview)
- Unsupported media: `is_unsupported: true`. High.
- Block / unavailable: 551 "This person isn't receiving messages from you right now", 551/1545041 "This person isn't available right now", 2018108 "They can't receive your messages right now", 100/2018001 "No matching user found". High. [error codes](https://developers.facebook.com/docs/messenger-platform/error-codes)
  - Design: terminal for this contact. End the run, do not retry.

## 10. Other surprises

- Message Requests: DMs from non-followers go to the Requests folder. Requests inactive for 30 days are not returned by the API. High. [IG Send API](https://developers.facebook.com/docs/instagram-platform/instagram-api-with-instagram-login/messaging-api)
- Connected Tools toggle must be on, else the API cannot manage messages. High. [get started](https://developers.facebook.com/documentation/business-messaging/instagram-messaging/get-started)
- Human escalation path is mandatory for IG messaging apps. High. [overview](https://developers.facebook.com/documentation/business-messaging/instagram-messaging/overview)
- Webhook fields are app-wide: "You cannot select fields for each app user account." Every tenant gets every field. High. [IG setup](https://developers.facebook.com/documentation/instagram-platform/webhooks/setup)
- One app is either Facebook Login or Instagram Login for IG, "not both". Host differs (`graph.facebook.com` vs `graph.instagram.com`) and payload field names differ (`id` vs `comment_id`). Normalize at the adapter. High. [IG App Review](https://developers.facebook.com/documentation/instagram-platform/app-review)
- IG Live comments: webhooks and private replies only while on air. A run triggered by a live comment must send its first DM fast. High.
- Self messaging: an account can DM itself for testing; the 24 h window does not apply; quick replies not supported. Useful for demo/QA. High. [self messaging](https://developers.facebook.com/documentation/instagram-platform/self-messaging)
- Webhooks unsubscribed after 1 h of failure (Messenger doc). A long outage needs re-subscribe and backfill (poll comments by media). High.

## Unverified / conflicting

1. **Retry duration conflicts.** Graph doc: retries up to 36 h. Messenger doc: unsubscribed after 1 h of failure. Likely both apply to different products; plan for the worse case (1 h then disabled).
2. **Reels.** The legacy "Webhooks for Instagram" page says "Reels are not supported". The current private replies page and rate-limit page name reels. Treat reels as supported; test.
3. **Private reply errors** (repeat, > 7 days): codes not documented.
4. **Postback / quick reply opening the window:** not named in the policy list. Likely yes; test.
5. **IG comment edit/delete webhooks:** not documented.
6. **FB Page own comments in `feed`:** not documented; filter anyway.
7. **IG payload length limits** for postbacks / quick replies: not documented (Messenger: 1000 chars).
8. **Timestamp units:** examples suggest ms; not stated.
9. **Rate limit for IG public comment replies:** not documented on the endpoint page.
10. **HUMAN_AGENT and bots:** doc says "manually respond"; it does not state a ban on automation in those words.
11. **Send API idempotency:** no key found; absence, not a stated "no".
12. **Error 10900 / "already replied"**: not found on the Messenger error codes page. Third-party report: `error_subcode 2534023`, "The comment you are trying to reply to, already has a reply." ([Adeli](https://www.tryadeli.com/blog/instagram-private-replies-api)). Medium; verify in sandbox.
13. **Human Agent feature for private replies (FB Login path):** Meta lists "The Human Agent feature" among prerequisites for private replies ([IG private replies, Messaging](https://developers.facebook.com/documentation/business-messaging/instagram-messaging/features/private-replies)). We do not use the tag for bot sends, but App Review may still need the feature. Check in App Review.
14. **Buttons in a private reply:** the link-drop and opt-in-button use cases put a URL or postback button in the private reply. Not confirmed on a Meta page. Sandbox test; fallback: plain text with a link.
15. **FB comment `from.id` vs PSID:** unverified; see [ADR 0021](../decisions/0021-contact-identity-alias.md). For IG, the changelog (2021-10-20) documents `from.id` as the IGSID ([IG changelog](https://developers.facebook.com/documentation/instagram-platform/changelog)).
16. **`app_id` / `metadata` on IG echoes:** documented for Messenger `message_echoes` ([echoes](https://developers.facebook.com/docs/messenger-platform/reference/webhook-events/message-echoes)); not confirmed for IG.
17. **`reply_to.mid` on IG swipe-replies:** whether an IG message webhook carries `reply_to.mid` when the contact swipe-replies to one of our DMs. Not confirmed on a Meta page; sandbox test.
