-- Mock schema: a subset of docs/design/04-data-model.md §3-§5.
-- Simplified: no tenant, no encryption, account is a text key, automations live in Python.

CREATE TABLE contact (                       -- one row per conversation; the engine lock target
  id bigserial PRIMARY KEY,
  account text NOT NULL,
  platform_user_id text NOT NULL,
  username text,
  fields jsonb NOT NULL DEFAULT '{}',        -- contact fields: accepted answers, shared by all runs
  window_expires_at timestamptz,             -- last inbound message + 24 h
  UNIQUE (account, platform_user_id)
);

CREATE TABLE run (
  id uuid PRIMARY KEY,
  account text NOT NULL,
  contact_id bigint NOT NULL REFERENCES contact (id),
  automation_id text NOT NULL, version int NOT NULL,
  comment_id text, post_id text, comment_at timestamptz, start_key text,
  status text NOT NULL,                      -- active | completed | failed | expired | cancelled
  end_reason text,
  step_id text NOT NULL, visits jsonb NOT NULL, effect_seq int NOT NULL,
  wait_kind text,                            -- effect | reply (reply = open question)
  wait_seq int NOT NULL, wait_since timestamptz, wait_field text,
  wait_deadline timestamptz, wait_effect_key text,
  step_state jsonb NOT NULL,
  created_at timestamptz NOT NULL, updated_at timestamptz NOT NULL, ended_at timestamptz
);
CREATE INDEX run_active_by_contact ON run (contact_id) WHERE status = 'active';

CREATE TABLE run_claim (                     -- I3 (one run per comment) and the re-entry rule
  claim_key text PRIMARY KEY,
  run_id uuid NOT NULL,
  created_at timestamptz NOT NULL
);

CREATE TABLE inbound_dedupe (                -- idempotent receiver
  account text NOT NULL, dedupe_key text NOT NULL, first_seen_at timestamptz NOT NULL,
  PRIMARY KEY (account, dedupe_key)
);

CREATE TABLE inbox (                         -- all wake events; timers are future rows
  id bigserial PRIMARY KEY,
  account text NOT NULL, platform_user_id text NOT NULL,   -- conversation key
  kind text NOT NULL,                        -- comment | message | settle | timer | effect_result
  run_id uuid, wait_seq int,
  order_ts timestamptz NOT NULL,             -- platform ts; deadline for reply timers; first message for settle
  due_at timestamptz NOT NULL,
  priority smallint NOT NULL DEFAULT 5,
  meta jsonb NOT NULL DEFAULT '{}',
  text text,
  interpreted_at timestamptz, used_by text,  -- message rows only
  state text NOT NULL DEFAULT 'pending',     -- pending | done | ignored | dead
  attempts int NOT NULL DEFAULT 0, last_error text,
  created_at timestamptz NOT NULL
);
CREATE INDEX inbox_due ON inbox (priority, due_at) WHERE state = 'pending';
CREATE INDEX inbox_conv ON inbox (account, platform_user_id, order_ts) WHERE state = 'pending';
CREATE UNIQUE INDEX inbox_one_settle ON inbox (account, platform_user_id)
  WHERE kind = 'settle' AND state = 'pending';
CREATE INDEX inbox_uninterpreted ON inbox (account, platform_user_id, order_ts)
  WHERE kind = 'message' AND interpreted_at IS NULL;
CREATE INDEX inbox_timer ON inbox (run_id, wait_seq) WHERE kind = 'timer' AND state = 'pending';

CREATE TABLE outbox (                        -- remote effects; also the sender's queue
  id bigserial PRIMARY KEY,
  effect_key text NOT NULL UNIQUE,
  account text NOT NULL, contact_id bigint NOT NULL REFERENCES contact (id), run_id uuid,
  kind text NOT NULL,                        -- private_reply | public_reply | send_dm
  rate_class text NOT NULL,
  critical bool NOT NULL, first_message bool NOT NULL DEFAULT false,
  payload jsonb NOT NULL,
  priority smallint NOT NULL DEFAULT 5,
  not_before timestamptz NOT NULL, expires_at timestamptz NOT NULL,
  state text NOT NULL,                       -- pending | sending | ambiguous | sent | failed | expired | dead
  attempt int NOT NULL DEFAULT 0,
  claim_id uuid, claimed_at timestamptz, lease_until timestamptz,   -- claim_id = fencing token
  platform_ref text, last_error text,
  created_at timestamptz NOT NULL, sent_at timestamptz
);
CREATE INDEX outbox_ready ON outbox (priority, id) WHERE state IN ('pending', 'ambiguous');
CREATE INDEX outbox_contact ON outbox (contact_id);
CREATE UNIQUE INDEX outbox_one_dm_in_flight ON outbox (contact_id)    -- I2
  WHERE kind IN ('private_reply', 'send_dm') AND state IN ('sending', 'ambiguous');

CREATE TABLE send_lane (                     -- simplified lane: a token bucket, no lease, no breaker
  account text NOT NULL, rate_class text NOT NULL,
  capacity numeric NOT NULL, refill_per_s numeric NOT NULL,
  tokens numeric NOT NULL, refilled_at timestamptz NOT NULL,
  PRIMARY KEY (account, rate_class)
);

CREATE TABLE run_log (
  id bigserial PRIMARY KEY, run_id uuid, at timestamptz NOT NULL, line text NOT NULL
);
