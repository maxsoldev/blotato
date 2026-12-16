"""All SQL of the mock, grouped by table (04 §3-5). Callers never see a table name or a raw row.

Every method runs in the caller's transaction; `now` always comes from the Clock port, never SQL now().
Rows cross this boundary as domain values (Run, InboxEvent, Message) or the small row types below.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal, LiteralString, cast

from psycopg import Cursor
from psycopg.rows import DictRow
from psycopg.types.json import Jsonb

from ..domain.model import (
    Comment,
    EffectReported,
    EffectResultKind,
    EffectWait,
    InboundEvent,
    InboxEvent,
    Message,
    Payload,
    ReplyWait,
    Run,
    Send,
    SendKind,
    SettleDue,
    Timer,
    TimerDue,
    Wait,
)
from .connection import Conn

type OutboxState = Literal["pending", "sending", "ambiguous", "sent", "failed", "expired", "dead"]
EFFECT_RESULTS: tuple[EffectResultKind, ...] = ("ok", "terminal", "expired", "expired_unknown")


def _one(cur: Cursor[DictRow]) -> DictRow:
    row = cur.fetchone()
    if row is None:
        raise LookupError("expected one row, found none")
    return row


def _str_or_none(value: object) -> str | None:
    return None if value is None else str(value)


# ---------------------------------------------------------------- contact


@dataclass(frozen=True)
class ContactRow:
    """One conversation: the engine's lock target."""

    id: int
    account: str
    platform_user_id: str
    username: str | None
    fields: dict[str, str]
    window_expires_at: datetime | None


class Contacts:
    def __init__(self, conn: Conn) -> None:
        self._conn = conn

    def ensure(self, account: str, user: str, username: str | None) -> None:
        self._conn.execute(
            """INSERT INTO contact (account, platform_user_id, username) VALUES (%s, %s, %s)
               ON CONFLICT DO NOTHING""",
            (account, user, username),
        )

    def get(self, contact_id: int) -> ContactRow:
        r = _one(self._conn.execute("SELECT * FROM contact WHERE id = %s", (contact_id,)))
        return ContactRow(
            r["id"],
            r["account"],
            r["platform_user_id"],
            r["username"],
            dict(r["fields"]),
            r["window_expires_at"],
        )

    def set_window(self, contact_id: int, expires_at: datetime) -> None:
        self._conn.execute(
            "UPDATE contact SET window_expires_at = %s WHERE id = %s", (expires_at, contact_id)
        )

    def merge_fields(self, contact_id: int, fields: dict[str, str]) -> None:
        self._conn.execute(
            "UPDATE contact SET fields = fields || %s WHERE id = %s", (Jsonb(fields), contact_id)
        )


class InboundDedupe:
    """Idempotent receiver: one row per platform event ID."""

    def __init__(self, conn: Conn) -> None:
        self._conn = conn

    def first_delivery(self, account: str, dedupe_key: str, now: datetime) -> bool:
        cur = self._conn.execute(
            "INSERT INTO inbound_dedupe VALUES (%s, %s, %s) ON CONFLICT DO NOTHING",
            (account, dedupe_key, now),
        )
        return cur.rowcount == 1


# ---------------------------------------------------------------- inbox


@dataclass(frozen=True)
class InboxRow:
    """A pending inbox row before it is parsed: parsing can fail, and a failure must count an attempt."""

    id: int
    kind: str
    order_ts: datetime
    meta: dict[str, Any]
    text: str | None
    run_id: str | None
    wait_seq: int | None

    def to_event(self) -> InboxEvent:
        m = self.meta
        match self.kind:
            case "comment":
                return Comment(
                    self.id, self.order_ts, m["comment_id"], m.get("post_id"), m["from_id"], self.text or ""
                )
            case "message":
                return Message(self.id, self.order_ts, self.text or "")
            case "settle":
                return SettleDue(self.id, self.order_ts)
            case "timer" if self.run_id is not None and self.wait_seq is not None:
                return TimerDue(self.id, self.order_ts, self.run_id, self.wait_seq)
            case "effect_result" if self.run_id is not None and m.get("result") in EFFECT_RESULTS:
                return EffectReported(self.id, self.order_ts, self.run_id, m["effect_key"], m["result"])
            case _:
                raise ValueError(f"inbox row {self.id}: cannot parse kind {self.kind!r}")


