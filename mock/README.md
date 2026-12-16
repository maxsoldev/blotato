# Mock: the design in code

A small Python + Postgres mock of the comment-to-DM design in the [root README](../README.md).
It is a tool to see the design work and to prove the tricky cases. It is not production code.

## Run it

```bash
cd mock
docker compose up -d          # Postgres 16 on host port 55432
uv run pytest -q              # 44 tests, about 4 s
uv run python demo.py         # the "pricing" story as a timeline
docker compose down           # when done
```

Each test resets the `public` schema and loads [`schema.sql`](./schema.sql). Set `MOCK_DSN` to use another database.

## Checks

```bash
uv run ruff format . && uv run ruff check . && uv run pyright && uv run pytest -q
```

Ruff and pyright are set in [`pyproject.toml`](./pyproject.toml). Pyright is `strict` for `blotato_mock/domain/` and `ports.py`, `standard` for the rest. The repo-root `pyrightconfig.json` extends this file, so VS Code at the repo root uses the same settings. The same checks run as local hooks in the repo-root `.pre-commit-config.yaml`.

## Modules and the doc sections they implement

Read in this order: `domain/model.py`, `domain/advance.py`, `domain/route.py`, then `engine.py` and `sender.py`.

| Module | What it is | Doc section |
|---|---|---|
| `domain/model.py` | Values: the automation definition (TypedDicts), `Run` and its `Wait` (`EffectWait` or `ReplyWait`), wake events, effects, inbox events, `Conversation`, `OpenQuestion` | [README §4](../README.md#4-data-model), [04 §6](../docs/design/04-data-model.md#6-automation-definition-json) |
| `domain/advance.py` | Pure `advance(run, wake, ctx) -> Decision`: steps, outcomes, effect keys, waits and their timers, window guard | [README §2](../README.md#the-two-pure-functions), [05 §5](../docs/design/05-execution-model.md#5-timers) |
| `domain/route.py` | Pure `route(conversation, event, ctx) -> RouteDecision`: trigger match, messaging window, settle batch, answers and reprompts | [05 §6](../docs/design/05-execution-model.md#6-inbound-correlation-routing), [ADR 0024](../docs/decisions/0024-independent-runs-open-questions.md) |
| `domain/interpret.py` | `interpret` (call the port, then our check), the rules interpreter, `extract`, `check_value` | [05 §6](../docs/design/05-execution-model.md#6-inbound-correlation-routing) |
| `domain/automations.py` | Example automations: pricing (A1), guide (A2), shirt size (A3) | [04 §6](../docs/design/04-data-model.md#6-automation-definition-json) |
| `ports.py` | `Clock`, `Gateway` (the ChannelGateway), `Interpreter` protocols; `RemoteEffect`, `GatewayResult` | [ADR 0003](../docs/decisions/0003-functional-core-ports.md) |
| `db/connection.py` | Connect, reset the schema | [06 §11](../docs/design/06-reliability-concurrency.md#11-verification-invariants-simulation-drills) |
| `db/repository.py` | All SQL, one class per table (`Inbox`, `Outbox`, `Runs`, `RunClaims`, `Contacts`, `SendLanes`, ...). Rows leave as domain values or small row dataclasses | [04 §3-5](../docs/design/04-data-model.md#3-runtime-tables) |
| `ingest.py` | `InboxWriter`: dedupe + contact upsert + inbox row, one transaction | [05 §3](../docs/design/05-execution-model.md#3-unit-of-work), [ADR 0006](../docs/decisions/0006-webhook-ingest.md) |
| `engine.py` | Engine worker: claim a conversation (`FOR UPDATE OF c SKIP LOCKED`); a per-transaction `_Drain` applies due rows in `order_ts` order, `route` then `advance`, writes run/outbox/timers/log; fenced `done`; backoff and `dead` | [05 §3](../docs/design/05-execution-model.md#3-unit-of-work), [06 §6-7](../docs/design/06-reliability-concurrency.md#6-retries-backoff-jitter) |
| `sender.py` | Sender worker: T-claim (random `claim_id`, token bucket, one DM in flight), call outside a tx, fenced T-record, ambiguous policy with `lookup`, sweeper | [05 §3](../docs/design/05-execution-model.md#3-unit-of-work), [06 §3](../docs/design/06-reliability-concurrency.md#3-idempotency-and-ambiguous-outcomes-per-effect-kind) |
| `workers.py` | `Worker` protocol, `run_until_idle`, the worker loop, named crash points | [06 §11](../docs/design/06-reliability-concurrency.md#11-verification-invariants-simulation-drills) |
| `testing/fakes.py` | `FakeClock`, `FakeMeta` (Gateway), `FakeLlmInterpreter` (Interpreter) | [06 §11](../docs/design/06-reliability-concurrency.md#11-verification-invariants-simulation-drills) |
| `testing/events.py` | Webhook event builders | |
| `schema.sql` | Subset of the runtime and queue tables, with the partial unique indexes | [04 §3-5](../docs/design/04-data-model.md#3-runtime-tables) |

Names follow the design docs: inbox, outbox, run, wait, contact, route, advance, engine, sender, `claim_id`, open question, settle.

Crash points: `engine.before_commit`, `sender.after_call_before_record`. A test arms one with `crash.arm(name)`; the worker raises `Crash` there, like a process that dies.

## Code design

| Rule | Where you see it |
|---|---|
| Functional core, imperative shell | `domain/` has no DB, no clock reads, no I/O, no randomness. The engine and sender read, call the core, write |
| Deep modules, information hiding (Ousterhout, *A Philosophy of Software Design*) | Only `db/repository.py` knows table names, SQL and the JSON layout of `inbox.meta`. Callers say `inbox.close(row_id, "done")`, not `UPDATE ...` |
| Define errors out of existence (Ousterhout) | A wait is `EffectWait` or `ReplyWait`, each with a non-null deadline; wake and inbox events are one class per kind. No "kind string + optional fields" to check |
| No flag arguments, intention-revealing names (*Clean Code*) | `CRITICAL[kind]` decides critical vs best effort; names come from the design docs |
| No hidden state across a unit of work | `Engine` keeps only its config; all state of one transaction lives in a `_Drain` |
| Explicit dependencies | Ports are `typing.Protocol`; workers get them in the constructor |
| Comments say why | Docstrings only in tricky places, at most 5 lines |

## Simplified vs the design

| Design | Mock | Why it is enough here |
|---|---|---|
| Send lanes with lease, pre-debit, `lease_epoch`, breakers, volume guard | One token-bucket row per (account, rate class), debited in T-claim; no breaker | Shows the backlog and the "no send after `expires_at`" rule |
| Throttle pauses the whole lane | Throttle backs off only that row (no attempt used) | Same outcome for one row |
| LLM interpreter is an `llm_call` effect; result is a stored `interpreted` inbox row | Interpreter port called in the transaction; fake returns canned proposals; failure falls back to rules | Shows "the LLM proposes, our check decides" |
| `wait_for_reply` step | `ask` step (field, check, optional prompt text) | Same semantics |
| Automation versions are JSON, validated on publish | Python dicts typed as `TypedDict`s; pyright checks them, nothing checks them at runtime | The examples are fixed code |
| ISO 8601 durations | `timeout_s`, `max_reply_delay_s` in seconds | Less parsing code |
| Tenant, encryption, `channel_account` table | `account` text key, plain JSON | Not what the mock proves |
| Echoes, swipe-replies, postbacks, bypass (`window_opened`), human takeover, opt-out | Not built | Scope cut |
| Re-arm a DM's deadline when the window moves later | Not built | Scope cut |
| Sweeper is a housekeeper role | Each sender sweeps before it claims | One fewer worker |
| Reconciler, HTTP API, MCP, regions, partitioning, metrics | Not built | Scope cut |

## Test cases

| File | Case |
|---|---|
| `test_core.py` | trigger emits private reply; ok -> public reply + open question (timer at deadline + grace); private reply terminal / expired / expired_unknown (no public reply; start key released or kept); stale timer, effect result, answer are no-ops; answer after deadline = timeout first; 2 reprompts get 2 keys, 3rd = `invalid`; deadline kept across reprompts; known field skips question; DM outside window = `window_closed`; rules interpreter table (email anywhere, refusal, email + choice, choice title, same-kind conflict -> newest); one email answers two questions; nothing accepted -> reprompt only newest; settle holds while a DM is in flight; own comment ignored; word mode; LLM value must pass our check, LLM failure -> rules |
| `test_flows.py` | pricing happy path (1 private reply, then 1 public reply, then 1 link; email on contact); flurry of 3 messages = 1 batch, no reprompt; refusal -> 2 reprompts -> `invalid`; email + size in one message for two runs; one email answers two open questions; second run skips known field; deadline timeout -> `expired`; reply with a timestamp before the deadline, processed after it, wins (grace) |
| `test_failures.py` | duplicate webhook; 8 concurrent duplicate deliveries -> 1 row; repeat comment on same post -> no run (re-entry), other post -> run; engine crash before commit -> retried, no duplicate; sender crash after call -> `ambiguous` -> `lookup` -> no second DM; stale sender refused by `claim_id`; 429 -> backoff -> success; private reply rejected -> run failed, no public reply, start key released; 750/h bucket backlog -> deadline -> `expired (reply_window_passed)`; own comment ignored; poison row -> `dead` after 5, conversation goes on |
| `test_concurrency.py` | 8 engine + 4 sender threads, 470 deliveries (50 users, every event twice): 1 run per (automation, contact, post), 1 trigger claim per comment, all runs completed, never 2 DMs in flight per contact (DB sample + FakeMeta), no pending rows left, each effect key delivered once |
