"""Domain values: automation definitions, runs and waits, wake events, effects, conversations.

Names follow the glossary of 02 §1; the definition shape follows 04 §6 (abridged).
Pure data: no DB, no clock, no I/O.
"""

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from typing import ClassVar, Literal, NotRequired, TypedDict

# ---------------------------------------------------------------- automation definition (04 §6)

type Outcome = Literal["next", "captured", "invalid", "timeout", "failed", "undeliverable"]
type Outcomes = dict[Outcome, str]  # outcome -> next step id


class KeywordMatch(TypedDict):
    type: Literal["keyword"]
    any: list[str]
    mode: Literal["word", "contains"]


class Trigger(TypedDict):
    type: Literal["comment_received"]
    posts: Literal["any"] | list[str]
    match: KeywordMatch
    reentry: Literal["once_per_post", "once_per_contact", "every_comment"]
    max_reply_delay_s: NotRequired[int]


class ChoiceOption(TypedDict):
    value: str
    title: NotRequired[str]


class EmailCheck(TypedDict):
    type: Literal["email"]


class ChoiceCheck(TypedDict):
    type: Literal["choice"]
    options: list[ChoiceOption]


type Check = EmailCheck | ChoiceCheck


class Button(TypedDict):
    type: Literal["url"]
    title: str
    url: str


class Reprompt(TypedDict):
    text: str
    max: int


class PrivateReplyStep(TypedDict):
    type: Literal["private_reply"]
    text: str
    on: NotRequired[Outcomes]


class PublicReplyStep(TypedDict):
    type: Literal["public_reply"]
    variants: list[str]
    on: NotRequired[Outcomes]


class SendDmStep(TypedDict):
    type: Literal["send_dm"]
    text: str
    buttons: NotRequired[list[Button]]
    on: NotRequired[Outcomes]


class AskStep(TypedDict):
    """A question: `wait_for_reply` in the docs. `text` is an optional prompt sent first."""

    type: Literal["ask"]
    field: str
    check: Check
    timeout_s: int
    text: NotRequired[str]
    skip_if_known: NotRequired[bool]
    reprompt: NotRequired[Reprompt]
    on: NotRequired[Outcomes]


class EndStep(TypedDict):
    type: Literal["end"]
    on: NotRequired[Outcomes]


type Step = PrivateReplyStep | PublicReplyStep | SendDmStep | AskStep | EndStep


class Automation(TypedDict):
    """One immutable automation version."""

    automation_id: str
    version: int
    priority: int
    trigger: Trigger
    start: str
    steps: dict[str, Step]
    vars: NotRequired[dict[str, str]]


class Catalog:
    """The automations the engine knows: the live ones match new comments; any version can resume a run."""

    def __init__(self, automations: Iterable[Automation]) -> None:
        self.live = list(automations)
        self._by_version = {(a["automation_id"], a["version"]): a for a in self.live}

    def definition(self, automation_id: str, version: int) -> Automation:
        return self._by_version[(automation_id, version)]


# ---------------------------------------------------------------- run and its wait (02 §3)

type RunStatus = Literal["active", "completed", "failed", "expired", "cancelled"]
type EffectResultKind = Literal["ok", "terminal", "expired", "expired_unknown"]


@dataclass(frozen=True)
class EffectWait:
    """The run waits for the result of one critical remote effect."""

    kind: ClassVar[str] = "effect"
    effect_key: str
    since: datetime
    deadline: datetime


@dataclass(frozen=True)
class ReplyWait:
    """The run waits for a reply: an open question for one contact field."""

    kind: ClassVar[str] = "reply"
    field: str
    since: datetime
    deadline: datetime


type Wait = EffectWait | ReplyWait


class StepState(TypedDict, total=False):
    reprompts: int
    deadline: str  # ISO 8601; fixed when the question first opens


@dataclass
class Run:
    """Mutable only inside `advance`, which works on a private copy."""

    id: str
    automation_id: str
    version: int
    contact_id: int
    comment_id: str
    post_id: str | None
    comment_at: datetime
    start_key: str
    status: RunStatus = "active"
    end_reason: str | None = None
    step_id: str = ""
    visits: dict[str, int] = field(default_factory=dict[str, int])
    effect_seq: int = 0
    wait_seq: int = 0
    wait: Wait | None = None  # None only when the run is terminal
    step_state: StepState = field(default_factory=StepState)


