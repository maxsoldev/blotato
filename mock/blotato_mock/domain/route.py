"""Conversation routing: `route(conversation, event, ctx) -> RouteDecision`.

Implements 05 §6 (inbound correlation, the settle batch) and ADR 0024 (independent runs, open questions):
one inbox event becomes deliveries to runs, a run to start, and contact updates.
"""

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import assert_never

from ..ports import Interpreter
from .interpret import interpret
from .model import (
    Answered,
    Automation,
    Catalog,
    Comment,
    Conversation,
    EffectReported,
    EffectResult,
    InboxEvent,
    KeywordMatch,
    Message,
    OpenQuestion,
    ReplyWait,
    RepromptDue,
    Run,
    SettleDue,
    TimerDue,
    TimerFired,
    Trigger,
    Wake,
)

WINDOW = timedelta(hours=24)  # messaging window (channel rule)
SETTLE_DEBOUNCE = timedelta(seconds=8)
SETTLE_MAX = timedelta(seconds=30)  # settle at most 30 s after the first unread message
SETTLE_HOLD = timedelta(seconds=2)  # re-arm step while a DM of ours is in flight
SETTLE_HOLD_MAX = timedelta(seconds=60)


@dataclass(frozen=True)
class RouteContext:
    now: datetime
    automations: list[Automation]  # live versions: they match new comments
    interpreter: Interpreter


@dataclass
class RouteDecision:
    deliveries: list[tuple[str, Wake]] = field(default_factory=list[tuple[str, Wake]])  # (run_id, wake)
    start: Automation | None = None  # automation to start for this comment
    ignored: bool = False
    window_expires_at: datetime | None = None
    settle_due: datetime | None = None
    hold_until: datetime | None = None  # keep the row pending until then
    fields: dict[str, str] = field(default_factory=dict[str, str])  # accepted answers -> contact fields
    used: dict[int, str] = field(default_factory=dict[int, str])  # message id -> question that used it
    interpreted: list[int] = field(default_factory=list[int])  # message ids in this batch
    log: list[str] = field(default_factory=list[str])


def route(conv: Conversation, event: InboxEvent, ctx: RouteContext) -> RouteDecision:
    """Turn one inbox event into deliveries to runs (05 §6)."""
    rd = RouteDecision()
    match event:
        case Comment():
            _route_comment(conv, event, ctx, rd)
        case Message():
            rd.window_expires_at = max(t for t in (conv.window_expires_at, event.order_ts + WINDOW) if t)
            first = min([m.order_ts for m in conv.uninterpreted] + [event.order_ts])
            rd.settle_due = min(event.order_ts + SETTLE_DEBOUNCE, first + SETTLE_MAX)
        case SettleDue():
            _route_settle(conv, ctx, rd)
        case TimerDue():
            rd.deliveries.append((event.run_id, TimerFired(event.wait_seq)))
        case EffectReported():
            rd.deliveries.append((event.run_id, EffectResult(event.effect_key, event.result)))
        case _:
            assert_never(event)
    return rd


def open_questions(runs: Iterable[Run], catalog: Catalog) -> list[OpenQuestion]:
    """The conversation's open questions: every active run that waits for a reply."""
    questions: list[OpenQuestion] = []
    for r in runs:
        if r.status == "active" and isinstance(r.wait, ReplyWait):
            step = catalog.definition(r.automation_id, r.version)["steps"][r.step_id]
            if step["type"] != "ask":
                raise ValueError(f"run {r.id} waits for a reply in a {step['type']} step")
            questions.append(
                OpenQuestion(r.id, r.wait_seq, r.wait.field, step["check"], r.wait.since, r.wait.deadline)
            )
    return questions


# ---------------------------------------------------------------- comments


def _route_comment(conv: Conversation, ev: Comment, ctx: RouteContext, rd: RouteDecision) -> None:
    if ev.from_id == conv.account:
        rd.ignored = True
        rd.log.append("own comment ignored")
        return
    text = ev.text.lower()
    matches = [a for a in ctx.automations if _trigger_match(a["trigger"], ev.post_id, text)]
    if not matches:
        rd.ignored = True
        rd.log.append("no automation matched")
        return
    rd.start = max(matches, key=lambda a: a["priority"])  # one run per comment (ADR 0009)


def _trigger_match(trigger: Trigger, post: str | None, text: str) -> bool:
    posts = trigger["posts"]
    in_scope = posts == "any" or post in posts
    return trigger["type"] == "comment_received" and in_scope and _keyword_match(trigger["match"], text)


def _keyword_match(match: KeywordMatch, text: str) -> bool:
    words = [k.lower() for k in match["any"]]
    if match["mode"] == "contains":
        return any(k in text for k in words)
    return any(re.search(rf"\b{re.escape(k)}\b", text) for k in words)


# ---------------------------------------------------------------- settle


def _route_settle(conv: Conversation, ctx: RouteContext, rd: RouteDecision) -> None:
    """Interpret the settled batch; accept values; reprompt only the newest question (ADR 0024)."""
    batch = sorted(conv.uninterpreted, key=lambda m: (m.order_ts, m.id))
    if not batch:
        return
    if conv.dm_in_flight and ctx.now < batch[0].order_ts + SETTLE_HOLD_MAX:
        rd.hold_until = ctx.now + SETTLE_HOLD
        rd.log.append("settle held: a DM of ours is in flight")
        return
    questions, ts_of = conv.open_questions, {m.id: m.order_ts for m in batch}
    accepted = interpret(questions, batch, ctx.interpreter)
    rd.interpreted = [m.id for m in batch]
    for fld, (value, ids) in accepted.items():
        rd.fields[fld] = value
        occurred_at = max(ts_of[i] for i in ids)
        for q in questions:
            if q.field == fld:  # one value answers every question for that field
                rd.deliveries.append((q.run_id, Answered(q.wait_seq, fld, value, occurred_at)))
                for i in ids:
                    rd.used.setdefault(i, q.qid)
    if not accepted and questions:
        newest = max(questions, key=lambda q: q.asked_at)
        if any(m.order_ts > newest.asked_at for m in batch):
            rd.deliveries.append((newest.run_id, RepromptDue(newest.wait_seq)))
    rd.log.append(f"settled batch of {len(batch)}: accepted {sorted(accepted)}")