CLAIM_CONVERSATION_SQL = """
SELECT c.id FROM inbox i
JOIN contact c ON c.account = i.account AND c.platform_user_id = i.platform_user_id
WHERE i.state = 'pending' AND i.due_at <= %(now)s
ORDER BY i.priority, i.due_at
LIMIT 1
FOR UPDATE OF c SKIP LOCKED"""

DUE_ROWS_SQL = """
SELECT * FROM inbox WHERE account = %s AND platform_user_id = %s AND state = 'pending' AND due_at <= %s
ORDER BY order_ts, id LIMIT 20"""


class Inbox:
    def __init__(self, conn: Conn) -> None:
        self._conn = conn

    # -- writes from ingest and the sender

    def add_inbound(self, ev: InboundEvent, now: datetime) -> None:
        if ev.kind == "comment":
            meta = {"comment_id": ev.id, "post_id": ev.post_id, "from_id": ev.user}
        else:
            meta = {"mid": ev.id}
        self._conn.execute(
            """INSERT INTO inbox (account, platform_user_id, kind, order_ts, due_at, meta, text, created_at)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s)""",
            (ev.account, ev.user, ev.kind, ev.ts, now, Jsonb(meta), ev.text, now),
        )

    def report_effect_result(
        self, outbox_id: int, effect_key: str, result: EffectResultKind, now: datetime
    ) -> None:
        self._conn.execute(
            """INSERT INTO inbox (account, platform_user_id, kind, run_id, order_ts, due_at, meta, created_at)
               SELECT o.account, c.platform_user_id, 'effect_result', o.run_id, %s, %s, %s, %s
               FROM outbox o JOIN contact c ON c.id = o.contact_id WHERE o.id = %s""",
            (now, now, Jsonb({"effect_key": effect_key, "result": result}), now, outbox_id),
        )

    # -- the engine's claim and drain (05 §3)

    def claim_due_conversation(self, now: datetime) -> int | None:
        """Lock the contact row of one conversation with due work; returns the contact id."""
        row = self._conn.execute(CLAIM_CONVERSATION_SQL, {"now": now}).fetchone()
        return None if row is None else row["id"]

    def due_rows(self, contact: ContactRow, now: datetime) -> list[InboxRow]:
        rows = self._conn.execute(DUE_ROWS_SQL, (contact.account, contact.platform_user_id, now)).fetchall()
        return [
            InboxRow(
                r["id"],
                r["kind"],
                r["order_ts"],
                r["meta"],
                r["text"],
                _str_or_none(r["run_id"]),
                r["wait_seq"],
            )
            for r in rows
        ]

    def uninterpreted_messages(self, contact: ContactRow) -> list[Message]:
        rows = self._conn.execute(
            """SELECT id, order_ts, text FROM inbox WHERE account = %s AND platform_user_id = %s
               AND kind = 'message' AND interpreted_at IS NULL AND state = 'done'""",
            (contact.account, contact.platform_user_id),
        ).fetchall()
        return [Message(m["id"], m["order_ts"], m["text"] or "") for m in rows]

    def due_at(self, row_id: int) -> datetime:
        return _one(self._conn.execute("SELECT due_at FROM inbox WHERE id = %s", (row_id,)))["due_at"]

    def postpone(self, row_id: int, until: datetime) -> None:
        self._conn.execute("UPDATE inbox SET due_at = %s WHERE id = %s", (until, row_id))

    def close(self, row_id: int, state: Literal["done", "ignored"]) -> None:
        """Fenced: only a pending row closes. A miss means a stale snapshot applied it twice (05 §3)."""
        cur = self._conn.execute(
            "UPDATE inbox SET state = %s WHERE id = %s AND state = 'pending'", (state, row_id)
        )
        if cur.rowcount != 1:
            raise RuntimeError(f"inbox row {row_id} was already applied")

    def record_failure(self, row_id: int, err: Exception, now: datetime, max_attempts: int) -> None:
        """After a rollback: count the attempt, back off 2^n s, 'dead' at `max_attempts` (06 §7)."""
        self._conn.execute(
            """UPDATE inbox SET attempts = attempts + 1, last_error = %s,
                 state = CASE WHEN attempts + 1 >= %s THEN 'dead' ELSE state END,
                 due_at = %s + make_interval(secs => power(2, attempts + 1))
               WHERE id = %s AND state = 'pending'""",
            (repr(err), max_attempts, now, row_id),
        )

    # -- timers and the settle timer (05 §5)

    def add_timer(self, contact: ContactRow, run_id: str, timer: Timer, now: datetime) -> None:
        self._conn.execute(
            """INSERT INTO inbox (account, platform_user_id, kind, run_id, wait_seq, order_ts, due_at,
                 created_at)
               VALUES (%s, %s, 'timer', %s, %s, %s, %s, %s)""",
            (
                contact.account,
                contact.platform_user_id,
                run_id,
                timer.wait_seq,
                timer.order_ts,
                timer.due_at,
                now,
            ),
        )

    def drop_timer(self, run_id: str, wait_seq: int, keep_row_id: int) -> None:
        """The run left this wait: its timer is no longer needed (except the row being applied now)."""
        self._conn.execute(
            """UPDATE inbox SET state = 'ignored' WHERE kind = 'timer' AND run_id = %s AND wait_seq = %s
               AND state = 'pending' AND id <> %s""",
            (run_id, wait_seq, keep_row_id),
        )

    def schedule_settle(
        self, contact: ContactRow, first_ts: datetime, due_at: datetime, now: datetime
    ) -> None:
        """One pending settle row per conversation; a new message moves it (debounce)."""
        self._conn.execute(
            """INSERT INTO inbox (account, platform_user_id, kind, order_ts, due_at, created_at)
               VALUES (%s, %s, 'settle', %s, %s, %s)
               ON CONFLICT (account, platform_user_id) WHERE kind = 'settle' AND state = 'pending'
               DO UPDATE SET due_at = EXCLUDED.due_at, order_ts = LEAST(inbox.order_ts, EXCLUDED.order_ts)""",
            (contact.account, contact.platform_user_id, first_ts, due_at, now),
        )

    def mark_interpreted(self, message_id: int, used_by: str | None, now: datetime) -> None:
        self._conn.execute(
            "UPDATE inbox SET interpreted_at = %s, used_by = %s WHERE id = %s", (now, used_by, message_id)
        )


