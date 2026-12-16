"""Sender worker: claims one outbox row, calls the Gateway outside any transaction, records the result.

Implements 05 §3 sender phases (T-claim / call / T-record, fenced on a random `claim_id`), 06 §3 (per-effect
ambiguous policy, at most one DM in flight per contact), 06 §6 (backoff, no send after `expires_at`).
Simplified lane: a token bucket row per (account, rate_class), debited in T-claim; no lease, no breaker.
"""

import random
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta

import psycopg

from .db.connection import Conn
from .db.repository import OutboxState, OutboxUpdate, Repository
from .domain.model import EffectResultKind
from .ports import Clock, Gateway, GatewayResult, RemoteEffect
from .workers import MAX_ATTEMPTS, CrashPoints

LEASE = timedelta(seconds=60)
AMBIGUOUS_WAIT = timedelta(seconds=30)
DEFAULT_RETRY_AFTER_S = 60
BACKOFF_BASE_S, BACKOFF_CAP_S = 2, 300


@dataclass(frozen=True)
class Claim:
    """What T-claim hands to the call phase. `claim_id` is the fencing token."""

    id: int
    claim_id: str
    effect: RemoteEffect
    critical: bool
    run_id: str | None
    attempt: int
    was_ambiguous: bool


class Sender:
    def __init__(self, conn: Conn, clock: Clock, gateway: Gateway, crash: CrashPoints | None = None) -> None:
        self._conn, self._clock, self._gateway, self._db = conn, clock, gateway, Repository(conn)
        self._crash = crash or CrashPoints()

    def run_once(self) -> bool:
        self.sweep()
        try:
            claim = self.claim()
        except psycopg.errors.UniqueViolation:
            return True  # another sender took a DM to this contact first (I2): retry
        if claim is None:
            return False
        result = self.call(claim)
        self._crash.hit("sender.after_call_before_record")
        self.record(claim, result)
        return True

    def sweep(self) -> None:
        """Housekeeper: a lease that passed means unknown delivery; stale best-effort rows expire."""
        now = self._clock.now()
        with self._conn.transaction():
            self._db.outbox.mark_lapsed_leases_ambiguous(now, retry_at=now + AMBIGUOUS_WAIT)
            self._db.outbox.expire_stale_best_effort(now)

    def claim(self) -> Claim | None:
        """T-claim: one due row, a lane token, a fresh claim_id. The unique index enforces I2."""
        now = self._clock.now()
        with self._conn.transaction():
            row = self._db.outbox.lock_next_ready(now)
            if row is None:
                return None
            if not self._db.lanes.take_token(row.account, row.rate_class, now):
                return None  # bucket empty: the row stays in the backlog
            claim_id = str(uuid.uuid4())
            self._db.outbox.mark_sending(row.id, claim_id, now, lease_until=now + LEASE)
        effect = RemoteEffect(row.kind, row.effect_key, row.payload, row.platform_user_id)
        return Claim(
            row.id,
            claim_id,
            effect,
            row.critical,
            row.run_id,
            row.attempt + 1,
            was_ambiguous=row.state == "ambiguous",
        )

    def call(self, claim: Claim) -> GatewayResult:
        """No transaction open. Ambiguous policy first (06 §3): a private reply just retries
        (Meta rejects a second one); a DM or public reply is looked up before a new call."""
        if claim.was_ambiguous and claim.effect.kind != "private_reply":
            ref = self._gateway.lookup(claim.effect)
            if ref:
                return GatewayResult("ok", ref)
        try:
            return self._gateway.execute(claim.effect)
        except Exception as e:  # noqa: BLE001 - an unclassified error is retryable (06 §8)
            return GatewayResult("retryable", code=repr(e))

    def record(self, claim: Claim, res: GatewayResult) -> bool:
        """T-record, fenced on claim_id. Returns False if a newer claim owns the row."""
        now = self._clock.now()
        update, effect_result = _outcome(claim, res, now)
        with self._conn.transaction():
            if not self._db.outbox.record(claim.id, claim.claim_id, update, now):
                if res.ref:  # stale sender; keep the evidence on an expired row
                    self._db.outbox.keep_ref_on_expired(claim.id, claim.claim_id, res.ref)
                return False
            if effect_result and claim.critical and claim.run_id:
                self._db.inbox.report_effect_result(claim.id, claim.effect.effect_key, effect_result, now)
        return True


def _outcome(claim: Claim, res: GatewayResult, now: datetime) -> tuple[OutboxUpdate, EffectResultKind | None]:
    """Map a gateway result to the outbox write and the effect_result the run gets (None: no result yet)."""

    def update(
        state: OutboxState, not_before: datetime | None = None, attempt_delta: int = 0
    ) -> OutboxUpdate:
        return OutboxUpdate(state, res.ref, not_before, attempt_delta, res.code)

    match res.status:
        case "ok" | "already_replied":  # 'already replied' = our first reply landed
            return update("sent"), "ok"
        case "terminal":
            return update("failed"), "terminal"
        case "ambiguous":
            return update("ambiguous", now + AMBIGUOUS_WAIT), None
        case "throttled":  # not an effect failure: give back the attempt
            return update(
                "pending", now + timedelta(seconds=res.retry_after or DEFAULT_RETRY_AFTER_S), -1
            ), None
        case "retryable" if claim.attempt >= MAX_ATTEMPTS:
            return update("dead"), "terminal"
        case "retryable":
            # Full jitter (AWS Builders' Library): uniform in [0, min(cap, base * 2^attempt)].
            backoff = random.uniform(0, min(BACKOFF_CAP_S, BACKOFF_BASE_S * 2**claim.attempt))  # noqa: S311 - jitter, not security
            return update("pending", now + timedelta(seconds=backoff)), None
