"""Engine worker: claims one conversation, drains its due inbox rows, calls route() then advance().

Implements 05 §3 (engine transaction: claim with `FOR UPDATE OF contact SKIP LOCKED`, fenced 'done',
attempts + backoff in a separate transaction, 'dead' at 5), 05 §5 (timers as inbox rows, settle timer),
06 §6 (effect-wait deadline) and the run_claim rules of ADR 0009 (04 §3).
"""

import uuid
from collections.abc import Iterable
from datetime import datetime, timedelta

from .db.connection import Conn
from .db.repository import ContactRow, Repository
from .domain.advance import AdvanceContext, advance
from .domain.interpret import rules_interpreter
from .domain.model import (
    Automation,
    Catalog,
    Comment,
    Conversation,
    Decision,
    EffectResult,
    EffectWait,
    InboxEvent,
    Message,
    ReleaseStartKey,
    Run,
    Send,
    SettleDue,
    Timer,
    TimerDue,
    Triggered,
    Wake,
)
from .domain.route import RouteContext, RouteDecision, open_questions, route
from .ports import Clock, Interpreter
from .workers import MAX_ATTEMPTS, Crash, CrashPoints

LEASE_GRACE = timedelta(seconds=30)  # effect deadline while a sender holds the row: re-check after its lease

START_KEYS = {
    "once_per_post": "{a}:{contact}:{post}",
    "once_per_contact": "{a}:{contact}",
    "every_comment": "{a}:{comment}",
}


class Engine:
    """A stateless worker: all state of one unit of work lives in a `_Drain`, dropped at commit."""

    def __init__(
        self,
        conn: Conn,
        clock: Clock,
        automations: Iterable[Automation],
        interpreter: Interpreter = rules_interpreter,
        crash: CrashPoints | None = None,
    ) -> None:
        self._conn, self._clock, self._db = conn, clock, Repository(conn)
        self._catalog, self._interpreter = Catalog(automations), interpreter
        self._crash = crash or CrashPoints()

    def run_once(self) -> bool:
        now = self._clock.now()
        drain: _Drain | None = None
        try:
            with self._conn.transaction():
                contact_id = self._db.inbox.claim_due_conversation(now)
                if contact_id is None:
                    return False
                # A new statement takes a new snapshot: it sees every row committed before the lock (05 §3).
                drain = _Drain(
                    self._db, self._catalog, self._interpreter, self._db.contacts.get(contact_id), now
                )
                drain.apply_due_rows()
                self._crash.hit("engine.before_commit")
        except Crash:
            raise
        except Exception as e:
            if drain is None or drain.current_row_id is None:
                raise
            self._db.inbox.record_failure(drain.current_row_id, e, now, MAX_ATTEMPTS)
        return True