# ---------------------------------------------------------------- run, run_claim, run_log

RUN_COLUMNS: tuple[LiteralString, ...] = (
    "id", "automation_id", "version", "contact_id", "comment_id", "post_id", "comment_at", "start_key",
    "status", "end_reason", "step_id", "visits", "effect_seq",
    "wait_kind", "wait_seq", "wait_since", "wait_field", "wait_deadline", "wait_effect_key", "step_state",
)  # fmt: skip

SAVE_RUN_SQL = f"""
INSERT INTO run (account, created_at, updated_at, {", ".join(RUN_COLUMNS)})
VALUES (%(account)s, %(now)s, %(now)s, {", ".join(f"%({c})s" for c in RUN_COLUMNS)})
ON CONFLICT (id) DO UPDATE SET {", ".join(f"{c} = EXCLUDED.{c}" for c in RUN_COLUMNS if c != "id")},
  updated_at = EXCLUDED.updated_at,
  ended_at = CASE WHEN EXCLUDED.status <> 'active' THEN EXCLUDED.updated_at END"""  # noqa: S608 - column names are constants


def _wait_columns(wait: Wait | None) -> dict[str, object]:
    """Flatten the run's wait into the wait_* columns (all NULL when the run is terminal)."""
    return {
        "wait_kind": wait.kind if wait else None,
        "wait_since": wait.since if wait else None,
        "wait_deadline": wait.deadline if wait else None,
        "wait_effect_key": wait.effect_key if isinstance(wait, EffectWait) else None,
        "wait_field": wait.field if isinstance(wait, ReplyWait) else None,
    }


