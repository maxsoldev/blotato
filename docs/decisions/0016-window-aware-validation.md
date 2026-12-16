# 0016. Platform windows checked twice: statically at publish, and at runtime in `advance`

- **Status**: Accepted
- **Context**: Meta rules: one private reply per comment, within 7 days; the private reply does not open the 24 h window; a normal DM needs a contact message or tap in the last 24 h; the Human Agent tag is for manual replies, not bots ([Meta research §3, §4](../research/meta-platform-constraints.md#4-messaging-window)). Agents write automations and will make mistakes.

## Decision
Static check (validator), walking every path from the trigger:
- Track window state: `closed` after a comment trigger; `open(elapsed=0)` after any contact message or tap (a `wait_for_reply` outcome other than `timeout`, or a DM trigger); `elapsed` grows by each `delay` and each `timeout` taken.
- `private_reply`: only after a comment trigger, at most once per path, before any `send_dm`, total delay before it < 7 d (0 for Live).
- `send_dm` (and reprompts): window must be `open` with `elapsed <= 23 h` (1 h margin). Else reject with path and fix hint.
Runtime guard: before emitting `send_dm`, `advance` checks `now <= contact.window_expires_at`. If not: no effect, outcome `undeliverable`. Effects carry `expires_at`; the sender drops expired ones.

## Why
- Errors at publish are cheap and clear; errors at runtime are lost leads. Agents fix validator errors on their own.
- The runtime guard covers what static analysis cannot: backlog delays, late webhooks, timers firing late.
- Avoids burning calls on certain failures (code 10 / 2018278, [Meta research §4](../research/meta-platform-constraints.md)).

## Trade-offs
- Some valid-at-runtime flows are rejected (e.g. a 30 h delay after a contact who will surely write again). Acceptable: we cannot know that.
- Rules live in the channel-rules record, so they must be kept in sync with Meta changes.

## Alternatives considered
- Runtime only (try and see): simple; silent failures for tenants.
- Message tags for out-of-window sends: not allowed for bots.

## Revisit when
- Meta changes windows (e.g. Click-to-DM ads give 7 days; then the window length comes from the trigger metadata).