# ---------------------------------------------------------------- wake events: what route delivers to a run


@dataclass(frozen=True)
class Triggered:
    kind: ClassVar[str] = "triggered"


@dataclass(frozen=True)
class Answered:
    kind: ClassVar[str] = "answer"
    wait_seq: int
    field: str
    value: str
    occurred_at: datetime  # platform timestamp of the newest message used


@dataclass(frozen=True)
class RepromptDue:
    kind: ClassVar[str] = "reprompt"
    wait_seq: int


@dataclass(frozen=True)
class TimerFired:
    kind: ClassVar[str] = "timer"
    wait_seq: int


@dataclass(frozen=True)
class EffectResult:
    kind: ClassVar[str] = "effect_result"
    effect_key: str
    result: EffectResultKind


type Wake = Triggered | Answered | RepromptDue | TimerFired | EffectResult
type ReplyWake = Answered | RepromptDue | TimerFired


# ---------------------------------------------------------------- effects: what advance asks the shell to do

type SendKind = Literal["private_reply", "public_reply", "send_dm"]


class Payload(TypedDict):
    text: str
    comment_id: NotRequired[str]
    buttons: NotRequired[list[Button]]


@dataclass(frozen=True)
class Send:
    """Remote effect: the shell writes it to the outbox."""

    kind: SendKind
    effect_key: str
    payload: Payload
    critical: bool
    expires_at: datetime
    first_message: bool


@dataclass(frozen=True)
class Timer:
    """The deadline of a wait: the shell writes it as a future inbox row."""

    wait_seq: int
    order_ts: datetime
    due_at: datetime


@dataclass(frozen=True)
class ReleaseStartKey:
    """The run ended before its first message was delivered: a later comment may start a new run."""


type Effect = Send | Timer | ReleaseStartKey


@dataclass
class Decision:
    """The output of one `advance` call."""

    run: Run
    effects: list[Effect] = field(default_factory=list[Effect])
    log: list[str] = field(default_factory=list[str])
    steps_entered: int = 0


# ---------------------------------------------------------------- inbound and inbox events (05 §6)

type InboundKind = Literal["comment", "message"]


@dataclass(frozen=True)
class InboundEvent:
    """One normalized platform event, as the webhook receiver hands it to ingest."""

    kind: InboundKind
    account: str
    user: str
    username: str | None
    id: str  # platform ID: comment ID or message ID
    ts: datetime
    text: str
    post_id: str | None = None


@dataclass(frozen=True)
class Comment:
    kind: ClassVar[str] = "comment"
    id: int
    order_ts: datetime
    comment_id: str
    post_id: str | None
    from_id: str
    text: str


@dataclass(frozen=True)
class Message:
    """A typed DM. Also the unit of an interpreter batch."""

    kind: ClassVar[str] = "message"
    id: int
    order_ts: datetime
    text: str


@dataclass(frozen=True)
class SettleDue:
    kind: ClassVar[str] = "settle"
    id: int
    order_ts: datetime


@dataclass(frozen=True)
class TimerDue:
    kind: ClassVar[str] = "timer"
    id: int
    order_ts: datetime
    run_id: str
    wait_seq: int


@dataclass(frozen=True)
class EffectReported:
    kind: ClassVar[str] = "effect_result"
    id: int
    order_ts: datetime
    run_id: str
    effect_key: str
    result: EffectResultKind


type InboxEvent = Comment | Message | SettleDue | TimerDue | EffectReported


# ---------------------------------------------------------------- conversation (ADR 0024)


@dataclass(frozen=True)
class OpenQuestion:
    run_id: str
    wait_seq: int
    field: str
    check: Check
    asked_at: datetime
    deadline: datetime

    @property
    def qid(self) -> str:
        return f"{self.run_id}:{self.wait_seq}"


@dataclass(frozen=True)
class Proposal:
    """An interpreter's guess: `value` answers `question_id`, read from `msg_ids`."""

    question_id: str
    value: str
    msg_ids: tuple[int, ...]


@dataclass
class Conversation:
    """The engine's view of one (account, contact) pair during one drain."""

    account: str
    user: str
    fields: dict[str, str]
    window_expires_at: datetime | None
    uninterpreted: list[Message] = field(default_factory=list[Message])
    open_questions: list[OpenQuestion] = field(default_factory=list[OpenQuestion])
    dm_in_flight: bool = False
