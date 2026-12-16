"""Test adapters for the ports: FakeClock, FakeMeta (the Gateway), FakeLlmInterpreter.

Implements the fake gateway of 06 §11 (inject 429, terminal, timeout-after-send; Meta's
one-private-reply-per-comment rule; `lookup` for ambiguous outcomes) and the Interpreter port of 02 §5.
"""

import threading
import time
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

from ..domain.model import Message, OpenQuestion, Proposal, SendKind
from ..ports import Clock, GatewayResult, RemoteEffect
from .events import next_id

START = datetime(2026, 1, 5, 12, 0, tzinfo=UTC)
DM_KINDS: tuple[SendKind, ...] = ("private_reply", "send_dm")


class FakeClock:
    """Time moves only when a test calls `advance`. Thread-safe: workers read it from many threads."""

    def __init__(self, start: datetime = START) -> None:
        self._t, self._lock = start, threading.Lock()

    def now(self) -> datetime:
        with self._lock:
            return self._t

    def advance(self, **delta: float) -> None:
        with self._lock:
            self._t += timedelta(**delta)


type FaultMode = Literal["terminal", "429", "retryable", "timeout_after_send"]


@dataclass
class _Fault:
    kind: SendKind
    mode: FaultMode
    times: int
    retry_after: float


@dataclass(frozen=True)
class Call:
    """One delivered call, as Meta saw it."""

    at: datetime | None
    kind: SendKind
    user: str
    text: str
    effect_key: str
    ref: str


class FakeMeta:
    def __init__(self, clock: Clock | None = None, latency_s: float = 0.0) -> None:
        self.clock, self.latency_s = clock, latency_s
        self.calls: list[Call] = []  # delivered calls only
        self.max_dm_in_flight = 0  # per contact, observed during calls
        self._faults: list[_Fault] = []
        self._replied: set[str] = set()  # comment IDs with a private reply
        self._delivered: dict[str, str] = {}  # effect_key -> ref
        self._in_flight: Counter[str] = Counter()
        self._lock = threading.Lock()

    def inject(self, kind: SendKind, mode: FaultMode, times: int = 1, retry_after: float = 60) -> None:
        """`timeout_after_send`: the call is delivered, then the answer is lost."""
        self._faults.append(_Fault(kind, mode, times, retry_after))

    def execute(self, effect: RemoteEffect) -> GatewayResult:
        is_dm = effect.kind in DM_KINDS
        with self._lock:
            if is_dm:
                self._in_flight[effect.user] += 1
                self.max_dm_in_flight = max(self.max_dm_in_flight, self._in_flight[effect.user])
            fault = self._take_fault(effect.kind)
        try:
            if self.latency_s:
                time.sleep(self.latency_s)
            with self._lock:
                return self._execute(effect, fault)
        finally:
            if is_dm:
                with self._lock:
                    self._in_flight[effect.user] -= 1

    def lookup(self, effect: RemoteEffect) -> str | None:
        """Find our message for this effect (Conversations API / comment replies in the real gateway)."""
        with self._lock:
            return self._delivered.get(effect.effect_key)

    def sent(self, kind: SendKind | None = None, user: str | None = None) -> list[Call]:
        with self._lock:
            return [c for c in self.calls if kind in (None, c.kind) and user in (None, c.user)]

    def _execute(self, effect: RemoteEffect, fault: _Fault | None) -> GatewayResult:
        mode = fault.mode if fault else None
        if mode == "terminal":
            return GatewayResult("terminal", code="fake_terminal")
        if mode == "429" and fault:
            return GatewayResult("throttled", retry_after=fault.retry_after)
        if mode == "retryable":
            return GatewayResult("retryable", code="fake_5xx")
        comment_id = effect.payload.get("comment_id")
        if effect.kind == "private_reply" and comment_id:
            if comment_id in self._replied:
                return GatewayResult("already_replied", code="already_replied")
            self._replied.add(comment_id)
        ref = f"m{next_id()}"
        at = self.clock.now() if self.clock else None
        self.calls.append(Call(at, effect.kind, effect.user, effect.payload["text"], effect.effect_key, ref))
        self._delivered[effect.effect_key] = ref
        return GatewayResult("ambiguous") if mode == "timeout_after_send" else GatewayResult("ok", ref)

    def _take_fault(self, kind: SendKind) -> _Fault | None:
        for f in self._faults:
            if f.kind == kind and f.times > 0:
                f.times -= 1
                return f
        return None


class FakeLlmInterpreter:
    """Interpreter adapter that returns canned proposals, or fails (then the core uses rules)."""

    def __init__(self, canned: list[Proposal] | None = None, *, fail: bool = False) -> None:
        self.canned, self.fail, self.calls = canned or [], fail, 0

    def __call__(self, questions: Sequence[OpenQuestion], batch: Sequence[Message]) -> list[Proposal]:  # noqa: ARG002 - canned answer
        self.calls += 1
        if self.fail:
            raise TimeoutError("fake LLM timeout")
        return self.canned
