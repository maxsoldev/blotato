# 0021. Contact identity: key on the platform user ID; resolve any alias before the lock

- **Status**: Accepted
- **Context**: The contact row is the lock and the correlation key ([ADR 0007](./0007-conversation-serialization.md)). A comment creates it from the comment `from.id`; later DMs carry the messaging ID (IGSID / PSID). For IG, Meta's changelog says the `comments` webhook `from.id` is the "IGSID of the Instagram user who created the comment" ([IG changelog](https://developers.facebook.com/documentation/instagram-platform/changelog), 2021-10-20). For FB Pages, whether comment `from.id` equals the PSID is **unverified**. Resolving an alias after the engine has locked a contact by the raw ID can lock the wrong row and touch two conversations in one transaction.

## Decision
- v1: the contact key is the raw platform user ID. No alias table. The sender compares the private-reply `recipient_id` with the contact key and counts `identity_mismatch_total`. This is an assertion, not a mechanism.
- IG ships in v1 (IDs are equal by Meta's changelog). **FB comment-to-DM ships only after a sandbox test** shows comment `from.id` = PSID. FB DM-only automations are not affected.
- If the IDs differ (phase 2), identity is resolved **before** any lock: a `contact_alias (channel_account_id, platform_user_id) -> contact_key` table, filled by the private reply's T-record; ingest maps each inbound ID and stores `inbox.contact_key`; the engine locks and drains by `contact_key` only. Known gap: a DM ingested before that T-record commits (under a second) keeps its raw ID; logged as `identity_gap`.

## Why
- One human, one conversation row: I2 and I4 stay true, and each transaction locks one row.
- We do not build machinery on an unverified assumption. A one-day sandbox test decides.
- The `recipient_id` check costs nothing: it is in a response we already read.

## Trade-offs
- FB comment-to-DM waits for the test.
- Phase 2 adds one cached lookup per inbound event at ingest. A person who DMed before they commented keeps two rows (logged).

## Alternatives considered
- Alias lookup in the router after the lock: locks the wrong row; two conversations per transaction.
- Alert only on mismatch: detects, but loses the lead. v1 keeps this only as an assertion, because IG does not need more.
- Re-key the contact row: breaks later comments of the same user, which still carry the comment ID.

## Revisit when
- The FB sandbox result is known: equal IDs -> keep the assertion only; different IDs -> build the phase-2 path above.
