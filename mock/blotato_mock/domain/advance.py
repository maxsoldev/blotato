"""The run state machine: `advance(run, wake, ctx) -> Decision`.

Implements 02 §3 (the pure core, rules inside advance) and 05 §5 (the deadline rule).
Every input is an argument, every output is a value: the shell writes the Decision in one transaction.
"""

import copy
import hashlib
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import assert_never

from .model import (
    Answered,
    AskStep,
    Automation,
    Button,
    Decision,
    EffectResult,
    EffectResultKind,
    EffectWait,
    Outcome,
    Payload,
    ReleaseStartKey,
    ReplyWait,
    ReplyWake,
    RepromptDue,
    Run,
    RunStatus,
    Send,
    SendKind,
    Step,
    Timer,
    TimerFired,
    Triggered,
    Wake,
)

GRACE = timedelta(seconds=30)  # a reply timer is due at deadline + grace (05 §5)
PUBLIC_REPLY_TTL = timedelta(hours=2)
DEFAULT_REPLY_DELAY_S = 7 * 86400 - 3600  # private reply: comment + 7 d - 1 h
MAX_STEPS_PER_CALL = 20
VISIT_CAP = 10
DEFAULT_MAX_REPROMPTS = 2

# The run waits on a critical effect; a best-effort effect is fire and forget (02 §1).
CRITICAL: dict[SendKind, bool] = {"private_reply": True, "public_reply": False, "send_dm": True}

# End of an unwired outcome (04 §6). `undeliverable` depends on the step type: see `_exit`.
DEFAULT_END: dict[Outcome, tuple[RunStatus, str]] = {
    "failed": ("failed", "effect_failed"),
    "invalid": ("failed", "invalid_input"),
    "timeout": ("expired", "reply_timeout"),
}


@dataclass(frozen=True)
class AdvanceContext:
    """Everything `advance` may read besides the run itself."""

    definition: Automation
    fields: dict[str, str]  # contact fields on file
    username: str | None
    window_expires_at: datetime | None
    now: datetime


def effect_key(run_id: str, effect_seq: int, step_id: str, visit: int) -> str:
    return hashlib.sha256(f"{run_id}|{effect_seq}|{step_id}|{visit}".encode()).hexdigest()[:24]


def advance(run: Run, wake: Wake, ctx: AdvanceContext) -> Decision:
    """Move one run by one wake event. Stale guard first: a wake for an old wait is a no-op."""
    d = Decision(copy.deepcopy(run))
    wait = run.wait
    if run.status != "active":
        d.log.append(f"ignored {wake.kind}: run is {run.status}")
        return d
    match wake:
        case Triggered():
            _enter(d, ctx, ctx.definition["start"])
        case EffectResult():
            if isinstance(wait, EffectWait) and wake.effect_key == wait.effect_key:
                _on_effect_result(d, ctx, wake.result)
            else:
                d.log.append(f"stale effect_result {wake.effect_key}")
        case Answered() | RepromptDue() | TimerFired():
            if isinstance(wait, ReplyWait) and wake.wait_seq == run.wait_seq:
                _on_reply_wake(d, ctx, wake, wait)
            else:
                d.log.append(f"stale {wake.kind} ws={wake.wait_seq} (run ws={run.wait_seq})")
        case _:
            assert_never(wake)
    return d


# ---------------------------------------------------------------- wakes


def _on_effect_result(d: Decision, ctx: AdvanceContext, result: EffectResultKind) -> None:
    step = _step(ctx, d.run.step_id)
    if result == "ok":
        d.log.append(f"{step['type']} delivered")
        if step["type"] == "ask":  # the prompt or reprompt went out: now the question is open
            _open_question(d, ctx, step)
        else:
            _exit(d, ctx, "next")
        return
    if step["type"] == "private_reply" and result in ("terminal", "expired"):
        d.effects.append(ReleaseStartKey())
    match result:
        case "terminal":
            _exit(d, ctx, "failed")
        case "expired":
            _exit(d, ctx, "undeliverable")
        case "expired_unknown":  # maybe delivered: no public reply, keep start_key
            _end(d, "expired", "delivery_unknown")


def _on_reply_wake(d: Decision, ctx: AdvanceContext, wake: ReplyWake, wait: ReplyWait) -> None:
    match wake:
        case TimerFired():
            _exit(d, ctx, "timeout")
        case Answered():
            # Deadline rule (05 §5): an answer counts only if Meta's timestamp is before the deadline.
            if wake.occurred_at >= wait.deadline:
                d.log.append("answer after deadline: timeout first")
                _exit(d, ctx, "timeout")
            else:
                d.log.append(f"captured {wake.field}")
                _exit(d, ctx, "captured")
        case RepromptDue():
            _reprompt(d, ctx)


def _reprompt(d: Decision, ctx: AdvanceContext) -> None:
    step, state = _ask_step(ctx, d.run.step_id), d.run.step_state
    cfg, sent = step.get("reprompt"), state.get("reprompts", 0)
    if cfg is None or sent >= cfg.get("max", DEFAULT_MAX_REPROMPTS):
        _exit(d, ctx, "invalid")
        return
    state["reprompts"] = sent + 1
    _send_dm(d, ctx, cfg["text"])


# ---------------------------------------------------------------- steps and outcomes


def _step(ctx: AdvanceContext, step_id: str) -> Step:
    return ctx.definition["steps"][step_id]


def _ask_step(ctx: AdvanceContext, step_id: str) -> AskStep:
    step = _step(ctx, step_id)
    if step["type"] != "ask":
        raise ValueError(f"step {step_id} waits for a reply but is a {step['type']} step")
    return step


