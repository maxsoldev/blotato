"""Ports of the hexagonal shell (02 §5): Clock, Gateway (the ChannelGateway), Interpreter.

The core and the workers depend on these protocols; adapters (FakeMeta, FakeClock, rules, LLM) plug in.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal, Protocol

from .domain.model import Message, OpenQuestion, Payload, Proposal, SendKind


class Clock(Protocol):
    def now(self) -> datetime: ...


class SystemClock:
    """The production clock. Tests use FakeClock: every query gets `now` from a clock, never SQL now()."""

    def now(self) -> datetime:
        return datetime.now(UTC)


class Interpreter(Protocol):
    """Assigns a batch of typed messages to open questions. It only proposes; our check decides."""

    def __call__(self, questions: Sequence[OpenQuestion], batch: Sequence[Message]) -> list[Proposal]: ...


@dataclass(frozen=True)
class RemoteEffect:
    """One outbox row, as the gateway sees it."""

    kind: SendKind
    effect_key: str
    payload: Payload
    user: str


type GatewayStatus = Literal["ok", "already_replied", "retryable", "throttled", "terminal", "ambiguous"]


@dataclass(frozen=True)
class GatewayResult:
    status: GatewayStatus
    ref: str | None = None  # platform message ID
    retry_after: float | None = None
    code: str | None = None


class Gateway(Protocol):
    def execute(self, effect: RemoteEffect) -> GatewayResult: ...

    def lookup(self, effect: RemoteEffect) -> str | None:
        """Find our message for this effect after an ambiguous outcome; None if it was not delivered."""
        ...
