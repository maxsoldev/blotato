# Comment-to-DM automations: backend design for Blotato

**Read this first (about 15 minutes).** It is the answer to the [assignment](docs/assignment-statement.md): architecture,
data model, execution model, reliability and concurrency, one run end to end, and what I did myself vs with AI. Each section
links to the detailed docs and decisions (ADRs). A runnable Python + Postgres mock with 44 tests proves the tricky parts ([mock/](mock/README.md)).

**Contents:** [1 Problem](#1-the-problem) · [2 Architecture](#2-architecture) · [3 Key decisions](#3-key-decisions-and-why) ·
[4 Data model](#4-data-model) · [5 Execution model](#5-execution-model-what-moves-a-run) · [6 One run end to end](#6-one-run-end-to-end) ·
[7 Two flows at once](#7-two-flows-at-once) · [8 Reliability and concurrency](#8-reliability-and-concurrency) · [9 Scale](#9-scale) ·
[10 Extensibility](#10-extensibility) · [11 vs Blotato today](#11-how-this-differs-from-blotatos-current-product) ·
[12 Evidence](#12-how-we-know-it-works-and-what-is-still-open) · [13 How the design evolved](#13-how-the-design-evolved) ·
[14 Human vs AI](#14-what-i-did-and-where-i-used-ai) · [Repository map](#repository-map)

---

## 1. The problem

A creator says: _"When someone comments **pricing** on any of my posts: reply 'Sent you a DM!', DM them asking for their
email, wait for the answer, then DM them the pricing link."_

The flow is four steps. The hard parts are around it:

- **Runs wait for days** for a human to answer, and there can be millions of them at once.
- **A viral post** brings tens of thousands of comments in an hour, while Meta allows only 750 private replies per hour per account.
- **Workers crash, webhooks repeat or never arrive, networks time out** in the middle of a send.
- **People type like people:** "hey" … "sure" … "jane@x.com", or "I won't tell you", or two answers in one message.
- We must **never lose a lead, never DM someone twice by mistake, and never let one creator slow down the others.**

### The platform rules that shape the design

The assignment says the platform layer (receive, reply, send) already exists. Four channel rules still change the
automation itself. The engine reads them as data: one versioned channel-rules record per (channel, login type), so no
engine code holds a Meta constant.

| Channel rule (Meta values)                                    | What it forces in the design                                                                         |
| ------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------- |
| Webhooks arrive **at least once, unordered, sometimes never** | dedupe on platform IDs; order-tolerant logic; a reconciler that polls for missed comments            |
| **One private reply per comment**, within 7 days              | the first DM _is_ the private reply; it carries the first question                                   |
| Normal DMs only **within 24 h of the user's last message**    | waits and follow-ups are checked against the window, at publish time and at send time                |
| **750 private replies per hour per account**                  | a per-account send lane with a rate limit, a backlog with deadlines, a visible delay for the creator |

Deep Meta integration details (error codes, IDs, signatures) are in [appendix A](docs/design/appendix-a-meta-details.md).

---

## 2. Architecture

**Three tables, two workers, two pure functions.** Everything that happens is a row in `inbox`. Everything we must do is a
row in `outbox`. Workers move rows between them. A crash anywhere loses nothing: the row stays and the next worker takes it.

```mermaid
flowchart TB
    Creator([Creator or AI agent])
    Jane([Jane on Instagram])
    Meta@{ shape: cloud, label: "Meta / Instagram" }

    subgraph Backend["Our backend"]
        direction TB
        API[Automation API / MCP] --> Defs[(automation versions)]
        Ingest[Ingest<br/>verify, dedupe, store]
        Rec[Reconciler<br/>polls missed comments]
        Inbox[(inbox<br/>events + timers)]
        Engine@{ shape: procs, label: "Engine workers<br/>route + advance" }
        State[(contact + run)]
        Outbox[(outbox)]
        Sender@{ shape: procs, label: "Sender workers<br/>per-account lanes" }

        Ingest --> Inbox
        Rec --> Inbox
        Inbox -->|1 claim one conversation| Engine
        Defs -.-> Engine
        Engine <-->|2 load + save state| State
        Engine -->|3 things to do| Outbox
        Engine -.->|timers = future rows| Inbox
        Outbox -->|4 claim, rate limit| Sender
        Sender -.->|5 results| Inbox
    end

    Creator -->|create, publish| API
    Jane <-->|comments, DMs| Meta
    Meta -->|webhooks| Ingest
    Rec -.->|poll| Meta
    Sender -->|API calls| Meta

    style Backend fill:#5a8cff14,stroke:#7a8fb8
```

Shapes: cylinders are Postgres tables, stacked boxes are pools of workers, the cloud is the external platform.

### Components

| Component                | Job                                                                                                                                          | Scales by                                  |
| ------------------------ | -------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------ |
| **Automation API / MCP** | Create, validate, dry-run and publish automations. Each publish is an immutable version. AI agents use the same API.                         | stateless replicas                         |
| **Ingest**               | Verify the webhook, store it, dedupe on the platform ID, create the contact if new, answer 200. **No business logic.**                       | stateless replicas                         |
| **Reconciler**           | Poll Meta for recent comments whose webhook never came. Writes through the same function as ingest, so nothing doubles.                      | one per shard                              |
| **Engine workers**       | Poll `inbox`; lock one conversation; call `route()` and `advance()`; write the new state, the outbox rows and the timers in one transaction. | add workers (8-16 at the design peak)      |
| **Sender workers**       | Poll `outbox`; take a token from the account's send lane; call Meta outside any transaction; record the result with a fencing token.         | add workers; lanes keep per-account limits |
| **Postgres**             | Store, queue and timer wheel in one place: one primary, a synchronous standby, a read replica.                                               | scale up, then shard by channel account    |

### The two pure functions

- **`route(conversation, event)`**: decides _who_ gets an event: which automation a comment starts, which run a button tap
  belongs to, which open questions a batch of typed messages answers.
- **`advance(run, event)`**: the state machine of one run: given its state and an event, returns the new state and a list of effects ("send this DM", "set a timer").

They make no database or network calls. The engine does the I/O around them. So every product rule is a plain table test,
and a new step type is a new case in `advance()`, with no engine change ([ADR 0003](docs/decisions/0003-functional-core-ports.md)).

---

## 3. Key decisions (and why)

| #   | Decision                                                                                                                                                                                    | Why                                                                                                                                                                             | Details                                                                                                                                                                        |
| --- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| 1   | **Automations are versioned data**: a trigger plus typed steps with named outcomes (`captured`, `timeout`, `invalid`...). Runs keep their version.                                          | Extensible without code changes; an edit never breaks a running conversation; AI agents can author it safely.                                                                   | [ADR 0001](docs/decisions/0001-declarative-automation-model.md), [0015](docs/decisions/0015-version-pinning-edit-archive.md)                                                   |
| 2   | **Deterministic engine; LLMs only as optional parts** (reply interpreter, extraction), never in control. Our checks validate every LLM value.                                               | Predictable, cheap, testable; an LLM failure falls back to rules.                                                                                                               | [ADR 0002](docs/decisions/0002-deterministic-engine-llm-as-step.md)                                                                                                            |
| 3   | **One Postgres as store, queue and timers.** No Kafka, no Temporal, no microservices.                                                                                                       | At this load (~360 row writes/s average, ~6,000/s peak) one database is enough, and one transaction can cover state + queue + timer. Each "not added" has a trigger to revisit. | [ADR 0005](docs/decisions/0005-postgres-store-queue-timers.md), [0004](docs/decisions/0004-own-state-machine-not-temporal.md), [0019](docs/decisions/0019-modular-monolith.md) |
| 4   | **The conversation is the lock.** Each engine transaction locks one contact row with `FOR UPDATE SKIP LOCKED`.                                                                              | Events of one person never race; other conversations run in parallel; locked ones are skipped, not waited on.                                                                   | [ADR 0007](docs/decisions/0007-conversation-serialization.md)                                                                                                                  |
| 5   | **Transactional outbox.** The engine never calls Meta; it writes "send X" in the same transaction as the decision.                                                                          | A crash can't lose the send or the decision. No network call inside a transaction.                                                                                              | [ADR 0010](docs/decisions/0010-transactional-outbox-awaited-effects.md)                                                                                                        |
| 6   | **Independent runs, answers on the contact.** A user can be in several flows. Typed messages wait 8 s for the user to pause, then go to an interpreter that assigns them to open questions. | No lost lead when one user triggers two automations; one email answers every question that asks for it.                                                                         | [ADR 0024](docs/decisions/0024-independent-runs-open-questions.md)                                                                                                             |
| 7   | **Per-account send lanes** with rate limits, deadlines and one DM in flight per contact.                                                                                                    | A viral account fills only its own lane; nothing is sent after its window.                                                                                                      | [ADR 0013](docs/decisions/0013-per-account-send-lanes.md), [0014](docs/decisions/0014-private-reply-backlog-policy.md)                                                         |

---

## 4. Data model

### The automation definition

An automation is data: one trigger and a graph of typed steps. Each step names where each outcome goes. The "pricing" example:

```json
{
  "trigger": {
    "type": "comment_received",
    "posts": "any",
    "match": { "type": "keyword", "any": ["pricing"], "mode": "word" },
    "reentry": "once_per_post"
  },
  "vars": { "pricing_url": "https://example.com/pricing" },
  "start": "ask_email",
  "steps": {
    "ask_email": {
      "type": "private_reply",
      "text": "Hi {{contact.username}}! Reply with your email and I'll send our pricing.",
      "on": { "next": "ack" }
    },
    "ack": {
      "type": "public_reply",
      "variants": ["Sent you a DM!", "Check your DMs!"],
      "on": { "next": "wait_email" }
    },
    "wait_email": {
      "type": "wait_for_reply",
      "field": "email",
      "check": { "type": "email" },
      "skip_if_known": true,
      "timeout": "PT72H",
      "reprompt": {
        "text": "Hmm, that doesn't look like an email. Can you send it again?",
        "max": 2
      },
      "on": { "captured": "send_link" }
    },
    "send_link": {
      "type": "send_dm",
      "text": "Thanks! Here is our pricing:",
      "buttons": [{ "type": "url", "title": "See pricing", "url": "{{vars.pricing_url}}" }],
      "on": { "next": "end" }
    },
    "end": { "type": "end" }
  }
}
```

The validator checks it at publish time: every outcome target exists, every path reaches `end`, every loop passes through a
wait, and every wait fits the channel's windows. Unwired failure outcomes end the run with a default status (`timeout` →
`expired`, `invalid` → `failed`). Full schema: [04 §6](docs/design/04-data-model.md#6-automation-definition-json).

### The core tables

| Table                | One row is                                 | Key columns                                                                                                           | Why it exists                                   |
| -------------------- | ------------------------------------------ | --------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------- |
| `automation_version` | one published definition                   | `automation_id`, `version`, `definition` (JSON)                                                                       | immutable; runs pin it                          |
| `contact`            | one user of one account (one conversation) | `channel_account_id`, `platform_user_id`, `fields` (email...), `window_expires_at`                                    | **the lock target**; answers shared by all runs |
| `run`                | one automation in progress for one contact | `status`, `step_id`, `wait_kind`, `wait_seq`, `wait_field`, deadline                                                  | where the run is; what it waits for             |
| `run_claim`          | one claim                                  | `claim_key` (primary key)                                                                                             | one run per comment; "once per post" re-entry   |
| `inbox`              | one thing that happened, or a timer        | `kind` (comment, message, tap, effect_result, timer, settle), `due_at`, `state`                                       | the only wake-up path; timers are future rows   |
| `inbound_dedupe`     | one platform event ID                      | `key` (unique)                                                                                                        | drops duplicate webhooks                        |
| `outbox`             | one thing to do                            | `kind`, `effect_key` (unique), `state` (pending, sending, sent, ambiguous, expired, failed), `claim_id`, `expires_at` | the decided-but-not-yet-done work               |
| `send_lane`          | one (account, call type)                   | tokens, rate, lease                                                                                                   | Meta's per-account limits                       |
| `run_log`            | one decision                               | `run_id`, `line`                                                                                                      | the run timeline the creator sees               |

Unique indexes enforce the key rules even against buggy code (§8). Full schema, indexes, retention, PII: [04](docs/design/04-data-model.md).

---

## 5. Execution model: what moves a run

- **No cron job and no waiting process.** Engine workers poll `inbox` every 200 ms for a due row on an unlocked conversation.
  A run moves only when a row for its conversation becomes due: a new event, a send result, or a timer.
- **Timers are rows.** "Wait 72 h for the email" writes an `inbox` row with `due_at = now + 72 h`. A waiting run costs one row and holds no worker.
- **One engine transaction** = claim one conversation → read its due rows → `route()` → `advance()` for each affected run → write state, outbox rows and timers → mark the rows done → commit. All or nothing.
- **Steps that don't wait run in one go.** `advance()` keeps going until a step must wait for a send result, a reply or a timer.
- **The sender** claims an outbox row (transaction 1), calls Meta (no transaction), records the result fenced on its `claim_id` (transaction 2), and reports back through `inbox`.

### The life of a run

A run is always waiting for exactly one thing: the result of a send, a reply, or a timer. Every wait has a deadline, so no
run can wait forever.

```mermaid
stateDiagram-v2
    [*] --> waiting_send: trigger matched
    waiting_send --> waiting_reply: sent, next step asks a question
    waiting_send --> waiting_send: sent, next step sends again
    waiting_reply --> waiting_send: answer accepted, or reprompt
    waiting_send --> completed: reached end
    waiting_send --> failed: send failed for good
    waiting_send --> expired: deadline passed before sending
    waiting_reply --> expired: no answer before the deadline
    waiting_reply --> failed: invalid after the last reprompt
    completed --> [*]
    failed --> [*]
    expired --> [*]
```

Not drawn: any active run can also end `cancelled` (automation archived with "stop now", a human takes over the chat,
opt-out, account disconnected). Full lifecycle: [05 §2](docs/design/05-execution-model.md). How it runs in code: [mock walkthrough](mock/WALKTHROUGH.md).

---

## 6. One run, end to end

The "pricing" example from start to finish: every service, every table, every call. The same story row by row is the trace in
[05 §9](docs/design/05-execution-model.md#9-trace-the-pricing-example).

### How to read it

- **Symbols:** stick figure = the user; plain box = Meta; boundary = our edge service; circle with arrow = a worker; cylinder = a table.
- **Each shaded box is one database transaction.** Arrows into a table inside a box are writes, and the box commits them together. If a worker dies inside a box, nothing in it happened, and the rows it was working on are still there for the next worker.
- **Calls to Meta always happen between boxes, never inside one.** A slow Meta API never holds a database lock.
- **The engine never calls Meta, and the sender never decides.** The engine writes "send X" to `outbox`; the sender does it and reports back through `inbox`.
- **Every engine box starts with "lock Jane".** One conversation is handled by one worker at a time, so her events never race. Other users run in parallel on other workers.
- **No process waits for Jane.** Between steps 22 and 25 the run is only a row. The 72 h deadline is also only a row in `inbox` with a future `due_at`.
- **Counts:** about 13 short transactions and 3 Meta calls. Jane gets the link about 8 s after she types her email (the settle window).

```mermaid
sequenceDiagram
    autonumber
    actor Jane
    participant Meta as Meta (Instagram)
    participant Ingest@{ "type": "boundary", "alias": "Ingest" }
    participant Inbox@{ "type": "database", "alias": "inbox" }
    participant Engine@{ "type": "control", "alias": "Engine worker" }
    participant Contact@{ "type": "database", "alias": "contact + run" }
    participant Outbox@{ "type": "database", "alias": "outbox" }
    participant Sender@{ "type": "control", "alias": "Sender worker" }

    Note over Jane,Sender: Phase 1 - Jane comments, we answer privately
    Jane->>Meta: comments "Pricing?" on a reel
    Meta->>Ingest: webhook POST (comment C1)
    rect rgba(90, 140, 255, 0.15)
        Ingest->>Inbox: insert dedupe key comment C1 (drop if seen)
        Ingest->>Contact: create contact Jane if new
        Ingest->>Inbox: insert row comment, due now
    end
    Ingest-->>Meta: 200 OK

    loop every 200 ms
        Engine->>Inbox: any due row on an unlocked conversation?
    end
    rect rgba(90, 140, 255, 0.15)
        Engine->>Contact: lock Jane (FOR UPDATE SKIP LOCKED)
        Engine->>Inbox: read Jane's due rows
        Note over Engine: route() matches "pricing" -> start run R1<br/>advance() -> send private reply, wait for result
        Engine->>Contact: insert run R1 (waiting for send)
        Engine->>Outbox: insert private_reply "What's your email?"
        Engine->>Inbox: insert timer (send deadline) and mark comment done
    end

    rect rgba(90, 140, 255, 0.15)
        Sender->>Outbox: claim row (take rate token, new claim_id, state sending)
    end
    Sender->>Meta: send private reply to comment C1
    Meta->>Jane: DM "Hi! What's your email?"
    Meta-->>Sender: ok, message id M1
    rect rgba(90, 140, 255, 0.15)
        Sender->>Outbox: mark sent M1 (only if claim_id still ours)
        Sender->>Inbox: insert effect_result for R1
    end

    rect rgba(90, 140, 255, 0.15)
        Engine->>Contact: lock Jane
        Note over Engine: advance() -> DM delivered<br/>queue public reply, open question email (72 h)
        Engine->>Outbox: insert public_reply "Sent you a DM!"
        Engine->>Contact: run R1 now waits for field email
        Engine->>Inbox: insert deadline timer at +72 h
    end
    Note over Outbox,Sender: same claim and record transactions as steps 13-18 (not drawn again)
    Sender->>Meta: post public reply under C1
    Meta->>Jane: sees "Sent you a DM!" under her comment

    Note over Jane,Sender: Phase 2 - Jane answers in a flurry
    Jane->>Meta: DM "sure"
    Jane->>Meta: DM "jane@x.com"
    Meta->>Ingest: webhook POST x2 (messages M2, M3)
    rect rgba(90, 140, 255, 0.15)
        Ingest->>Inbox: dedupe and insert 2 message rows
    end
    Ingest-->>Meta: 200 OK
    rect rgba(90, 140, 255, 0.15)
        Engine->>Contact: lock Jane, open 24 h DM window
        Note over Engine: route() typed text -> do not interpret yet
        Engine->>Inbox: push settle timer to last message + 8 s
    end

    Note over Engine: 8 s of silence...
    rect rgba(90, 140, 255, 0.15)
        Engine->>Contact: lock Jane
        Note over Engine: settle fires: batch = "sure" + "jane@x.com"<br/>interpreter finds email -> answers R1<br/>advance() -> captured -> send link
        Engine->>Contact: save email on Jane, run R1 waits for send
        Engine->>Outbox: insert send_dm "Here's the pricing: link"
    end

    Note over Jane,Sender: Phase 3 - the link and the end
    rect rgba(90, 140, 255, 0.15)
        Sender->>Outbox: claim row (no other DM to Jane in flight)
    end
    Sender->>Meta: send DM with link
    Meta->>Jane: DM "Here's the pricing: link"
    Meta-->>Sender: ok, message id M4
    rect rgba(90, 140, 255, 0.15)
        Sender->>Outbox: mark sent M4 (fenced)
        Sender->>Inbox: insert effect_result for R1
    end
    rect rgba(90, 140, 255, 0.15)
        Engine->>Contact: lock Jane
        Note over Engine: advance() -> end
        Engine->>Contact: run R1 completed
    end
```

### Where it can go wrong (and which step handles it)

| What goes wrong                                    | Step     | What happens                                                                           |
| -------------------------------------------------- | -------- | -------------------------------------------------------------------------------------- |
| Meta sends the comment webhook twice               | 3        | dedupe key exists, the second copy is dropped                                          |
| Engine crashes mid-transaction                     | 8-12     | rollback; the comment row is still due; another worker redoes it                       |
| Sender crashes after Meta accepted the DM          | 14-17    | row stays `sending`, becomes `ambiguous`, is looked up before any resend: no double DM |
| Account hits 750 private replies / hour            | 13       | no token: the row waits in `outbox` until its deadline, then the run ends `expired`    |
| Jane never answers                                 | after 22 | the +72 h timer row comes due; the run ends `expired`                                  |
| Jane answers 2 s before the deadline, webhook late | 32-33    | the answer's Meta timestamp is before the deadline, so it wins                         |
| Jane writes "I won't tell you"                     | 32       | nothing accepted: one reprompt; after 2, the run takes its `invalid` path              |

---

## 7. Two flows at once

Jane comments "pricing" on post A and "guide" on post B. Two runs start; each asks a question. The runs never block each other.

| Jane does                                        | Routing rule                                                                                                                                             | Result                    |
| ------------------------------------------------ | -------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------- |
| taps a quick-reply button                        | the button payload names the run                                                                                                                         | exact                     |
| swipe-replies to one of our DMs                  | `reply_to` points to our message, which points to its run (IG support unverified)                                                                        | exact                     |
| types "Ads, and it's jane@x.com"                 | after 8 s of silence, the interpreter offers the batch to all open questions; each takes the part it understands; on a conflict the newest question wins | both runs move on         |
| types "jane@x.com" while both runs ask for email | the answer is saved on the contact and answers every question for that field                                                                             | both runs send their link |
| types "hello?"                                   | nothing is accepted: only the newest question reprompts, once                                                                                            | no spam                   |

The interpreter has two implementations behind one port: **rules** (v1, always on, also the fallback) and a **small LLM**
(v1.1, per tenant) for messy text. The LLM only proposes values for the open questions; our own checks accept or reject
each one ([05 §6](docs/design/05-execution-model.md#6-inbound-correlation-routing), [ADR 0024](docs/decisions/0024-independent-runs-open-questions.md)).

---

## 8. Reliability and concurrency

### Why this is hard

Many engine and sender workers run at the same time. Meta can deliver the same event twice, late, or out of order. Any
worker can pause or crash at any line. So two things can happen "at the same moment" for the same person, and a worker can act
on information that is already out of date. Everything that goes wrong is one of four problems, and each has one rule:

| Problem                                         | Example                                                                       | The rule                                                            | Mechanism                                                           |
| ----------------------------------------------- | ----------------------------------------------------------------------------- | ------------------------------------------------------------------- | ------------------------------------------------------------------- |
| **1. Two workers touch the same thing at once** | Jane's reply and her timeout are processed by two workers in parallel         | **One owner at a time.** Lock or claim before you change it         | contact row lock; outbox claim; send-lane lease                     |
| **2. A worker acts on stale information**       | a sender pauses for 90 s, wakes up, and writes an old result over a newer one | **Every write checks it is still current**                          | `claim_id` fencing token; `wait_seq`; `... WHERE state = 'pending'` |
| **3. The same thing arrives or runs twice**     | Meta sends the same webhook twice; a worker retries after a crash             | **Give it a stable ID and let the database refuse the second copy** | unique dedupe keys; unique `effect_key`; `run_claim` primary key    |
| **4. A crash in the middle**                    | the engine dies after deciding but before queueing the DM                     | **All or nothing, and the work stays visible**                      | one transaction per step; the outbox; rows are claimed again        |

### Rule 1 in a picture: one worker per conversation

The engine's claim query locks the user's `contact` row with `FOR UPDATE SKIP LOCKED`. A second worker that wants the same
user does not wait; it skips to the next free conversation. So Jane's events are handled in order, one batch at a time, while
other users run in parallel.

```mermaid
sequenceDiagram
    participant A@{ "type": "control", "alias": "Engine worker A" }
    participant DB@{ "type": "database", "alias": "Postgres" }
    participant B@{ "type": "control", "alias": "Engine worker B" }

    A->>DB: claim a due conversation
    DB-->>A: Jane (her row is now locked by A)
    B->>DB: claim a due conversation
    Note over DB: Jane is locked, so skip her
    DB-->>B: Bob
    Note over A: reply and timeout for Jane<br/>applied in order, one transaction
    Note over B: Bob's events, in parallel
    A->>DB: commit (lock released)
    B->>DB: commit
```

Jane's email reply and her 72 h timeout can arrive together. Whichever is applied first moves the run on. The second one
then carries an old `wait_seq`, so `advance()` ignores it. A reply wins if Meta's timestamp is before the deadline, even if
the webhook arrives late: the timer fires 30 s after the deadline to leave room for it.

### Rule 2 in a picture: the fencing token

Each claim of an outbox row gets a new random `claim_id`. The result is written only if the row still carries _that_
`claim_id`. A sender that was paused and lost its claim cannot overwrite the newer one.

```mermaid
sequenceDiagram
    participant S1@{ "type": "control", "alias": "Sender 1" }
    participant O@{ "type": "database", "alias": "outbox" }
    participant M as Meta
    participant S2@{ "type": "control", "alias": "Sender 2" }

    S1->>O: claim DM row, claim_id = a
    S1->>M: send DM
    M-->>S1: ok, message M4
    Note over S1: pauses (GC, network) before recording,<br/>longer than its 60 s lease
    Note over O: lease passed, so the row is marked ambiguous
    S2->>O: claim DM row, claim_id = b
    S2->>M: look up: was the DM already delivered?
    M-->>S2: yes, message M4
    S2->>O: mark sent WHERE claim_id = b (1 row changed)
    S1->>O: mark sent WHERE claim_id = a (0 rows changed)
    Note over S1: its write is refused, no harm done
```

### What each kind of message does when the result is unknown

When a sender dies after calling Meta, we don't know if the DM went out; the row becomes `ambiguous`. Exactly-once
delivery is impossible across a network, so each kind of effect has its own rule ([06 §3](docs/design/06-reliability-concurrency.md#3-idempotency-and-ambiguous-outcomes-per-effect-kind)):

| Effect                         | If we don't know whether it was sent                           | Why                                                           |
| ------------------------------ | -------------------------------------------------------------- | ------------------------------------------------------------- |
| Private reply (first DM)       | retry: Meta rejects a second private reply to the same comment | the platform makes it naturally once                          |
| DM                             | look it up first; resend only if it was not delivered          | a double DM looks like spam                                   |
| Public reply under the comment | look up, retry once, else give up                              | it is best effort                                             |
| Customer webhook (CRM)         | retry with an idempotency key                                  | a lost lead costs more than a duplicate the receiver can drop |

Every effect also has a deadline (`expires_at`). Nothing is sent after its window; it becomes `expired` instead.

### Other races, in one line each

| Situation                                            | What happens                                                                                            |
| ---------------------------------------------------- | ------------------------------------------------------------------------------------------------------- |
| Jane sends 3 messages in 2 s                         | the settle timer waits for 8 s of silence; one batch, one decision, at most one reprompt                |
| Two of Jane's runs want to DM her at the same moment | a unique index allows one DM in flight per contact; the second waits, so her DMs keep their order       |
| Same webhook delivered twice at the same instant     | both inserts race on the unique dedupe key; one wins, the other does nothing                            |
| A worker crashes holding a lock                      | Postgres ends its transaction and releases the lock; the rows are still `pending` and are claimed again |
| A sender dies holding a send lane                    | the lane lease expires; another sender takes over and can only spend tokens it took itself              |

### Guarantees the system keeps

| #   | Guarantee                                                          | Enforced by                                    |
| --- | ------------------------------------------------------------------ | ---------------------------------------------- |
| I1  | A run uses one automation version for its whole life               | version pinned on the run                      |
| I2  | At most one DM to a contact is in flight, across all its runs      | partial unique index on `outbox`               |
| I3  | A comment starts at most one run                                   | primary key on `run_claim`                     |
| I4  | Every transaction touches one account and at most one conversation | the claim query                                |
| I5  | No network call inside a database transaction                      | the outbox                                     |
| I6  | `route()` and `advance()` are pure                                 | code structure; strict type checks in the mock |

All races with their resolutions: [06 §5](docs/design/06-reliability-concurrency.md#5-races-catalogue). Platform failures (429s,
outages, revoked tokens) and database failover: [06 §8-10](docs/design/06-reliability-concurrency.md). Each of these is a test in the
[mock](mock/README.md): `stale_sender`, `sender_crash_after_call`, `duplicate_concurrent_webhooks`, `many_workers`.

---

## 9. Scale

| Quantity (estimates that size the design, not forecasts) | Value                                              | Basis                                                                                                |
| -------------------------------------------------------- | -------------------------------------------------- | ---------------------------------------------------------------------------------------------------- |
| Runs                                                     | ~1M/day; ~12/s average; ~200/s design peak         | 5,000 active accounts x 200 matching comments/day; peak = 5x daily curve + 10 viral accounts at once |
| Database row writes                                      | ~360/s average; ~6,000/s peak                      | ~30 row writes per run (inbox, outbox, run updates, run log)                                         |
| Waiting runs                                             | ~1.2M rows; 0 workers held                         | 40% never answer and wait 72 h                                                                       |
| Viral account                                            | 50k comments/h → ~67 h of private replies at 750/h | Meta's [750/h limit](https://developers.facebook.com/docs/graph-api/overview/rate-limiting)          |

- **The bottleneck is Meta's per-account limit, not our infrastructure.** Ingest only stores, so it absorbs any spike.
  The send lane drains at Meta's pace, never sends after the deadline, and shows the creator the delay. A commenter who DMs
  us opens the 24 h window and skips the private-reply queue.
- **Fairness:** each (account, call type) has its own lane, rate limit and breaker, so one viral creator can't slow the others.
- **Growth path:** scale Postgres up → partition the queue tables → shard by channel account (every transaction already
  touches one account). Region failover is phase 2. What we would add and when: [ADR 0005](docs/decisions/0005-postgres-store-queue-timers.md), [ADR 0020](docs/decisions/0020-region-and-sharding-path.md).

---

## 10. Extensibility

| New need                                                           | What changes                                                                    |
| ------------------------------------------------------------------ | ------------------------------------------------------------------------------- |
| New step type (coupon from a pool, follow gate, quiz, CRM webhook) | one new case in `advance()` plus its validator; no engine change                |
| New trigger (DM keyword, story reply, intent via LLM)              | a new case in `route()`                                                         |
| New platform (TikTok, LinkedIn)                                    | a new gateway adapter plus a channel-rules record (its windows and limits)      |
| Messy replies                                                      | turn on the LLM interpreter for a tenant; same port, same checks                |
| AI agents creating automations                                     | the same API with validation, lints and dry-run; drafts until a human activates |

Checked against 20 use cases (link drop, email gate, follow gate, coupon pool, giveaway, quiz, booking, checkout, IG Live,
human takeover, AI intent...): 17 need only config, 3 need one plugin, none needs an engine change.

---

## 11. How this differs from Blotato's current product

From Blotato's public docs: the [web app guide](https://help.blotato.com/web-app-features/dm-automations) (GUIDE) and the
[API reference](https://help.blotato.com/rest-api-reference/dm-automations) (API). These are deliberate choices, not claims
that the current design is wrong.

| Topic                             | Blotato today                                                               | This design                                              |
| --------------------------------- | --------------------------------------------------------------------------- | -------------------------------------------------------- |
| Same user comments twice          | two runs, two replies (API)                                                 | one run per post by default                              |
| Two automations match one comment | both run; one fails, as Meta allows one private reply (GUIDE)               | one runs, by a fixed priority                            |
| User already in a flow            | the newer waiting run ends the older one (GUIDE, "Overlapping Automations") | both run; answers are shared; a late answer still counts |
| Customer webhook                  | 15 s timeout, no retry (API)                                                | retried with an idempotency key                          |
| Missed webhooks                   | Meta sometimes sends no comment webhooks for a post (GUIDE)                 | a reconciler polls for missed comments                   |

---

## 12. How we know it works, and what is still open

- **The mock** ([mock/](mock/README.md)): Python + real Postgres; 44 tests cover duplicates, crashes at named points,
  ambiguous sends, stale senders, 429s, the 750/h backlog, flurries, two answers in one message, deadlines, and 8 workers racing on 500 events.
  Writing it found 4 design flaws, now fixed in the docs (§13).
- **The edge cases:** 90 cases with expected behaviour, mechanism and test idea ([08](docs/design/08-edge-cases.md)); 25 races with their resolution ([06 §5](docs/design/06-reliability-concurrency.md#5-races-catalogue)).
- **Still unverified, to test in a Meta sandbox:** whether Instagram sends `reply_to` on swipe-replies, the exact error for a
  second private reply, and whether a button tap opens the 24 h window ([appendix A8](docs/design/appendix-a-meta-details.md#a8-sandbox-tests-still-needed)).

---

## 13. How the design evolved

- **Research first:** Meta's developer docs, Blotato's help pages, and the books and articles cited in the ADRs.
- **Simplest v0, then strain rounds, one stress at a time:** restart, duplicates, crash mid-send, viral spike, 429 and outage,
  DB failover, noisy tenant, edit mid-run, two automations on one contact, a coupon pool, 10x growth, region loss.
- **3 adversarial critic rounds** mostly _removed_ mechanisms: an ingest spool, a `queued` run status, a v1 alias table,
  a lane hint with two writers, text-hash echo matching, a separate timer table, an automatic platform breaker.
- **3 mock interviews** (AI interviewer vs AI candidate) found concurrency bugs: two lane holders after a pause (fixed by pre-debit), a deadlock on a new
  contact, a stale claim snapshot, and a late reply that lost to its timer.
- **My review** replaced "one run per contact" with independent runs and open questions ([ADR 0024](docs/decisions/0024-independent-runs-open-questions.md)).
- **The mock** found 4 more flaws: a settle row applied after a later message moved it; reprompts compared our clock with
  Meta's; a best-effort reply stuck `pending` in a paused lane; a re-entry skip that wrote no trigger claim.

---

## 14. What I did and where I used AI

I used Claude Code throughout, and AI wrote nearly all of the text and code. My part was the direction and the judgment:
I framed the approach (primary sources, the simplest design first and then strain it, a critic and mock interviews, a short
decision trail), and my review of the first design changed it. I raised the cases it handled badly: a user in two
automations, one message that answers two questions, and replies that arrive in a flurry of messages. I proposed a small
LLM to map replies to open questions, and I pushed for a runnable mock, which found four flaws the reviews had missed.

For the full account, see [docs/ai-usage.md](docs/ai-usage.md).

---

## Repository map

| Path                                                                                     | What it holds                                                                                                     |
| ---------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------- |
| [docs/assignment-statement.md](docs/assignment-statement.md)                             | the original task                                                                                                 |
| [docs/design/04-data-model.md](docs/design/04-data-model.md)                             | full schema, indexes, the automation JSON schema, versioning, retention and PII                                   |
| [docs/design/05-execution-model.md](docs/design/05-execution-model.md)                   | the transactions in pseudocode, timers and the deadline rule, routing, the trace of one run                       |
| [docs/design/06-reliability-concurrency.md](docs/design/06-reliability-concurrency.md)   | delivery semantics per effect, locks, the races catalogue, platform failures, reconciliation, DB failover, drills |
| [docs/design/08-edge-cases.md](docs/design/08-edge-cases.md)                             | edge cases with expected behaviour, mechanism and test idea                                                       |
| [docs/design/appendix-a-meta-details.md](docs/design/appendix-a-meta-details.md)         | Meta specifics: webhooks, error codes, rate limits, sandbox tests still needed                                    |
| [docs/decisions/](docs/decisions/README.md)                                              | the ADRs: context, decision, why (with sources), trade-offs, revisit when                                         |
| [docs/research/meta-platform-constraints.md](docs/research/meta-platform-constraints.md) | Meta platform rules from the developer docs, with confidence levels                                               |
| [mock/](mock/README.md)                                                                  | the runnable Python + Postgres mock, tests, and the [debugger walkthrough](mock/WALKTHROUGH.md)                   |
| [docs/ai-usage.md](docs/ai-usage.md)                                                     | how the work was done: human vs AI                                                                                |