def _exit(d: Decision, ctx: AdvanceContext, outcome: Outcome) -> None:
    """Follow a wired outcome, or end the run with the default status of an unwired one (04 §6)."""
    step = _step(ctx, d.run.step_id)
    target = step.get("on", {}).get(outcome)
    if target:
        _enter(d, ctx, target)
    elif outcome == "undeliverable":
        _end(d, "expired", "reply_window_passed" if step["type"] == "private_reply" else "window_closed")
    elif outcome in DEFAULT_END:
        _end(d, *DEFAULT_END[outcome])
    else:
        raise ValueError(f"step {d.run.step_id}: outcome {outcome!r} is not wired")


def _end(d: Decision, status: RunStatus, reason: str | None) -> None:
    r = d.run
    r.status, r.end_reason, r.wait = status, reason, None
    d.log.append(f"run {status}" + (f" ({reason})" if reason else ""))


def _enter(d: Decision, ctx: AdvanceContext, step_id: str) -> None:
    r = d.run
    d.steps_entered += 1
    r.visits[step_id] = r.visits.get(step_id, 0) + 1
    if d.steps_entered > MAX_STEPS_PER_CALL or r.visits[step_id] > VISIT_CAP:
        _end(d, "failed", "loop_limit")
        return
    r.step_id, r.step_state, r.wait = step_id, {}, None
    step = _step(ctx, step_id)
    d.log.append(f"enter {step_id} ({step['type']})")
    match step["type"]:
        case "end":
            _end(d, "completed", None)
        case "private_reply":
            delay = ctx.definition["trigger"].get("max_reply_delay_s", DEFAULT_REPLY_DELAY_S)
            payload: Payload = {"comment_id": r.comment_id, "text": _render(step["text"], ctx)}
            _emit(d, ctx, "private_reply", payload, r.comment_at + timedelta(seconds=delay))
        case "public_reply":
            variants = step["variants"]
            text = variants[int(effect_key(r.id, 0, step_id, 0), 16) % len(variants)]  # hash, not random
            _emit(
                d,
                ctx,
                "public_reply",
                {"comment_id": r.comment_id, "text": text},
                r.comment_at + PUBLIC_REPLY_TTL,
            )
            _exit(d, ctx, "next")
        case "send_dm":
            _send_dm(d, ctx, step["text"], step.get("buttons", []))
        case "ask":
            _enter_ask(d, ctx, step)


def _enter_ask(d: Decision, ctx: AdvanceContext, step: AskStep) -> None:
    if step.get("skip_if_known", True) and step["field"] in ctx.fields:
        d.log.append(f"skip {d.run.step_id}: {step['field']} on file")
        _exit(d, ctx, "captured")
    elif prompt := step.get("text"):
        _send_dm(d, ctx, prompt)  # prompt first; the question opens on its result
    else:
        _open_question(d, ctx, step)


# ---------------------------------------------------------------- effects and waits


def _send_dm(d: Decision, ctx: AdvanceContext, text: str, buttons: list[Button] | None = None) -> None:
    """Window guard (02 §3 rule 3): no DM outside the messaging window."""
    window = ctx.window_expires_at
    if window is None or ctx.now >= window:
        d.log.append("messaging window closed")
        _exit(d, ctx, "undeliverable")
        return
    rendered: list[Button] = [{**b, "url": _render(b["url"], ctx)} for b in buttons or []]
    _emit(d, ctx, "send_dm", {"text": _render(text, ctx), "buttons": rendered}, window)


def _emit(d: Decision, ctx: AdvanceContext, kind: SendKind, payload: Payload, expires_at: datetime) -> None:
    """Queue one remote effect. The key is deterministic, so a replayed decision makes the same key."""
    r = d.run
    r.effect_seq += 1
    key = effect_key(r.id, r.effect_seq, r.step_id, r.visits[r.step_id])
    critical = CRITICAL[kind]
    d.effects.append(Send(kind, key, payload, critical, expires_at, first_message=kind == "private_reply"))
    d.log.append(f"emit {kind} {key[:8]}")
    if critical:
        _start_wait(d, EffectWait(key, ctx.now, expires_at), due_at=expires_at)


def _open_question(d: Decision, ctx: AdvanceContext, step: AskStep) -> None:
    """The deadline is fixed on first open and kept across reprompts (05 §5)."""
    state = d.run.step_state
    if "deadline" not in state:
        state["deadline"] = (ctx.now + timedelta(seconds=step["timeout_s"])).isoformat()
    deadline = datetime.fromisoformat(state["deadline"])
    _start_wait(d, ReplyWait(step["field"], ctx.now, deadline), due_at=deadline + GRACE)
    d.log.append(f"open question {step['field']} ws={d.run.wait_seq}")


def _start_wait(d: Decision, wait: EffectWait | ReplyWait, due_at: datetime) -> None:
    """A new wait gets a new wait_seq; every older wake becomes stale. Its timer is the deadline."""
    r = d.run
    r.wait_seq += 1
    r.wait = wait
    d.effects.append(Timer(r.wait_seq, wait.deadline, due_at))


def _render(text: str, ctx: AdvanceContext) -> str:
    contact = {"username": ctx.username, **ctx.fields}
    variables = ctx.definition.get("vars", {})

    def sub(m: re.Match[str]) -> str:
        source: dict[str, str] | dict[str, str | None] = variables if m[1] == "vars" else contact
        return str(source.get(m[2]) or "")

    return re.sub(r"\{\{(vars|contact)\.(\w+)\}\}", sub, text)
