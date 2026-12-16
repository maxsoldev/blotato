"""Failure cases: duplicates, crashes at named points, stale senders, 429, rejects, backlog, poison rows."""

import threading

import pytest

from blotato_mock.domain.automations import PRICING, with_reply_delay
from blotato_mock.ingest import InboxWriter
from blotato_mock.sender import Sender
from blotato_mock.testing.events import comment_event
from blotato_mock.workers import Crash


def test_duplicate_webhook_is_dropped(world):
    ev = comment_event("U1", "pricing", world.clock.now(), cid="C1")
    assert world.writer.write(ev)
    assert not world.writer.write(ev)
    world.idle()
    assert len(world.runs()) == 1
    assert len(world.meta.sent("private_reply")) == 1


def test_duplicate_concurrent_webhooks_insert_one_row(world):
    ev = comment_event("U1", "pricing", world.clock.now(), cid="C1")
    writers = [InboxWriter(world.connect(), world.clock) for _ in range(8)]
    barrier, results = threading.Barrier(8), []

    def deliver(w):
        barrier.wait()
        results.append(w.write(ev))

    threads = [threading.Thread(target=deliver, args=(w,)) for w in writers]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(results) == [False] * 7 + [True]
    assert len(world.q("SELECT 1 FROM inbox")) == 1


def test_repeat_comment_on_same_post_starts_no_run(world):
    world.comment("U1", "pricing", post="P1")
    world.comment("U1", "pricing again", post="P1")
    world.comment("U1", "pricing", post="P2")
    world.idle()
    assert sorted(r["post_id"] for r in world.runs()) == ["P1", "P2"]
    assert any("trigger_skipped (reentry)" in r["line"] for r in world.q("SELECT line FROM run_log"))


def test_engine_crash_before_commit_is_retried_without_duplicate(world):
    world.comment("U1", "pricing")
    world.crash.arm("engine.before_commit")
    with pytest.raises(Crash):
        world.engine.run_once()
    assert not world.runs()
    assert not world.q("SELECT 1 FROM outbox")
    world.idle()
    assert len(world.runs()) == 1
    assert len(world.meta.sent("private_reply")) == 1


def test_sender_crash_after_call_resolves_by_lookup_without_second_dm(world):
    world.comment("U1", "pricing")
    world.idle()
    world.dm("U1", "jane@x.com")
    world.crash.arm("sender.after_call_before_record")
    world.clock.advance(seconds=9)
    with pytest.raises(Crash):  # the link DM was delivered, the result was lost
        world.idle()
    assert world.q("SELECT state FROM outbox WHERE kind = 'send_dm'")[0]["state"] == "sending"
    world.clock.advance(seconds=61)  # lease passes: sweep -> ambiguous
    world.idle()
    assert world.q("SELECT state FROM outbox WHERE kind = 'send_dm'")[0]["state"] == "ambiguous"
    world.clock.advance(seconds=31)  # re-claim runs the lookup policy
    world.idle()
    assert len(world.meta.sent("send_dm")) == 1
    assert world.runs()[0]["status"] == "completed"


def test_stale_sender_write_is_refused_by_claim_id(world):
    world.comment("U1", "pricing")
    world.engine.run_once()
    slow, fast = world.sender, Sender(world.connect(), world.clock, world.meta)
    a = slow.claim()  # sender A claims, then pauses (GC, network)
    world.clock.advance(seconds=61)
    fast.sweep()
    world.clock.advance(seconds=31)
    b = fast.claim()
    assert a is not None
    assert b is not None
    assert b.was_ambiguous
    assert b.claim_id != a.claim_id
    assert fast.record(b, fast.call(b))
    assert not slow.record(a, slow.call(a))  # Meta says "already replied"; the write is fenced out
    row = world.q("SELECT state, claim_id FROM outbox WHERE kind = 'private_reply'")[0]
    assert (row["state"], str(row["claim_id"])) == ("sent", b.claim_id)
    assert len(world.meta.sent("private_reply")) == 1


def test_429_backs_off_then_succeeds(world):
    world.meta.inject("private_reply", "429", retry_after=60)
    world.comment("U1", "pricing")
    world.idle()
    assert not world.meta.sent()
    row = world.q("SELECT state, attempt FROM outbox")[0]
    assert (row["state"], row["attempt"]) == ("pending", 0)  # a throttle is not an attempt
    world.clock.advance(seconds=61)
    world.idle()
    assert [c.kind for c in world.meta.sent()] == ["private_reply", "public_reply"]


def test_private_reply_rejected_fails_run_and_posts_no_public_reply(world):
    world.meta.inject("private_reply", "terminal")
    world.comment("U1", "pricing", cid="C1")
    world.idle()
    run = world.runs()[0]
    assert (run["status"], run["end_reason"]) == ("failed", "effect_failed")
    assert not world.q("SELECT 1 FROM outbox WHERE kind = 'public_reply'")
    world.comment("U1", "pricing?", cid="C2")  # start_key was released: a new comment may start a run
    world.idle()
    assert len(world.runs()) == 2


def test_private_reply_bucket_backlog_expires(world):
    """750/h lane with a burst capacity of 2: 3 of 5 private replies wait, then pass their deadline."""
    world.lanes.configure("ca1", "private_reply", per_hour=750, capacity=2, now=world.clock.now())
    world.use([with_reply_delay(PRICING, 3600)])
    for i in range(5):
        world.comment(f"U{i}", "pricing")
    world.idle()
    assert len(world.meta.sent("private_reply")) == 2
    world.clock.advance(seconds=3601)
    world.idle()
    runs = world.runs()
    assert (
        sorted(r["end_reason"] or r["status"] for r in runs) == ["active"] * 2 + ["reply_window_passed"] * 3
    )
    assert len(world.meta.sent("private_reply")) == 2  # no send after expires_at
    assert world.q("SELECT count(*) AS n FROM outbox WHERE state = 'expired'")[0]["n"] == 3


def test_own_comment_is_ignored(world):
    world.comment("ca1", "pricing details below")
    world.idle()
    assert not world.runs()
    assert world.q("SELECT state FROM inbox")[0]["state"] == "ignored"


def test_poison_row_goes_dead_after_five_attempts(world):
    world.comment("U1", "pricing")
    now = world.clock.now()
    world.db.execute(
        """INSERT INTO inbox (account, platform_user_id, kind, order_ts, due_at, created_at)
                        VALUES ('ca1', 'U1', 'bogus', %s, %s, %s)""",
        (now, now, now),
    )
    for _ in range(8):
        world.idle()
        world.clock.advance(minutes=1)
    row = world.q("SELECT state, attempts FROM inbox WHERE kind = 'bogus'")[0]
    assert (row["state"], row["attempts"]) == ("dead", 5)
    assert len(world.runs()) == 1  # the rest of the conversation went on
