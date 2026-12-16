# 0006. Webhook ingest: verify, persist, dedupe, ack fast; fail closed if the DB is slow

- **Status**: Accepted
- **Context**: Meta delivers at least once, unordered, in batches up to 1000, and wants 200 within 5 s. Messenger unsubscribes the app after 1 h of failures. Meta keeps no history ([Meta research §1](../research/meta-platform-constraints.md#1-webhooks)). A DB failover on RDS Multi-AZ typically takes 60-120 s ([RDS failover](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/Concepts.MultiAZ.Failover.html)).

## Decision
Ingest does only this, in one transaction per delivery:
1. Verify `X-Hub-Signature-256` on the raw body. Bad -> 403 (not 200: after a wrong secret rotation, Meta's retries give us time to fix it). Keep headers and a 1 KB sample of 1 in 100 bad deliveries; alert on rate.
2. Insert the raw body, encrypted, into `webhook_delivery` (kept 72 h).
3. Split into single events; normalize in the channel adapter; drop own comments; store echoes as kind `echo`.
4. Call **`InboxWriter`**: insert `inbound_dedupe` (`comment:<id>`, `message:<mid>`, `postback:<mid>`) `ON CONFLICT DO NOTHING`; if new, upsert the `contact` (`ON CONFLICT DO NOTHING`) and insert the inbox row. The reconciler uses the same function ([ADR 0018](./0018-reconciliation.md)), so there is one write path into the inbox. Events are sorted by `(channel_account_id, platform_user_id)` first, so two deliveries with the same new users cannot deadlock.
5. Commit, then 200. Budget: connect 1 s, statement 1.5 s. Over budget or error -> 503. Never ack what is not committed.

## Why
- Persist before ack: no acked event is lost (EIP [Guaranteed Delivery](https://www.enterpriseintegrationpatterns.com/patterns/messaging/GuaranteedMessaging.html)). Dedupe on natural platform IDs, since no envelope ID exists (EIP [Idempotent Receiver](https://www.enterpriseintegrationpatterns.com/patterns/messaging/IdempotentReceiver.html)).
- Contacts are created only here, so the engine never inserts one. An engine insert under a held lock can wait on another engine's uncommitted insert and deadlock. Ingest holds no queue locks, and `DO NOTHING` on an existing row does not wait on an engine's row lock.
- One write path. A spool to object storage for "DB down" would be a rarely used path with open questions (detect "down" in 5 s, a slow DB, drain order). Rarely used paths fail when needed ([Release It!](https://pragprog.com/titles/mnee2/release-it-second-edition/)). The reconciler runs every day, so it is the tested recovery path.
- 60-120 s of 503 is far below Meta's 1 h unsubscribe threshold.

## Trade-offs
- During a failover, some DMs arrive minutes late (after catch-up), not in seconds. Catch-up costs Graph calls per account.

## Alternatives considered
- Spool to object storage when the DB is down: no 503s; a second, rarely run write path.
- Log-first ingest (SQS/Kinesis, one consumer writes the DB): the DB is off the ack path; one more always-on system and hop. Better at much higher RPS.
- Process inline in the webhook: breaks the 5 s ack under spikes; a crash loses work.

## Revisit when
- Game days show events the reconciler does not recover, failovers become frequent, or ingest RPS needs a broker anyway ([ADR 0020](./0020-region-and-sharding-path.md)). Then adopt log-first ingest.
