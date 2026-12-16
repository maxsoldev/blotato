# 0018. Reconciler: poll comments, check subscriptions, catch up after failover

- **Status**: Accepted
- **Context**: Webhooks are not reliable enough to be the only source. Meta retries for up to 36 h, then drops; Messenger disables the subscription after 1 h of failures ([Meta research §1](../research/meta-platform-constraints.md#1-webhooks)). Blotato reports posts whose comment webhooks Meta never delivers ([GUIDE](https://help.blotato.com/web-app-features/dm-automations)).

## Decision
A reconciler role runs per channel account. Every row it inserts goes through `InboxWriter`, the same function as ingest ([ADR 0006](./0006-webhook-ingest.md)), so a polled comment from a new commenter has its contact row and is claimable.
1. **Comment poll**: for posts in scope of live automations with comments in the last 7 days, read recent comments every 5 min (backing off to 1 h for quiet posts). Same dedupe key `comment:<id>`.
2. **Subscription health**: hourly, check the app subscription; re-subscribe and alert if it is missing.
3. **Token refresh**: refresh IG tokens older than 24 h, well before 60 days ([IG refresh](https://developers.facebook.com/docs/instagram-platform/reference/refresh_access_token)).
4. **Failover catch-up**: after a DB failover or an ingest outage, read each account's conversations updated in the outage window; insert missed messages with their real `mid`.
5. **Pre-expiry check** (phase 2): 5 min before a `reply` wait times out, read the conversation's latest messages once.

Poll cost (estimate): 5,000 accounts x ~10 active posts x 1 call per 5 min = ~14M calls/day at most; with back-off, ~1-2M/day, ~300 per account per day. Inside the Graph budget (4800 x impressions / 24 h) of any account with real reach.

## Why
- Polling is safe because ingest dedupes on the same key: webhook and poll can both deliver (EIP [Idempotent Receiver](https://www.enterpriseintegrationpatterns.com/patterns/messaging/IdempotentReceiver.html)).
- The poll runs every day, so the recovery path is always tested. Comments older than 7 days are useless (no private reply), which bounds the scope.
- The pre-expiry check targets the one moment a missed DM costs a lead, at 1 call per expiring run.

## Trade-offs
- Poll calls use the account's Graph budget ([Meta research §6](../research/meta-platform-constraints.md#6-rate-limits)). Poll first where automations are live.
- Polled comments arrive up to 5 min late.

## Alternatives considered
- Webhooks only: simple; silent loss. Poll everything always: wastes rate budget.

## Revisit when
- Meta adds a replay API for webhooks, or polled recovery stays at ~0 for months (then poll less).