def _run_from_row(r: DictRow) -> Run:
    wait: Wait | None = None
    if r["wait_kind"] == "effect":
        wait = EffectWait(r["wait_effect_key"], r["wait_since"], r["wait_deadline"])
    elif r["wait_kind"] == "reply":
        wait = ReplyWait(r["wait_field"], r["wait_since"], r["wait_deadline"])
    return Run(
        id=str(r["id"]),
        automation_id=r["automation_id"],
        version=r["version"],
        contact_id=r["contact_id"],
        comment_id=r["comment_id"],
        post_id=r["post_id"],
        comment_at=r["comment_at"],
        start_key=r["start_key"],
        status=r["status"],
        end_reason=r["end_reason"],
        step_id=r["step_id"],
        visits=r["visits"],
        effect_seq=r["effect_seq"],
        wait_seq=r["wait_seq"],
        wait=wait,
        step_state=r["step_state"],
    )


class Runs:
    def __init__(self, conn: Conn) -> None:
        self._conn = conn

    def save(self, run: Run, account: str, now: datetime) -> None:
        row = {c: getattr(run, c) for c in RUN_COLUMNS if not c.startswith("wait_") or c == "wait_seq"}
        row.update(_wait_columns(run.wait), visits=Jsonb(run.visits), step_state=Jsonb(run.step_state))
        self._conn.execute(SAVE_RUN_SQL, {**row, "account": account, "now": now})

    def active_for_contact(self, contact_id: int) -> list[Run]:
        rows = self._conn.execute(
            "SELECT * FROM run WHERE contact_id = %s AND status = 'active' ORDER BY created_at, id",
            (contact_id,),
        ).fetchall()
        return [_run_from_row(r) for r in rows]

    def get(self, run_id: str, contact_id: int) -> Run | None:
        row = self._conn.execute(
            "SELECT * FROM run WHERE id = %s AND contact_id = %s", (run_id, contact_id)
        ).fetchone()
        return None if row is None else _run_from_row(row)


class RunClaims:
    """I3 (one run per comment) and the re-entry rule (ADR 0009): a claim key is a unique row."""

    def __init__(self, conn: Conn) -> None:
        self._conn = conn

    def try_claim(self, claim_key: str, run_id: str, now: datetime) -> bool:
        cur = self._conn.execute(
            "INSERT INTO run_claim VALUES (%s, %s, %s) ON CONFLICT DO NOTHING", (claim_key, run_id, now)
        )
        return cur.rowcount == 1

    def release(self, claim_key: str) -> None:
        self._conn.execute("DELETE FROM run_claim WHERE claim_key = %s", (claim_key,))


class RunLog:
    def __init__(self, conn: Conn) -> None:
        self._conn = conn

    def write(self, run_id: str | None, now: datetime, line: str) -> None:
        self._conn.execute("INSERT INTO run_log (run_id, at, line) VALUES (%s, %s, %s)", (run_id, now, line))


# ---------------------------------------------------------------- outbox and send_lane


@dataclass(frozen=True)
class ReadyOutboxRow:
    """An outbox row the sender may claim now."""

    id: int
    account: str
    rate_class: str
    kind: SendKind
    effect_key: str
    payload: Payload
    platform_user_id: str
    critical: bool
    run_id: str | None
    attempt: int
    state: OutboxState


@dataclass(frozen=True)
class OutboxStatus:
    id: int
    state: OutboxState
    lease_until: datetime | None


@dataclass(frozen=True)
class OutboxUpdate:
    """What T-record writes for one gateway result."""

    state: OutboxState
    platform_ref: str | None
    not_before: datetime | None  # None keeps the current value
    attempt_delta: int  # -1 gives back the attempt T-claim counted (a throttle is not an attempt)
    last_error: str | None


