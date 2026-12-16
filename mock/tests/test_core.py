"""Table tests for the pure core: advance, route, interpreter. No DB."""

from datetime import UTC, datetime, timedelta

import pytest

from blotato_mock.domain.advance import GRACE, AdvanceContext, advance
from blotato_mock.domain.automations import PRICING, SHIRT
from blotato_mock.domain.interpret import interpret, rules_interpreter
from blotato_mock.domain.model import (
    Answered,
    Automation,
    Check,
    Comment,
    Conversation,
    Decision,
    EffectResult,
    EffectResultKind,
    EffectWait,
    Message,
    OpenQuestion,
    Proposal,
    ReleaseStartKey,
    ReplyWait,
    RepromptDue,
    Run,
    Send,
    SettleDue,
    Timer,
    TimerFired,
    Triggered,
    Wake,
)
from blotato_mock.domain.route import RouteContext, RouteDecision, route
from blotato_mock.ports import Interpreter
from blotato_mock.testing.fakes import FakeLlmInterpreter

T0 = datetime(2026, 1, 5, 12, tzinfo=UTC)


def ctx(
    now: datetime = T0,
    fields: dict[str, str] | None = None,
    window: datetime | None = T0 + timedelta(hours=24),
    definition: Automation = PRICING,
) -> AdvanceContext:
    return AdvanceContext(definition, fields or {}, "jane", window, now)


def new_run() -> Run:
    return Run("R1", "A1", 3, 1, "C1", "P1", T0, "A1:1:P1", step_id="ask_email")


def effect_wait(run: Run) -> EffectWait:
    assert isinstance(run.wait, EffectWait), run.wait
    return run.wait


def reply_wait(run: Run) -> ReplyWait:
    assert isinstance(run.wait, ReplyWait), run.wait
    return run.wait


def result_of(run: Run, result: EffectResultKind) -> EffectResult:
    """The effect result for the effect this run waits on."""
    return EffectResult(effect_wait(run).effect_key, result)


def run_to_question() -> Decision:
    """Trigger, then private reply ok: the run has an open email question."""
    d = advance(new_run(), Triggered(), ctx())
    return advance(d.run, result_of(d.run, "ok"), ctx())


def test_trigger_emits_private_reply_and_waits_on_it():
    d = advance(new_run(), Triggered(), ctx())
    sends = [e for e in d.effects if isinstance(e, Send)]
    assert [s.kind for s in sends] == ["private_reply"]
    effect_wait(d.run)
    assert d.run.wait_seq == 1
    assert sends[0].expires_at == T0 + timedelta(days=7) - timedelta(hours=1)


def test_private_reply_ok_posts_public_reply_and_opens_question():
    d = run_to_question()
    assert [e.kind for e in d.effects if isinstance(e, Send)] == ["public_reply"]
    assert reply_wait(d.run).field == "email"
    timer = next(e for e in d.effects if isinstance(e, Timer))
    assert timer.due_at == timer.order_ts + GRACE


@pytest.mark.parametrize(
    ("result", "status", "reason", "released"),
    [
        ("terminal", "failed", "effect_failed", True),
        ("expired", "expired", "reply_window_passed", True),
        ("expired_unknown", "expired", "delivery_unknown", False),
    ],
)
def test_private_reply_failure_paths_post_no_public_reply(
    result: EffectResultKind, status: str, reason: str, released: bool
):
    d = advance(new_run(), Triggered(), ctx())
    d = advance(d.run, result_of(d.run, result), ctx())
    assert (d.run.status, d.run.end_reason) == (status, reason)
    assert not [e for e in d.effects if isinstance(e, Send)]
    assert any(isinstance(e, ReleaseStartKey) for e in d.effects) == released


@pytest.mark.parametrize(
    "wake",
    [
        TimerFired(wait_seq=1),  # timer of the old effect wait
        EffectResult("other", "ok"),
        Answered(wait_seq=99, field="email", value="a@b.co", occurred_at=T0),
    ],
)
def test_stale_wake_is_a_no_op(wake: Wake):
    d = run_to_question()
    after = advance(d.run, wake, ctx())
    assert after.run == d.run
    assert not after.effects


def test_answer_after_deadline_is_timeout_first():
    q = run_to_question().run
    deadline = reply_wait(q).deadline
    late = Answered(q.wait_seq, "email", "a@b.co", occurred_at=deadline)
    d = advance(q, late, ctx(now=deadline + timedelta(seconds=10)))
    assert (d.run.status, d.run.end_reason) == ("expired", "reply_timeout")


def test_two_reprompts_get_distinct_keys_then_invalid():
    r, keys = run_to_question().run, list[str]()
    for _ in range(2):
        d = advance(r, RepromptDue(r.wait_seq), ctx())
        keys.append(effect_wait(d.run).effect_key)
        r = advance(d.run, result_of(d.run, "ok"), ctx()).run
        reply_wait(r)
    assert len(set(keys)) == 2
    d = advance(r, RepromptDue(r.wait_seq), ctx())
    assert (d.run.status, d.run.end_reason) == ("failed", "invalid_input")


def test_deadline_kept_across_reprompts():
    r = run_to_question().run
    deadline = reply_wait(r).deadline
    later = ctx(now=T0 + timedelta(hours=5))
    d = advance(r, RepromptDue(r.wait_seq), later)
    r = advance(d.run, result_of(d.run, "ok"), later).run
    assert reply_wait(r).deadline == deadline


