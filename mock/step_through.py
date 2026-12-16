"""Step through the "pricing" story one worker call at a time, for the VS Code debugger.

Each `engine.run_once()` / `sender.run_once()` is one transaction of the 05 §9 trace.
Set breakpoints on the lines marked BREAK, or step into run_once() to follow the code.
In the Debug Console: show() prints all tables; show("outbox") one table; meta.sent() lists Meta calls.
"""

from typing import LiteralString

from blotato_mock.db.connection import connect, reset_schema
from blotato_mock.db.repository import SendLanes
from blotato_mock.domain.automations import ALL
from blotato_mock.engine import Engine
from blotato_mock.ingest import InboxWriter
from blotato_mock.sender import Sender
from blotato_mock.testing.events import comment_event, message_event
from blotato_mock.testing.fakes import FakeClock, FakeMeta

reset_schema()
clock = FakeClock()
db = connect()  # a separate connection for inspecting
meta = FakeMeta(clock)
SendLanes(db).configure("ca1", "private_reply", per_hour=750, now=clock.now())
writer = InboxWriter(connect(), clock)  # ingest
engine = Engine(connect(), clock, ALL)  # engine worker
sender = Sender(connect(), clock, meta)  # sender worker

TABLES: dict[str, LiteralString] = {
    "inbox": "SELECT id, kind, state, run_id IS NOT NULL AS has_run, due_at, text FROM inbox ORDER BY id",
    "run": "SELECT id, automation_id, status, step_id, wait_kind, wait_seq, wait_field FROM run",
    "outbox": "SELECT id, kind, state, attempt, claim_id IS NOT NULL AS claimed, platform_ref"
    " FROM outbox ORDER BY id",
    "contact": "SELECT id, platform_user_id, fields, window_expires_at FROM contact",
    "run_log": "SELECT id, run_id, line FROM run_log ORDER BY id",
}


def show(table: str | None = None) -> None:
    """Print one table, or all of them. Shows only committed rows (this is another connection)."""
    for name, sql in TABLES.items():
        if table in (None, name):
            print(f"-- {name}")
            for row in db.execute(sql):
                print("  ", dict(row))


# T0: Jane comments. Ingest only stores: dedupe key + contact + inbox row.
writer.write(comment_event("U1", "Pricing?", clock.now(), cid="C1", username="jane"))
show("inbox")  # BREAK: one pending 'comment' row

# T1: engine claims Jane's conversation, starts run R1, queues the private reply.
engine.run_once()
show()  # BREAK: run active (wait effect), outbox private_reply pending

# T2-T3: sender claims the private reply, calls FakeMeta, records 'sent', writes effect_result to inbox.
sender.run_once()
show("outbox")  # BREAK: private_reply sent; inbox has effect_result

# T4: engine applies the result: queues the public reply, opens the email question (timer +72 h).
engine.run_once()
show("run")  # BREAK: wait_kind = reply, wait_field = email

# T5: sender posts the public reply (best effort).
sender.run_once()

# T6-T7: Jane types two messages. The engine stores them and pushes the settle timer.
clock.advance(seconds=5)
writer.write(message_event("U1", "sure", clock.now(), mid="M1"))
writer.write(message_event("U1", "jane@x.com", clock.now(), mid="M2"))
engine.run_once()
show("inbox")  # BREAK: messages done but not interpreted; settle row due +8 s

engine.run_once()  # returns False: settle row is not due yet
clock.advance(seconds=9)

# T7b: settle fires. Rules interpreter finds the email; R1 captures it and queues the link DM.
engine.run_once()
show("contact")  # BREAK: fields = {'email': 'jane@x.com'}

# T8-T9: sender sends the link; engine ends the run.
sender.run_once()
engine.run_once()
show()  # BREAK: run completed
print([(c.kind, c.text) for c in meta.sent()])