# Tokens in the bucket now: the stored count plus the refill since the last debit, capped.
REFILL: LiteralString = (
    "least(l.capacity, l.tokens + extract(epoch FROM (%(now)s - l.refilled_at)) * l.refill_per_s)"
)

READY_SQL = f"""
SELECT o.*, c.platform_user_id FROM outbox o
JOIN contact c ON c.id = o.contact_id
LEFT JOIN send_lane l ON l.account = o.account AND l.rate_class = o.rate_class
WHERE o.state IN ('pending', 'ambiguous') AND o.not_before <= %(now)s AND o.expires_at > %(now)s
  AND (l.account IS NULL OR {REFILL} >= 1)
  AND (o.kind NOT IN ('private_reply', 'send_dm') OR NOT EXISTS (
        SELECT 1 FROM outbox x WHERE x.contact_id = o.contact_id AND x.id <> o.id
          AND x.kind IN ('private_reply', 'send_dm') AND x.state IN ('sending', 'ambiguous')))
ORDER BY o.priority, o.id
LIMIT 1
FOR UPDATE OF o SKIP LOCKED"""  # noqa: S608 - REFILL is a constant expression

TAKE_TOKEN_SQL = f"""
UPDATE send_lane l SET tokens = {REFILL} - 1, refilled_at = %(now)s
WHERE l.account = %(a)s AND l.rate_class = %(rc)s AND {REFILL} >= 1"""  # noqa: S608 - REFILL is a constant


class Outbox:
    def __init__(self, conn: Conn) -> None:
        self._conn = conn

    # -- the engine side

    def queue(self, send: Send, contact: ContactRow, run_id: str, now: datetime) -> None:
        """Idempotent on effect_key: a replayed decision queues nothing new."""
        priority = 5 if send.kind == "private_reply" else 1
        self._conn.execute(
            """INSERT INTO outbox (effect_key, account, contact_id, run_id, kind, rate_class, critical,
                 first_message, payload, priority, not_before, expires_at, state, created_at)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'pending', %s)
               ON CONFLICT (effect_key) DO NOTHING""",
            (send.effect_key, contact.account, contact.id, run_id, send.kind, send.kind, send.critical,
             send.first_message, Jsonb(send.payload), priority, now, send.expires_at, now),
        )  # fmt: skip

    def lock_status(self, effect_key: str) -> OutboxStatus:
        r = _one(
            self._conn.execute(
                "SELECT id, state, lease_until FROM outbox WHERE effect_key = %s FOR UPDATE", (effect_key,)
            )
        )
        return OutboxStatus(r["id"], r["state"], r["lease_until"])

    def expire(self, outbox_id: int) -> None:
        self._conn.execute("UPDATE outbox SET state = 'expired' WHERE id = %s", (outbox_id,))

    def dm_in_flight(self, contact_id: int) -> bool:
        """A DM of ours may still land: the settle batch waits for it (ADR 0024)."""
        row = _one(
            self._conn.execute(
                """SELECT EXISTS (SELECT 1 FROM outbox WHERE contact_id = %s AND (
                     (kind = 'send_dm' AND state IN ('pending', 'sending', 'ambiguous'))
                     OR (kind = 'private_reply' AND state IN ('sending', 'ambiguous')))) AS x""",
                (contact_id,),
            )
        )
        return row["x"]

    # -- the sender side (05 §3)

    def mark_lapsed_leases_ambiguous(self, now: datetime, retry_at: datetime) -> None:
        """A lease that passed means a sender died mid-call: delivery is unknown."""
        self._conn.execute(
            """UPDATE outbox SET state = 'ambiguous', not_before = %s
               WHERE state = 'sending' AND lease_until < %s""",
            (retry_at, now),
        )

    def expire_stale_best_effort(self, now: datetime) -> None:
        self._conn.execute(
            """UPDATE outbox SET state = 'expired'
               WHERE state IN ('pending', 'ambiguous') AND NOT critical AND expires_at <= %s""",
            (now,),
        )

    def lock_next_ready(self, now: datetime) -> ReadyOutboxRow | None:
        """One due row with a lane token, and no other DM in flight to its contact (I2)."""
        r = self._conn.execute(READY_SQL, {"now": now}).fetchone()
        if r is None:
            return None
        return ReadyOutboxRow(
            r["id"], r["account"], r["rate_class"], r["kind"], r["effect_key"], cast("Payload", r["payload"]),
            r["platform_user_id"], r["critical"], _str_or_none(r["run_id"]), r["attempt"], r["state"],
        )  # fmt: skip

    def mark_sending(self, outbox_id: int, claim_id: str, now: datetime, lease_until: datetime) -> None:
        self._conn.execute(
            """UPDATE outbox SET state = 'sending', claim_id = %s, attempt = attempt + 1,
                 claimed_at = %s, lease_until = %s WHERE id = %s""",
            (claim_id, now, lease_until, outbox_id),
        )

    def record(self, outbox_id: int, claim_id: str, update: OutboxUpdate, now: datetime) -> bool:
        """T-record, fenced on claim_id. False: a newer claim owns the row, or it expired."""
        cur = self._conn.execute(
            """UPDATE outbox SET state = %(state)s, platform_ref = coalesce(%(ref)s, platform_ref),
                 not_before = coalesce(%(nb)s, not_before), attempt = attempt + %(da)s,
                 last_error = %(err)s, lease_until = NULL,
                 sent_at = CASE WHEN %(state)s = 'sent' THEN %(now)s END
               WHERE id = %(id)s AND claim_id = %(cid)s AND state IN ('sending', 'ambiguous')""",
            {"state": update.state, "ref": update.platform_ref, "nb": update.not_before,
             "da": update.attempt_delta, "err": update.last_error,
             "now": now, "id": outbox_id, "cid": claim_id},
        )  # fmt: skip
        return cur.rowcount == 1

    def keep_ref_on_expired(self, outbox_id: int, claim_id: str, platform_ref: str) -> None:
        """A stale sender still delivered: keep the evidence on the expired row."""
        self._conn.execute(
            "UPDATE outbox SET platform_ref = %s WHERE id = %s AND claim_id = %s AND state = 'expired'",
            (platform_ref, outbox_id, claim_id),
        )