def test_known_field_skips_question():
    known = ctx(fields={"email": "a@b.co"})
    d = advance(new_run(), Triggered(), known)
    d = advance(d.run, result_of(d.run, "ok"), known)
    assert d.run.step_id == "send_link"
    effect_wait(d.run)


def test_send_dm_outside_window_is_undeliverable():
    q = run_to_question().run
    d = advance(q, Answered(q.wait_seq, "email", "a@b.co", T0), ctx(window=T0 - timedelta(seconds=1)))
    assert (d.run.status, d.run.end_reason) == ("expired", "window_closed")


# ---------------------------------------------------------------- interpreter and route

EMAIL: Check = {"type": "email"}
_size_step = SHIRT["steps"]["wait_size"]
assert _size_step["type"] == "ask"
SIZE: Check = _size_step["check"]


def q(run_id: str, field: str, check: Check, asked_min: int) -> OpenQuestion:
    return OpenQuestion(run_id, 2, field, check, T0 + timedelta(minutes=asked_min), T0 + timedelta(days=3))


@pytest.mark.parametrize(
    ("questions", "texts", "expected"),
    [
        ([q("R1", "email", EMAIL, 0)], ["my email is", "Jane@X.com thanks"], {"email": "jane@x.com"}),
        ([q("R1", "email", EMAIL, 0)], ["no thanks"], {}),
        (
            [q("R1", "email", EMAIL, 0), q("R2", "size", SIZE, 1)],
            ["jane@x.com, size M"],
            {"email": "jane@x.com", "size": "M"},
        ),
        ([q("R2", "size", SIZE, 1)], ["Large please"], {"size": "L"}),
        # two questions want the same kind of value: the newest wins
        ([q("R1", "email", EMAIL, 0), q("R2", "work_email", EMAIL, 5)], ["a@b.co"], {"work_email": "a@b.co"}),
    ],
)
def test_rules_interpreter(questions: list[OpenQuestion], texts: list[str], expected: dict[str, str]):
    batch = [Message(i, T0 + timedelta(hours=1, seconds=i), t) for i, t in enumerate(texts)]
    got = interpret(questions, batch, rules_interpreter)
    assert {f: v for f, (v, _) in got.items()} == expected


def conv(questions: list[OpenQuestion], texts: list[str], *, dm_in_flight: bool = False) -> Conversation:
    msgs = [Message(i, T0 + timedelta(hours=1, seconds=i), t) for i, t in enumerate(texts)]
    return Conversation("ca1", "U1", {}, None, msgs, questions, dm_in_flight)


def settle(
    c: Conversation, interpreter: Interpreter = rules_interpreter, now: datetime = T0 + timedelta(hours=2)
) -> RouteDecision:
    return route(c, SettleDue(99, T0), RouteContext(now, [], interpreter))


def test_one_email_answers_every_question_for_that_field():
    rd = settle(conv([q("R1", "email", EMAIL, 0), q("R2", "email", EMAIL, 1)], ["jane@x.com"]))
    assert sorted(r for r, w in rd.deliveries if w.kind == "answer") == ["R1", "R2"]
    assert rd.fields == {"email": "jane@x.com"}


def test_nothing_accepted_reprompts_only_the_newest_question():
    rd = settle(conv([q("R1", "email", EMAIL, 0), q("R2", "size", SIZE, 1)], ["hello"]))
    assert [(r, w.kind) for r, w in rd.deliveries] == [("R2", "reprompt")]


def test_settle_holds_while_a_dm_is_in_flight():
    rd = settle(
        conv([q("R1", "email", EMAIL, 0)], ["jane@x.com"], dm_in_flight=True),
        now=T0 + timedelta(hours=1, seconds=10),
    )
    assert rd.hold_until
    assert not rd.deliveries
    assert not rd.interpreted


def test_own_comment_is_ignored():
    c = Conversation("ca1", "ca1", {}, None)
    ev = Comment(1, T0, comment_id="C1", post_id="P1", from_id="ca1", text="pricing")
    rd = route(c, ev, RouteContext(T0, [PRICING], rules_interpreter))
    assert rd.ignored
    assert rd.start is None


def test_word_mode_does_not_match_inside_a_word():
    c = Conversation("ca1", "U1", {}, None)
    ev = Comment(1, T0, comment_id="C1", post_id="P1", from_id="U1", text="pricingless")
    assert route(c, ev, RouteContext(T0, [PRICING], rules_interpreter)).start is None


def test_llm_value_must_pass_our_check_and_llm_failure_falls_back_to_rules():
    questions = [q("R1", "email", EMAIL, 0)]
    batch = [Message(1, T0 + timedelta(hours=1), "it is jane@x.com")]
    bad = FakeLlmInterpreter([Proposal("R1:2", "not-an-email", (1,)), Proposal("R9:9", "a@b.co", (1,))])
    assert interpret(questions, batch, bad) == {}  # invalid value and unknown question dropped
    down = FakeLlmInterpreter(fail=True)
    assert interpret(questions, batch, down) == {"email": ("jane@x.com", (1,))}
    assert down.calls == 1
