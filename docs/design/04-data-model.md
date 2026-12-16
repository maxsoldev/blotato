# 04. Data model

The full schema behind [README §4](../../README.md#4-data-model): tables, indexes, the automation JSON schema, versioning,
retention and PII. Store: one Postgres database ([ADR 0005](../decisions/0005-postgres-store-queue-timers.md)). Invariants I1-I6: [README §8](../../README.md#guarantees-the-system-keeps).

Conventions: every table has `tenant_id` and (except `tenant`) `channel_account_id` where it applies, so every write transaction stays inside one channel account (invariant I4, [ADR 0007](../decisions/0007-conversation-serialization.md)). IDs are UUIDv7 (time-ordered) unless stated. `*_enc` columns hold app-level encrypted bytes (per-tenant data key, so a tenant deletion is a crypto-shred).

## 1. Entity overview

```mermaid
erDiagram
  tenant ||--o{ channel_account : owns
  tenant ||--o{ automation : owns
  automation ||--o{ automation_version : has
  channel_account ||--o{ contact : sees
  channel_account ||--o{ send_lane : has
  contact ||--o{ run : has
  automation_version ||--o{ run : pins
  run ||--o{ outbox : emits
  run ||--o{ run_log : records
  run ||--o{ inbox : "wakes (timers, results)"
  tenant ||--o{ pool : owns
  pool ||--o{ pool_item : holds
```

## 2. Configuration tables

```sql
channel_account (
  id uuid PK, tenant_id uuid NOT NULL,
  channel text NOT NULL,                 -- 'instagram' | 'facebook'
  platform_account_id text NOT NULL,     -- IG user ID or Page ID
  login_type text,                       -- 'instagram_login' | 'facebook_login' (field names differ)
  token_enc bytea, token_expires_at timestamptz,
  status text NOT NULL,                  -- 'connected' | 'needs_reconnect' | 'disconnected'
  webhook_checked_at timestamptz,
  UNIQUE (channel, platform_account_id)
)

automation (
  id uuid PK, tenant_id uuid NOT NULL, channel_account_id uuid NOT NULL,
  name text NOT NULL,
  status text NOT NULL,                  -- 'draft' | 'live' | 'paused' | 'archived'
  live_version_id uuid NULL,             -- version new runs use
  priority int NOT NULL DEFAULT 0,       -- tie-break between matching automations
  created_at timestamptz NOT NULL, archived_at timestamptz
)
INDEX automation_live ON automation (channel_account_id) WHERE status = 'live'

automation_version (
  id uuid PK, automation_id uuid NOT NULL, version_no int NOT NULL,
  schema_version int NOT NULL,           -- format of `definition`
  definition jsonb NOT NULL,             -- immutable after insert
  definition_hash text NOT NULL,         -- sha256 of canonical JSON
  created_by text NOT NULL,              -- 'user' | 'api' | 'agent'
  created_at timestamptz NOT NULL,
  UNIQUE (automation_id, version_no)
)
```

- Versions are immutable. Publish = insert a version + set `live_version_id`. ([ADR 0015](../decisions/0015-version-pinning-edit-archive.md))
- Engines cache versions by `id` forever (immutable). They cache the live set per channel account for 5 s. No `LISTEN/NOTIFY`: it needs a session connection, which PgBouncer in transaction mode does not give; archive "stop now" already sweeps twice to cover the TTL.
- Channel rules ([README §1](../../README.md#the-platform-rules-that-shape-the-design)) are config, not rows: one versioned, hot-reloaded file per `(channel, login_type)`. It holds capabilities, windows, rate classes (they seed `send_lane.capacity` and `refill_per_s`) and the account message cap (read by the volume guard). Why a file: values change rarely, need review, and must be the same in every process. A new platform adds a file, not a column. Meta values: [appendix A5](./appendix-a-meta-details.md#a5-rate-limits-and-the-account-volume-guard).

## 3. Runtime tables

```sql
contact (                                -- one row per conversation; the lock target
                                         -- inserted only by InboxWriter (ingest and reconciler, ON CONFLICT
                                         -- DO NOTHING, same tx as the inbox row), never by the engine
  id uuid PK, tenant_id uuid, channel_account_id uuid NOT NULL,
  platform_user_id text NOT NULL,        -- IGSID / PSID
  username text,
  window_expires_at timestamptz,         -- last inbound message/tap + 24 h
  last_inbound_at timestamptz,
  fields_enc bytea,                      -- contact fields: accepted answers, shared by all runs (encrypted JSON)
  paused_until timestamptz,              -- human takeover (all runs stopped; new triggers paused)
  opted_out_at timestamptz,
  interpret_key text,                    -- conversation state (ADR 0024): LLM interpret call in flight, or NULL
  interpret_deadline timestamptz,        --   past it: rules fallback; a late result with another key is ignored
  UNIQUE (channel_account_id, platform_user_id)
)

run (
  id uuid PK, tenant_id uuid, channel_account_id uuid NOT NULL, contact_id uuid NOT NULL,
  automation_id uuid NOT NULL, version_id uuid NOT NULL,
  trigger_kind text NOT NULL,            -- 'comment' | 'message'
  trigger_ref text NOT NULL,             -- comment_id or mid that started the run
  post_id text,                          -- platform media/post ID
  status text NOT NULL,                  -- 'active' | 'completed' | 'failed' | 'expired' | 'cancelled'
  end_reason text,                       -- e.g. 'reply_window_passed', 'window_closed', 'human_takeover', 'token_revoked', 'delivery_unknown'
  semantics_rev int NOT NULL,            -- engine code revision at creation (ADR 0015)
  step_id text NOT NULL, visit int NOT NULL,
  effect_seq int NOT NULL DEFAULT 0,     -- effect key = hash(id, effect_seq, step_id, visit); remote effects only
  wait_kind text,                        -- 'effect' | 'reply' | 'delay' (NULL when terminal); 'reply' = open question
  wait_seq int NOT NULL DEFAULT 0,       -- question id = (run id, wait_seq)
  wait_since timestamptz,                -- start of the current wait; for a question, when it was asked ("newest wins")
  wait_field text,                       -- open question: the field it asks; its check is in the pinned definition
  wait_deadline timestamptz, wait_effect_key text,
  vars_enc bytea, step_state jsonb,
  error jsonb,                           -- {code, message, retryable, action}
  created_at timestamptz, updated_at timestamptz, ended_at timestamptz
)
INDEX run_active_by_contact ON run (contact_id) WHERE status = 'active'   -- route loads all runs of a contact
INDEX run_by_automation ON run (automation_id, status, created_at DESC)
-- fillfactor 80, so most of the ~6 updates per run are HOT updates

run_claim (                              -- I3 and re-entry; outlives the run row
  claim_key text PRIMARY KEY,            -- 'trigger:<account>:<comment_id>' or the start_key
  run_id uuid NOT NULL, created_at timestamptz NOT NULL
)                                        -- trigger claims kept 7 days; start_key claims 180 days
                                         -- trigger claim: written for every matched comment, also when
                                         -- re-entry skips it (a redelivery stays a duplicate);
                                         -- start_key: written only when a run starts, deleted if the
                                         -- run ends before its first message was delivered
```

`start_key` encodes the re-entry rule of the trigger ([ADR 0009](../decisions/0009-trigger-selection-and-reentry.md)):

| `reentry` | `start_key` | Effect |
|---|---|---|
| `once_per_post` (default) | `automation_id:contact_id:post_id` | Same contact, same post: one run in 180 days |
| `once_per_contact` | `automation_id:contact_id` | A contact gets this automation at most once in 180 days |
| `every_comment` | `automation_id:comment_id` | A run per comment (Blotato behaviour) |

A contact can have many active runs ([ADR 0024](../decisions/0024-independent-runs-open-questions.md)); the contact row lock serializes them ([ADR 0007](../decisions/0007-conversation-serialization.md)). Its open questions are its runs with `wait_kind = 'reply'`: no separate table. The `run` table is not partitioned in v1 (no need at this size; partitioning stays open). Terminal runs are deleted in small batches 90 days after they end (~1M rows/day), with autovacuum tuned for `run`. Uniqueness that must outlive a run (I3, re-entry) is in `run_claim`, so deleting runs does not change behaviour. A separate archive table is added only if measured bloat needs it.

## 4. Queue tables

```sql
inbox (                                  -- all wake events; timers are future rows
  id bigint identity PK, tenant_id uuid, channel_account_id uuid NOT NULL,
  platform_user_id text NOT NULL,        -- conversation key (contact may not exist yet)
  kind text NOT NULL,                    -- 'comment'|'message'|'postback'|'echo'|'reaction'|'edit'|'deleted'
                                         -- |'timer'|'settle'|'interpreted'|'effect_result'|'signal'|'control'
  run_id uuid, wait_seq int,             -- set for timer / effect_result / control
  order_ts timestamptz NOT NULL,         -- platform timestamp; due time for timers; settle: first message of the batch
  interpreted_at timestamptz,            -- message rows: set when the message was in a settled batch
  used_by text,                          -- message rows: question '<run_id>:<wait_seq>' or 'trigger:<run_id>' that used it
  due_at timestamptz NOT NULL,           -- now() for events; deadline for timers
  priority smallint NOT NULL DEFAULT 5,  -- live comments = 0
  meta jsonb NOT NULL,                   -- IDs, timestamps, flags; no text
  payload_enc bytea,                     -- message text etc., tenant data key
  state text NOT NULL,                   -- 'pending' | 'enriching' | 'done' | 'ignored' | 'dead'
  attempts int NOT NULL DEFAULT 0, last_error text,
  created_at timestamptz NOT NULL
)                                        -- v1: not partitioned; done rows batch-deleted after 24 h; holds all
                                         -- timers. Phase 2: `timer` table + partitions (ADR 0012)
INDEX inbox_due ON inbox (priority, due_at) WHERE state = 'pending'
INDEX inbox_conv ON inbox (channel_account_id, platform_user_id, order_ts) WHERE state = 'pending'
UNIQUE INDEX inbox_one_settle ON inbox (channel_account_id, platform_user_id) WHERE kind = 'settle' AND state = 'pending'
INDEX inbox_uninterpreted ON inbox (channel_account_id, platform_user_id, order_ts)
  WHERE kind = 'message' AND interpreted_at IS NULL      -- the next batch; a flag, not a cursor, so a
                                                         -- late message with an older timestamp is not skipped

inbound_dedupe (                         -- idempotent receiver for platform events
  channel_account_id uuid, dedupe_key text,   -- e.g. 'comment:<comment_id>', 'message:<mid>'
  first_seen_at timestamptz NOT NULL,
  PRIMARY KEY (channel_account_id, dedupe_key)
)

outbox (                                 -- remote effects
  id bigint identity PK, effect_key text NOT NULL UNIQUE,  -- hash(run_id, effect_seq, step_id, visit)
  tenant_id uuid, channel_account_id uuid NOT NULL, rate_class text NOT NULL,
  run_id uuid,                           -- owner: a run, or ...
  inbox_id bigint,                       -- ... an inbox event (trigger enrichment, e.g. LLM intent), or neither:
                                         -- the conversation (LLM interpret call, key = contact.interpret_key)
  contact_id uuid NOT NULL,
  kind text NOT NULL,                    -- 'private_reply'|'public_reply'|'send_dm'|'http_request'|'llm_call'|...
  critical bool NOT NULL,
  first_message bool NOT NULL DEFAULT false,  -- private reply or bypass DM (volume guard)
  payload_enc bytea NOT NULL,
  priority smallint NOT NULL DEFAULT 5,
  not_before timestamptz NOT NULL, expires_at timestamptz NOT NULL,
  state text NOT NULL,                   -- 'pending'|'sending'|'ambiguous'|'sent'|'failed'|'expired'|'cancelled'|'dead'
  attempt int NOT NULL DEFAULT 0,        -- retry counter only (max 5)
  claim_id uuid, claimed_at timestamptz, lease_until timestamptz,   -- claim_id = fencing token
  call_started_at timestamptz,           -- invariant check: no send after expires_at
  platform_ref text,                     -- message_id / comment id returned by Meta; a late sender may
                                         -- write it on an `expired` row (evidence, 06 §3)
  echo_mid text,                         -- echo evidence, written in any state (06 §3)
  last_error jsonb, created_at timestamptz, sent_at timestamptz
)
INDEX outbox_lane ON outbox (channel_account_id, rate_class, priority, not_before) WHERE state IN ('pending', 'ambiguous')
                                         -- also the source of ready lanes (loose index scan, 05 §3)
INDEX outbox_leases ON outbox (lease_until) WHERE state = 'sending'
INDEX outbox_contact ON outbox (contact_id, created_at)   -- echo matching (last 24 h of one contact)
UNIQUE INDEX outbox_one_dm_in_flight ON outbox (contact_id)
  WHERE kind IN ('private_reply', 'send_dm') AND state IN ('sending', 'ambiguous')   -- I2, sender rule (06 §3)

send_lane (                              -- one per (channel account, rate class); http lanes per target host
  channel_account_id uuid, rate_class text, tenant_id uuid NOT NULL,
  capacity numeric, refill_per_s numeric, tokens numeric, refilled_at timestamptz,
  breaker_state text, breaker_until timestamptz, paused_reason text,
  leased_by text, lease_until timestamptz, lease_epoch bigint,  -- release is fenced on lease_epoch
  last_served_at timestamptz,
  daily_budget numeric, budget_used numeric,  -- llm lanes: cost budget, pre-debited like tokens
  PRIMARY KEY (channel_account_id, rate_class)
)
INDEX lane_tenant_leases ON send_lane (tenant_id) WHERE leased_by IS NOT NULL   -- fairness cap
-- tokens are pre-debited at lease and refunded on release; all columns are written only by the
-- sender that leases or holds the lane, fenced on lease_epoch (ADR 0013). The engine never writes it.

platform_breaker (                       -- one per (channel, rate_class); above lane breakers (06 §8)
  channel text, rate_class text,
  state text NOT NULL,                   -- 'closed' | 'open'; v1: set by on-call (operator hold)
  reason text,                           -- 'operator_hold' | 'app_restricted'
  opened_by text, opened_at timestamptz, -- phase 2 adds 'ramping', ramp_step (automatic open, ramp)
  PRIMARY KEY (channel, rate_class)
)

account_volume (                         -- volume guard roll-up (ADR 0013); ~24 live rows per account
  channel_account_id uuid, hour timestamptz,
  sent int NOT NULL DEFAULT 0,           -- added by the leaseholder at pre-debit; unused refunded on release
  received int NOT NULL DEFAULT 0,       -- added by the engine, once per tx with inbound messages
  PRIMARY KEY (channel_account_id, hour)
)
```

- Claims use `FOR UPDATE SKIP LOCKED` ([Postgres SELECT](https://www.postgresql.org/docs/current/sql-select.html)).
- Dedupe uses `INSERT ... ON CONFLICT DO NOTHING` ([Postgres INSERT](https://www.postgresql.org/docs/current/sql-insert.html)) in the same transaction as the inbox insert.
- Partial indexes keep the hot indexes small: they cover only pending rows ([partial indexes](https://www.postgresql.org/docs/current/indexes-partial.html)).
- Done inbox rows are deleted after 24 h. Inbox has no `contact_key` column in v1; it is added with the phase-2 alias ([ADR 0021](../decisions/0021-contact-identity-alias.md)). The run log keeps history. `inbound_dedupe` rows live 7 days: longer than Meta's 36 h retry period and the 7-day private-reply window ([Meta research §1](../research/meta-platform-constraints.md)).

## 5. Shared-state and log tables

```sql
pool (id uuid PK, tenant_id uuid, channel_account_id uuid NOT NULL, name text, created_at timestamptz)  -- per account (I4)
pool_item (
  id bigint PK, pool_id uuid NOT NULL, value_enc bytea NOT NULL, value_hash bytea NOT NULL,
  state text NOT NULL DEFAULT 'free',    -- 'free' | 'claimed' | 'quarantined' (ADR 0017)
  claimed_by_contact uuid, claimed_by_run uuid, claimed_at timestamptz,
  UNIQUE (pool_id, claimed_by_contact),  -- one item per contact per pool
  UNIQUE (pool_id, value_hash)           -- one contact per code
)
INDEX pool_free ON pool_item (pool_id, id) WHERE state = 'free'

run_log (                                -- partitioned by day on `at`
  run_id uuid, seq int, at timestamptz,
  kind text,                             -- 'wake'|'transition'|'effect'|'effect_result'|'error'
  step_id text, data jsonb,              -- PII redacted or encrypted
  PRIMARY KEY (run_id, seq, at)
)

webhook_delivery (                       -- raw bodies, partitioned by day, kept 72 h
  id bigint, received_at timestamptz, channel text,
  signature_ok bool, body_enc bytea, status text,   -- platform key (tenant unknown before parse); 'split' | 'invalid'
                                         -- 'invalid': headers + 1 KB sample only, 1 in 100, rate-limited
  PRIMARY KEY (id, received_at)
)
```

Stats (triggered, completed, failed, ...) are rolled up every minute from `run` on the read replica. No counter row is updated per run, so a viral automation has no hot row.

## 6. Automation definition (JSON)

Schema (abridged; the validator enforces the full JSON Schema plus graph checks):

```text
definition := {
  schema_version: 1,
  trigger: {
    type: 'comment_received' | 'message_received',
    posts: 'any' | [post_id, ...],                    // comment trigger only
    include_replies: bool = false,                    // replies to comments
    match: { type: 'keyword', any: [string], exclude?: [string], mode: 'contains'|'word'|'exact' }
         | { type: 'any_text' }
         | { type: 'intent', label: string, examples: [string], min_confidence: number },
    reentry: 'once_per_post' | 'once_per_contact' | 'every_comment' = 'once_per_post'
  },
  vars?: { name: json },                              // constants, e.g. links
  start: step_id,
  steps: { step_id: { type: step_type, ...config, on: { outcome: step_id } } }
}

// a question (wait_for_reply) config
question := {
  field: string,                                      // contact field it fills, e.g. 'email'
  check: { type: 'email' }
       | { type: 'choice', options: [{ value: string, title: string }] }   // also the buttons
       | { type: 'number', min?: number, max?: number }
       | { type: 'free_text', max_len?: number, pattern?: string },
  skip_if_known: bool = true,                         // field on file -> outcome `captured` at once
  timeout: duration,
  reprompt?: { text: string, max: int = 2 }
}
```

The interpreter (rules or LLM) is a tenant setting, not part of the definition: the same version runs with either ([ADR 0024](../decisions/0024-independent-runs-open-questions.md)).

Graph checks: `start` exists; every `on` target exists; every success outcome (`next`, `captured`, named branches) is wired; failure outcomes may stay unwired (see below); every cycle passes through a wait step (so a loop needs a new contact event or timer) and each step has a visit cap (default 10); every path reaches `end`; `requires` capabilities are in the channel's list; window checks ([ADR 0016](../decisions/0016-window-aware-validation.md)).

The "pricing" example is the JSON in [README §4](../../README.md#the-automation-definition), plus `"schema_version": 1` and `"include_replies": false` (the defaults). Notes on it:
- `"posts": "any"` matches the assignment ("any Instagram post").
- `mode: "word"` avoids `price` matching `pricey`; Blotato uses substring ([GUIDE](https://help.blotato.com/web-app-features/dm-automations)). Customers can pick `contains`.
- Unwired failure outcomes end the run with a default status: `failed` -> `failed`, `undeliverable` -> `expired` (`window_closed` for a DM, `reply_window_passed` for a private reply), `invalid` -> `failed` (`invalid_input`), `timeout` -> `expired`. Reaching `end` -> `completed`.
- The accepted email is saved on the contact by the engine (no `set_contact_field` step needed), and answers every open question that asks `email`, in any run of this contact.
- `skip_if_known` skips the wait when the email is on file. The private reply still asks for it, so a variant adds a `branch` on `contact.email` before `ask_email` and sends the link at once.

## 7. Versioning

| Thing | Rule |
|---|---|
| Automation version | Immutable. Runs pin `version_id`. Publish never changes running runs. |
| Definition format | `schema_version`. Old versions are read through upcasters (pure functions vN -> vN+1) at load. Stored JSON is never rewritten. |
| Step type code | A step type change that alters behaviour for existing configs gets a new step type version (`send_dm@2`). Old runs keep `@1`. |
| DB schema | Expand-and-contract migrations. Workers of version N and N+1 run side by side during deploys. |
| Engine code | `run.semantics_rev` stamped at creation; `advance` branches on it for customer-visible changes; `state_v` + upcasters for `step_state`; unknown rev -> roll back and leave the row ([ADR 0015](../decisions/0015-version-pinning-edit-archive.md)). |

## 8. Retention and PII

| Data | PII | Retention | Deletion |
|---|---|---|---|
| `webhook_delivery.body_enc` | message text, usernames (encrypted, platform key) | 72 h | drop partition; deletion requests are met by this retention |
| `inbox` (done) | message text (encrypted) | 24 h | batch delete |
| `inbound_dedupe` | IDs only | 7 days | batch delete |
| `outbox` (terminal) | DM text | 30 days | batch delete |
| `run` | captured vars (encrypted) | 90 days after end (configurable per plan) | batch delete |
| `run_log` | masked text excerpts | 30 days in Postgres, then object storage to 90 days | drop partition |
| `run_claim` | IDs only (keys hold `contact_id`) | 7 / 180 days | batch delete |
| `contact.fields_enc` (email) | yes | until tenant deletes, contact asks, or account disconnects + 30 days | purge + crypto-shred |
| Message on Meta `is_deleted` | yes | immediate | purge text from run log, inbox, outbox; `webhook_delivery` within 72 h by retention ([Meta research §9](../research/meta-platform-constraints.md)) |

- Tenant deletion: destroy the tenant data key (crypto-shred), then delete rows in the background.
- Run log stores masked values (`j***@example.com`) for display. The clear value is only in `contact.fields_enc` and `run.vars_enc`.
- Contact data-deletion request (Meta data-deletion callback, or the tenant's API call). Crypto-shred is per tenant, so for one contact we delete rows, in one job per contact:

| Table | Action |
|---|---|
| `contact` (+ `contact_alias` in phase 2) | delete the row (`fields_enc`, username) |
| `run` | cancel all its active runs; null `vars_enc`, `step_state` on all its runs |
| `outbox`, `inbox` | cancel pending rows; null `payload_enc` |
| `run_log` | delete rows of its runs (all partitions) |
| `run_claim` | delete keys that hold its `contact_id` (re-entry is then reset; acceptable) |
| `pool_item` | keep the claim (so the code is not reissued); drop the link to the contact |
| `webhook_delivery`, backups | age out in 72 h and 35 days (our choice), stated in the privacy policy |

- Then we send the tenant a `contact.deleted` webhook with the contact ID. We cannot delete the tenant's CRM copy: the tenant is most likely the controller there and must delete it (controller/processor roles need legal review).
- Data minimisation: we save a field only when an open question asks for it. "Capture emails from any DM" is not offered ([GDPR Art. 5(1)(c)](https://eur-lex.europa.eu/eli/reg/2016/679/oj), data minimisation). The LLM interpreter (v1.1) gets only the uninterpreted messages of one batch and the open questions, never the contact fields.