class SendLanes:
    """Simplified send lane: one token bucket per (account, rate class). No lease, no breaker."""

    def __init__(self, conn: Conn) -> None:
        self._conn = conn

    def configure(
        self, account: str, rate_class: str, *, per_hour: float, now: datetime, capacity: float | None = None
    ) -> None:
        cap = per_hour if capacity is None else capacity
        self._conn.execute(
            """INSERT INTO send_lane VALUES (%s, %s, %s, %s, %s, %s)
               ON CONFLICT (account, rate_class) DO UPDATE SET capacity = EXCLUDED.capacity,
                 refill_per_s = EXCLUDED.refill_per_s, tokens = EXCLUDED.tokens,
                 refilled_at = EXCLUDED.refilled_at""",
            (account, rate_class, cap, per_hour / 3600, cap, now),
        )

    def take_token(self, account: str, rate_class: str, now: datetime) -> bool:
        """Debit one token. True also when the pair has no lane (not rate limited in the mock)."""
        cur = self._conn.execute(TAKE_TOKEN_SQL, {"now": now, "a": account, "rc": rate_class})
        if cur.rowcount == 1:
            return True
        has_lane = self._conn.execute(
            "SELECT 1 FROM send_lane WHERE account = %s AND rate_class = %s", (account, rate_class)
        ).fetchone()
        return has_lane is None


# ---------------------------------------------------------------- one connection, all tables


class Repository:
    """All tables over one connection. The caller owns the transaction."""

    def __init__(self, conn: Conn) -> None:
        self.contacts = Contacts(conn)
        self.dedupe = InboundDedupe(conn)
        self.inbox = Inbox(conn)
        self.runs = Runs(conn)
        self.run_claims = RunClaims(conn)
        self.run_log = RunLog(conn)
        self.outbox = Outbox(conn)
        self.lanes = SendLanes(conn)
