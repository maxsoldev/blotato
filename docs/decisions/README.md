# Architecture decision records

Each ADR: Status, Context, Decision, Why (with sources), Trade-offs, Alternatives considered, Revisit when. The key ones
are summarised in [README §3](../../README.md#3-key-decisions-and-why). Invariants I1-I6 are defined in
[README §8](../../README.md#guarantees-the-system-keeps). Numbers 0008, 0022 and 0023 are retired.

(P) = the decision is generic, but its context is a Meta platform fact. The engine reads that fact as a channel rule
([README §1](../../README.md#the-platform-rules-that-shape-the-design)); Meta details are in
[appendix A](../design/appendix-a-meta-details.md). 0021 is the only Meta-specific decision.

| # | Decision | Area | Main sources |
|---|---|---|---|
| [0001](./0001-declarative-automation-model.md) | Declarative, versioned automation: trigger + typed steps + named outcomes | generality | Ousterhout |
| [0002](./0002-deterministic-engine-llm-as-step.md) | Deterministic engine; LLMs only as optional parts | AI | FCIS; Meta abuse signals |
| [0003](./0003-functional-core-ports.md) | Pure `route` and `advance` with ports and adapters | structure | Bernhardt; Cockburn; Martin |
| [0004](./0004-own-state-machine-not-temporal.md) | Own durable state machine on Postgres, not Temporal | execution | DDIA 2nd ed. ch. 5; Temporal docs |
| [0005](./0005-postgres-store-queue-timers.md) | Postgres as store, queue, and timer wheel | infra | Postgres docs; Brandur; outbox |
| [0006](./0006-webhook-ingest.md) | Ingest: verify, persist, dedupe, ack fast; 503 if the DB is slow; one `InboxWriter` | ingest (P) | EIP Guaranteed Delivery, Idempotent Receiver; Release It! |
| [0007](./0007-conversation-serialization.md) | Contact row = unit of serialization; one account per transaction | concurrency | Helland; DDIA ch. 7 |
| [0009](./0009-trigger-selection-and-reentry.md) | One run per comment, deterministic choice; once per post by default | triggers (P) | Meta private replies; ManyChat |
| [0010](./0010-transactional-outbox-awaited-effects.md) | Transactional outbox; await critical effects; one DM in flight per contact | effects | microservices.io; Brandur |
| [0011](./0011-per-effect-delivery-semantics.md) | Delivery semantics per effect kind; explicit ambiguous state | reliability | Treat; Brandur; AWS; Stripe |
| [0012](./0012-timers-as-inbox-rows.md) | Timers are inbox rows; one deadline per wait; one settle timer per conversation; deadline rule with grace | timers | DDIA ch. 8 |
| [0013](./0013-per-account-send-lanes.md) | Per-account send lanes: one writer, pre-debit on lease, breakers, fairness, volume guard | rate limits (P) | Meta limits; AWS fairness; SRE; Release It! |
| [0014](./0014-private-reply-backlog-policy.md) | Private-reply backlog: DM bypass, deadlines, FIFO, visible delay | overload (P) | AWS backlogs, load shedding; EIP Message Expiration |
| [0015](./0015-version-pinning-edit-archive.md) | Immutable versions; runs pin version; archive lets runs finish; engine code versioning | change | DDIA; Temporal determinism |
| [0016](./0016-window-aware-validation.md) | Platform windows checked at publish and at runtime | platform (P) | Meta policy, private replies |
| [0017](./0017-local-effects-in-transaction.md) | Local effects in the engine transaction; pools via SKIP LOCKED | shared state | Postgres docs |
| [0018](./0018-reconciliation.md) | Reconciler: poll comments, check subscriptions, catch up after failover | missed events (P) | Meta webhooks; Blotato guide |
| [0019](./0019-modular-monolith.md) | Modular monolith with role-separated process pools | deployment | Release It! bulkheads |
| [0020](./0020-region-and-sharding-path.md) | One region multi-AZ; warm standby region in phase 2; shard by channel account later | scale, DR | Helland; AWS RDS |
| [0021](./0021-contact-identity-alias.md) | Contact keyed on platform user ID; FB gated on a sandbox test; any alias resolved before the lock | identity ([appendix A4](../design/appendix-a-meta-details.md#a4-contact-identity)) | Meta IG changelog |
| [0024](./0024-independent-runs-open-questions.md) | Independent runs; answers on the contact; taps exact; typed text settled 8 s, then an interpreter assigns it to open questions | correlation | EIP Correlation Identifier, Aggregator; OWASP LLM01 |
