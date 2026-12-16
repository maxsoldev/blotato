# 0009. One run per comment with deterministic automation choice; re-entry once per post by default

- **Status**: Accepted
- **Context**: Blotato starts a run for every matching automation and every comment. Two matches race for the one private reply; one run fails. Repeat comments give two runs and two replies ([GUIDE](https://help.blotato.com/web-app-features/dm-automations), [API](https://help.blotato.com/rest-api-reference/dm-automations)). ManyChat triggers only on a user's first comment per post ([MC-TRIG](https://help.manychat.com/en/articles/17741897-instagram-post-and-reel-comments-trigger)).

## Decision
- Invariant I3: a comment starts at most one run. Claims live in a small `run_claim` table (primary key `claim_key`), not on `run`, so they outlive the deletion of old run rows ([04 §3](../design/04-data-model.md)). The trigger claim is written for every matched comment, also when re-entry skips it, so a redelivered comment stays a duplicate. The `start_key` claim is written only when a run starts. A trigger never checks the contact's other runs: runs are independent ([ADR 0024](./0024-independent-runs-open-questions.md)).
- If several live automations match: post-specific scope beats `any`, then higher `priority`, then the oldest automation. The others log `trigger_skipped (lower_priority)`.
- Re-entry by `start_key` (also a `run_claim` row, kept 180 days): `once_per_post` (default), `once_per_contact`, or `every_comment`. "Once" means "once in 180 days".
- A run that ends before its first message was delivered (private reply `expired` from `pending`, or `failed`) deletes its `start_key` claim in the same transaction. A private reply that was `ambiguous` at its deadline (`expired_unknown`, maybe delivered) keeps the claim: we do not risk a second first message. The trigger claim (I3) stays. So a commenter whose reply expired in a backlog can trigger again with a new comment.

## Why
- The platform gives one private reply per comment ([IG private replies](https://developers.facebook.com/docs/instagram-platform/private-replies)). Two runs for one comment cannot both succeed, so starting both only creates a guaranteed failure.
- Deterministic choice is explainable in the run log and in validator lints.
- Repeat comments are common ("pricing", "pricing??"). Replying twice looks like a bot and wastes the 750/h budget. The second comment is not lost: it is logged, and the first run already answers it.
- A unique index enforces it, not a check in code.

## Trade-offs
- Releasing the `start_key` claim can give a second private reply on the same post, but only to a contact who got no first one.
- A tenant who wants two automations on one keyword gets only one. The lint warns at publish.
- `once_per_post` blocks a real second request on the same post. Tenants can choose `every_comment`. Giveaways that count every comment need `every_comment`; the giveaway template sets it, and the lint flags `claim_pool_item` with `once_per_post`.

## Alternatives considered
- Blotato behaviour (all match, all run): simple; wasteful and confusing.
- Merge matching automations into one run: complex semantics.

## Revisit when
- Tenants need fan-out (e.g. one comment -> CRM automation + DM automation). Then allow "silent" automations (no private reply) to run in parallel.
