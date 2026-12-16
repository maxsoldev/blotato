"""Concurrency: 8 engine and 4 sender threads, ~500 webhook deliveries from 50 users, with duplicates."""

import random
import threading

from blotato_mock.domain.automations import ALL
from blotato_mock.engine import Engine
from blotato_mock.ingest import InboxWriter
from blotato_mock.sender import Sender
from blotato_mock.testing.events import comment_event, message_event

USERS = [f"U{i}" for i in range(50)]
BUSY_SQL = """SELECT (SELECT count(*) FROM inbox WHERE state = 'pending' AND due_at <= %(now)s)
                   + (SELECT count(*) FROM outbox WHERE state IN ('pending', 'ambiguous', 'sending')
                        AND not_before <= %(now)s AND expires_at > %(now)s) AS n"""
DM_OVERLAP_SQL = """SELECT contact_id FROM outbox WHERE kind IN ('private_reply', 'send_dm')
                    AND state IN ('sending', 'ambiguous') GROUP BY contact_id HAVING count(*) > 1"""


def deliver_all(world, events, threads=4):
    """Each event is delivered twice, in random order, from several ingest threads."""
    events = events * 2
    random.Random(7).shuffle(events)  # noqa: S311 - a seeded, repeatable shuffle, not security
    writers = [InboxWriter(world.connect(), world.clock) for _ in range(threads)]
    chunks = [events[i::threads] for i in range(threads)]
    ts = [
        threading.Thread(target=lambda w=w, c=c: [w.write(e) for e in c])
        for w, c in zip(writers, chunks, strict=True)
    ]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    return len(events)


def wait_quiet(world, overlaps):
    """Wait until no due work is left; sample the one-DM-in-flight invariant meanwhile."""
    quiet = 0
    while quiet < 3:
        overlaps.extend(world.q(DM_OVERLAP_SQL))
        busy = world.db.execute(BUSY_SQL, {"now": world.clock.now()}).fetchone()["n"]
        quiet = quiet + 1 if busy == 0 else 0
        threading.Event().wait(0.02)


def test_many_workers_keep_the_invariants(world):
    world.meta.latency_s = 0.001  # widen the window in which two DMs could overlap
    stop, overlaps, errors = threading.Event(), list[dict[str, object]](), list[Exception]()
    workers: list[Engine | Sender] = [Engine(world.connect(), world.clock, ALL) for _ in range(8)]
    workers += [Sender(world.connect(), world.clock, world.meta) for _ in range(4)]

    def loop(w):
        while not stop.is_set():
            try:
                if not w.run_once():
                    stop.wait(0.005)
            except Exception as e:  # noqa: BLE001 - a worker error must fail the test, not hang it
                errors.append(e)

    threads = [threading.Thread(target=loop, args=(w,)) for w in workers]
    for t in threads:
        t.start()
    try:
        now, sent = world.clock.now(), 0
        comments = [comment_event(u, "pricing", now, post="P1", cid=f"C1-{u}") for u in USERS]
        comments += [comment_event(u, "send the guide", now, post="P2", cid=f"C2-{u}") for u in USERS[::2]]
        comments += [comment_event(u, "pricing pls", now, post="P1", cid=f"C3-{u}") for u in USERS[::5]]
        sent += deliver_all(world, comments)
        wait_quiet(world, overlaps)
        world.clock.advance(seconds=5)
        now = world.clock.now()
        msgs = [message_event(u, "hi there", now, mid=f"M1-{u}") for u in USERS]
        msgs += [message_event(u, "my email is", now, mid=f"M3-{u}") for u in USERS]
        msgs += [message_event(u, f"{u.lower()}@x.com", now, mid=f"M2-{u}") for u in USERS]
        sent += deliver_all(world, msgs)
        for _ in range(4):  # let settle timers fire and DMs drain
            wait_quiet(world, overlaps)
            world.clock.advance(seconds=10)
        wait_quiet(world, overlaps)
    finally:
        stop.set()
        for t in threads:
            t.join()

    assert not errors, errors[:3]
    assert sent >= 450
    runs = world.runs()
    assert len(runs) == 75  # 50 pricing on P1, 25 guide on P2; repeats skipped
    assert len({(r["automation_id"], r["contact_id"], r["post_id"]) for r in runs}) == 75
    assert len(world.q("SELECT 1 FROM run_claim WHERE claim_key LIKE 'trigger:%%'")) == 85  # 1 per comment
    assert {r["status"] for r in runs} == {"completed"}
    assert not overlaps
    assert world.meta.max_dm_in_flight == 1
    assert not world.q("SELECT 1 FROM inbox WHERE state = 'pending' AND kind <> 'timer'")
    calls = world.meta.sent()
    assert len({c.effect_key for c in calls}) == len(calls)  # each effect delivered once
    assert len(world.meta.sent("private_reply")) == 75
    assert len(world.meta.sent("send_dm")) == 75  # one link per run, no reprompt