class _Drain:
    """One engine transaction for one conversation. Holds the in-memory view the rows update."""

    def __init__(
        self, db: Repository, catalog: Catalog, interpreter: Interpreter, contact: ContactRow, now: datetime
    ) -> None:
        self._db, self._catalog, self._interpreter = db, catalog, interpreter
        self._contact, self._now = contact, now
        self.current_row_id: int | None = None
        self._rows = db.inbox.due_rows(contact, now)
        self._runs = {r.id: r for r in db.runs.active_for_contact(contact.id)}
        self._conv = Conversation(
            contact.account,
            contact.platform_user_id,
            dict(contact.fields),
            contact.window_expires_at,
            db.inbox.uninterpreted_messages(contact),
        )

    def apply_due_rows(self) -> None:
        for row in self._rows:
            self.current_row_id = row.id
            self._apply(row.to_event())

    # ------------------------------------------------------------ one inbox row

    def _apply(self, ev: InboxEvent) -> None:
        if isinstance(ev, SettleDue) and self._db.inbox.due_at(ev.id) > self._now:
            return  # a message in this drain moved the settle timer
        rd = self._decide(ev)
        for line in rd.log:
            self._db.run_log.write(None, self._now, f"{ev.kind}#{ev.id} {self._conv.user}: {line}")
        for run_id, wake in rd.deliveries:
            self._advance(run_id, wake, ev.id)
        if rd.hold_until:
            self._db.inbox.postpone(ev.id, rd.hold_until)
        else:
            self._db.inbox.close(ev.id, "ignored" if rd.ignored else "done")

    def _decide(self, ev: InboxEvent) -> RouteDecision:
        """The effect-wait deadline is a shell decision (it reads the outbox); everything else is `route`."""
        if isinstance(ev, TimerDue):
            run = self._run(ev.run_id)
            if run and isinstance(run.wait, EffectWait) and ev.wait_seq == run.wait_seq:
                wake = self._effect_deadline(run, run.wait)
                return RouteDecision(deliveries=[(run.id, wake)] if wake else [])
        if isinstance(ev, SettleDue):
            self._conv.dm_in_flight = self._db.outbox.dm_in_flight(self._contact.id)
        self._conv.open_questions = open_questions(self._runs.values(), self._catalog)
        rd = route(self._conv, ev, RouteContext(self._now, self._catalog.live, self._interpreter))
        self._apply_route(ev, rd)
        return rd

    def _apply_route(self, ev: InboxEvent, rd: RouteDecision) -> None:
        conv, contact, now = self._conv, self._contact, self._now
        if rd.window_expires_at:
            conv.window_expires_at = rd.window_expires_at
            self._db.contacts.set_window(contact.id, rd.window_expires_at)
        if isinstance(ev, Message):
            conv.uninterpreted.append(ev)
        if rd.settle_due:
            first = min(m.order_ts for m in conv.uninterpreted)
            self._db.inbox.schedule_settle(contact, first, rd.settle_due, now)
        if rd.fields:
            conv.fields.update(rd.fields)
            self._db.contacts.merge_fields(contact.id, rd.fields)
        for message_id in rd.interpreted:
            self._db.inbox.mark_interpreted(message_id, rd.used.get(message_id), now)
        done = set(rd.interpreted)
        conv.uninterpreted = [m for m in conv.uninterpreted if m.id not in done]
        if rd.start and isinstance(ev, Comment):
            self._start_run(rd.start, ev, rd)

    def _start_run(self, automation: Automation, ev: Comment, rd: RouteDecision) -> None:
        """run_claim rows: one run per comment (I3) and the re-entry rule (ADR 0009)."""
        start_key = START_KEYS[automation["trigger"]["reentry"]].format(
            a=automation["automation_id"], contact=self._contact.id, post=ev.post_id, comment=ev.comment_id
        )
        run_id = str(uuid.uuid4())
        claims = (
            (f"trigger:{self._conv.account}:{ev.comment_id}", "duplicate comment"),
            (start_key, "reentry"),
        )
        for key, why in claims:
            if not self._db.run_claims.try_claim(key, run_id, self._now):
                rd.log.append(f"trigger_skipped ({why})")
                return
        self._runs[run_id] = Run(
            run_id,
            automation["automation_id"],
            automation["version"],
            self._contact.id,
            ev.comment_id,
            ev.post_id,
            ev.order_ts,
            start_key,
            step_id=automation["start"],
        )
        rd.deliveries.append((run_id, Triggered()))

    # ------------------------------------------------------------ runs

    def _run(self, run_id: str) -> Run | None:
        if run_id not in self._runs:
            found = self._db.runs.get(run_id, self._contact.id)
            if found is None:
                return None
            self._runs[run_id] = found
        return self._runs[run_id]

    def _advance(self, run_id: str, wake: Wake, row_id: int) -> None:
        run = self._run(run_id)
        if run is None:
            self._db.run_log.write(None, self._now, f"no run {run_id} for {wake.kind}")
            return
        ctx = AdvanceContext(
            self._catalog.definition(run.automation_id, run.version),
            dict(self._conv.fields),
            self._contact.username,
            self._conv.window_expires_at,
            self._now,
        )
        decision = advance(run, wake, ctx)
        self._save(run, decision, row_id)
        self._runs[run_id] = decision.run

    def _save(self, old: Run, d: Decision, row_id: int) -> None:
        """Write run, outbox rows, timers, claims and log in the drain transaction."""
        r, db, now = d.run, self._db, self._now
        db.runs.save(r, self._contact.account, now)
        if old.wait and (r.wait_seq != old.wait_seq or r.status != "active"):
            db.inbox.drop_timer(r.id, old.wait_seq, keep_row_id=row_id)
        for e in d.effects:
            match e:
                case Send():
                    db.outbox.queue(e, self._contact, r.id, now)
                case Timer():
                    db.inbox.add_timer(self._contact, r.id, e, now)
                case ReleaseStartKey():
                    db.run_claims.release(r.start_key)
        for line in d.log:
            db.run_log.write(r.id, now, line)

    def _effect_deadline(self, run: Run, wait: EffectWait) -> EffectResult | None:
        """Effect-wait deadline (06 §6): expire a pending/ambiguous row; re-arm while a sender holds it."""
        row = self._db.outbox.lock_status(wait.effect_key)
        if row.state in ("pending", "ambiguous"):
            self._db.outbox.expire(row.id)
            return EffectResult(wait.effect_key, "expired" if row.state == "pending" else "expired_unknown")
        if row.state == "sending":
            due = max(row.lease_until or self._now, self._now) + LEASE_GRACE
            self._db.inbox.add_timer(self._contact, run.id, Timer(run.wait_seq, due, due), self._now)
            self._db.run_log.write(run.id, self._now, "effect deadline: row is sending, timer re-armed")
        return None  # terminal: its own effect_result is on the way
