# Debugger walkthrough

Follow one comment through the whole system in the VS Code debugger, then break it on purpose.
Line numbers are for the current code; if they drift, search for the function name.
Keep the [end-to-end sequence diagram](../README.md#6-one-run-end-to-end) open beside the code: Part A follows its steps.

## 0. Setup (once)

1. `cd mock && docker compose up -d` (Postgres on port 55432).
2. Open the **repo root** in VS Code. Run "Developer: Reload Window" once so Pylance picks up `.vscode/settings.json`.
3. Run and Debug panel -> **Mock: step through pricing story** (`mock/step_through.py`).

Debug Console helpers (available while paused in `step_through.py`):

| Type | Shows |
|---|---|
| `show()` / `show("outbox")` | committed rows of all tables / one table |
| `meta.sent()` | every call FakeMeta received |
| `clock.now()`, `clock.advance(seconds=9)` | the fake clock |
| `engine.run_once()`, `sender.run_once()` | run one transaction by hand |
| `writer.write(message_event("U1", "hi", clock.now()))` | inject a DM |

`show()` uses its own connection, so it sees only **committed** rows. Pause inside a transaction and call
`show()`: you see the old state. That is transaction isolation in practice.

## 1. The map: who calls whom

```
step_through.py
 ├─ InboxWriter.write              ingest.py:17          webhook -> dedupe + contact + inbox row
 ├─ Engine.run_once                engine.py:63          ONE transaction:
 │   ├─ inbox.claim_due_conversation   db/repository.py:188   FOR UPDATE OF contact SKIP LOCKED
 │   └─ _Drain(...).apply_due_rows     engine.py:105
 │       └─ _apply (per row)           engine.py:112
 │           ├─ _decide -> route()     engine.py:125 -> domain/route.py:65      PURE
 │           ├─ _advance -> advance()  engine.py:196 -> domain/advance.py:73    PURE
 │           └─ _save                  engine.py:212         run + outbox + timers + log
 └─ Sender.run_once                sender.py:45
     ├─ sweep                          sender.py:58          leases -> ambiguous; stale best-effort -> expired
     ├─ claim                          sender.py:65          tx 1: row + lane token + new claim_id
     ├─ call                           sender.py:87          NO transaction: FakeMeta
     └─ record                         sender.py:99          tx 2: fenced UPDATE (repository.py:520)
```

Rule of thumb: everything under `domain/` is pure. If you step into `route()` or `advance()`, nothing you see
touches the database. All SQL is in `db/repository.py`.

## 2. Part A: the happy path, step by step

Set these breakpoints first:

| Where | Why |
|---|---|
| `step_through.py` every line marked `# BREAK` | pause between transactions |
| `engine.py:68` (`claim_due_conversation`) | the conversation lock |
| `domain/advance.py:80` (`match wake:`) | the state machine entry |

Then press F5 and follow the steps.

### A1. Ingest (T0)
Paused at the first `# BREAK`. `show("inbox")` -> one `comment` row, `state = pending`.
Step back: `ingest.py:17`. Note that ingest makes no decision. It only stores, and dedupes on the comment ID.

### A2. Engine starts the run (T1)
Continue. You stop at `engine.py:68`.
- Step over. `contact_id` is Jane's contact. Her row is now locked until this transaction ends.
- Step into `_Drain(...)` (engine.py:72): it loads due rows, active runs, uninterpreted messages. This is the
  per-transaction state. Nothing survives on `Engine` after `run_once` returns.
- You stop in `advance()` at `domain/advance.py:80` with `wake = Triggered()`. Step into `_enter` (advance.py:181):
  the first step is `private_reply`, so `_emit` (advance.py:239) adds a `Send` effect and `_start_wait` an
  `EffectWait`. Inspect `d.run.wait` and `d.effects`. This is the whole decision. Nothing is written yet.
- Step out to `_save` (engine.py:212): the effects become outbox and timer rows.
- At the next `# BREAK`: `show()` -> run `active`, `wait_kind = effect`; outbox `private_reply` `pending`.

### A3. Sender sends the private reply (T2-T3)
Add breakpoints at `sender.py:65` (claim), `sender.py:87` (call), `sender.py:99` (record). Continue.
- `claim`: a lane token is taken, `claim_id` is a fresh UUID, the row becomes `sending`. Committed.
- `call`: no transaction is open. Debug Console: `show("outbox")` -> `sending`.
- `record`: step into `outbox.record` (repository.py:520). Look at `WHERE ... AND claim_id = %(cid)s`. That is
  the fencing token. Then an `effect_result` row goes into the inbox for the engine.

### A4. Engine opens the question (T4)
Continue to `advance.py:80` with `wake = EffectResult(...)`. Step into `_on_effect_result` (advance.py:101):
`ok` -> `_exit` -> next step `ack` (public reply, best effort) -> next step `ask` -> `_open_question`
(advance.py:251): a `ReplyWait` for field `email` with a 72 h deadline and a deadline timer.
`show("run")` -> `wait_kind = reply`, `wait_field = email`.

### A5. Jane types, the settle timer moves (T6-T7)
Continue to the `# BREAK` after the two messages. `show("inbox")`: the messages are `done` but not interpreted,
and one `settle` row is due 8 s after the last message. `engine.run_once()` in the Debug Console returns `False`:
the settle row is not due yet.

### A6. Settle fires: interpretation (T7b)
Add a breakpoint at `domain/route.py:133` (`_route_settle`). Continue.
- `batch` holds both messages. `questions` holds one open question (email).
- Step into `interpret` (domain/interpret.py:21). The rules interpreter finds `jane@x.com` in the batch, and
  `check_value` accepts it.
- Back in `_route_settle`: `rd.fields = {'email': ...}` and one `Answered` delivery to R1. "sure" caused no reprompt.
- Then `advance.py:125` (`Answered`). The deadline rule is at advance.py:127: the answer counts because its
  Meta timestamp is before `wait.deadline`.
- `show("contact")` -> `fields = {'email': 'jane@x.com'}`.

### A7. Link DM and end (T8-T9)
Continue to the end. `show()` -> run `completed`; `meta.sent()` -> 3 calls: private reply, public reply, link DM.

## 3. Part B: break it on purpose (debug single tests)

Use **Mock: debug one test (-k)** and type the name fragment. Put the listed breakpoints first.

| Type at the prompt | What you will see | Breakpoints |
|---|---|---|
| `sender_crash_after_call` | Crash after Meta accepted the DM. Row stays `sending` -> sweep makes it `ambiguous` -> re-claim runs `lookup` -> `sent`. Jane gets exactly one DM | `sender.py:54` (crash point), `sender.py:58` (sweep), `sender.py:87` (lookup branch) |
| `stale_sender` | Two claims on one row. The new claim wins; the old sender's write matches 0 rows | `repository.py:520`; watch `cur.rowcount` |
| `engine_crash_before_commit` | Crash at the end of the engine transaction. Everything rolls back; the retry produces one run, not two | `engine.py:76`, then `engine.py:68` on the retry |
| `two_answers_in_one_message` | "jane@x.com, size M" with two open questions. One batch; email -> run A, `M` -> run B | `route.py:133`; inspect `questions`, `accepted`, `rd.deliveries` |
| `one_email_answers_two` | Two runs ask for `email`. One message answers both (loop at route.py:145) | `route.py:145` |
| `flurry` | Three messages within seconds -> one settle batch -> no reprompt | `engine.py:113` (settle re-check), `route.py:133` |
| `refusal_reprompts` | No email in the batch -> only the newest question reprompts; after 2 -> `invalid` | `route.py:153`, `advance.py:137` |
| `reply_sent_before_deadline` | Reply with a timestamp before the deadline, processed after it -> still captured | `advance.py:127` |
| `duplicate_concurrent_webhooks` | Two threads write the same webhook. The unique key lets one through | `ingest.py:17` |
| `private_reply_bucket_backlog` | 750/h bucket empty -> rows wait -> deadline -> `expired`, no public reply | `sender.py:65`, `advance.py:115` |
| `poison_row` | A row that always throws: attempts 1..5, backoff, then `dead` | `engine.py:82` (`record_failure`) |
| `many_workers` | 8 engine threads on ~500 events. Hard to step; use a conditional breakpoint `contact_id == 1` at `engine.py:68` | `engine.py:68` |

## 4. Questions to answer while you step

1. In A2, why does `_Drain` read the rows only after the claim statement? (Hint: snapshots, 05 §3.)
2. In A3, what would break if `call` ran inside the claim transaction?
3. In `stale_sender`, what stops the old sender: the lease, the `claim_id`, or the row state?
4. In `two_answers`, what happens if both questions were `free_text`?
5. Where would an LLM interpreter plug in, and which line validates its output?
