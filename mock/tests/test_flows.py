"""End-to-end flows against real Postgres: ingest -> engine -> sender -> FakeMeta, with a fake clock."""

from datetime import timedelta


def kinds(world):
    return [c.kind for c in world.meta.sent()]


def start_pricing(world, user="U1"):
    assert world.comment(user, "Pricing?")
    world.idle()


def test_pricing_happy_path(world):
    start_pricing(world)
    assert kinds(world) == ["private_reply", "public_reply"]  # public reply only after the private reply
    world.dm("U1", "jane@x.com")
    world.idle()
    assert kinds(world) == ["private_reply", "public_reply"]  # settle window: not yet
    world.settle()
    assert kinds(world) == ["private_reply", "public_reply", "send_dm"]
    assert world.meta.sent("send_dm")[0].text == "Thanks! Here is our pricing:"
    [run] = world.runs()
    assert run["status"] == "completed"
    assert world.fields() == {"email": "jane@x.com"}
    assert not world.q("SELECT 1 FROM inbox WHERE state = 'pending' AND kind <> 'timer'")


def test_flurry_of_three_messages_is_one_batch(world):
    start_pricing(world)
    for text in ["hi", "my email is", "jane@x.com"]:
        world.dm("U1", text)
        world.idle()
    world.settle()
    assert [c.text for c in world.meta.sent("send_dm")] == ["Thanks! Here is our pricing:"]  # no reprompt
    assert world.runs()[0]["status"] == "completed"


def test_refusal_reprompts_twice_then_invalid(world):
    start_pricing(world)
    for text in ["no thanks", "nope", "never"]:
        world.dm("U1", text)
        world.settle()
    dms = world.meta.sent("send_dm")
    assert len(dms) == 2
    assert len({c.effect_key for c in dms}) == 2
    run = world.runs()[0]
    assert (run["status"], run["end_reason"]) == ("failed", "invalid_input")


def test_two_answers_in_one_message_for_two_runs(world):
    start_pricing(world)
    world.comment("U1", "shirt!", post="P2")
    world.idle()
    world.dm("U1", "jane@x.com, size M")
    world.settle()
    assert world.fields() == {"email": "jane@x.com", "size": "M"}
    assert sorted(c.text for c in world.meta.sent("send_dm")) == [
        "Size M is reserved for you.",
        "Thanks! Here is our pricing:",
    ]
    assert {r["status"] for r in world.runs()} == {"completed"}


def test_one_email_answers_two_open_questions(world):
    start_pricing(world)
    world.comment("U1", "guide please", post="P2")
    world.idle()
    assert len(world.meta.sent("private_reply")) == 2
    world.dm("U1", "jane@x.com")
    world.settle()
    assert len(world.meta.sent("send_dm")) == 2
    assert {r["status"] for r in world.runs()} == {"completed"}


def test_second_run_skips_known_field(world):
    start_pricing(world)
    world.dm("U1", "jane@x.com")
    world.settle()
    world.comment("U1", "guide", post="P2")
    world.idle()  # no new message from Jane needed
    assert world.meta.sent("send_dm")[-1].text == "Here is your guide: https://example.com/guide.pdf"
    guide = world.runs("A2")[0]
    assert guide["status"] == "completed"
    assert any("skip wait_email" in r["line"] for r in world.q("SELECT line FROM run_log"))


def test_deadline_timeout_expires_only_that_run(world):
    start_pricing(world)
    world.clock.advance(hours=72, seconds=31)
    world.idle()
    run = world.runs()[0]
    assert (run["status"], run["end_reason"]) == ("expired", "reply_timeout")


def test_reply_sent_before_deadline_but_processed_after_wins(world):
    start_pricing(world)
    deadline = world.runs()[0]["wait_deadline"]
    world.clock.advance(seconds=(deadline - world.clock.now()).total_seconds() + 10)  # inside the grace
    world.dm("U1", "jane@x.com", at=deadline - timedelta(seconds=5))
    world.idle()
    world.clock.advance(seconds=30)  # the timer is due now; it must be a no-op
    world.idle()
    run = world.runs()[0]
    assert run["status"] == "completed"
    assert len(world.meta.sent("send_dm")) == 1
