"""Run the "pricing" story (05 §9) on the mock and print a readable timeline.

Usage: `docker compose up -d && uv run python demo.py`. Resets the mock schema.
"""

from blotato_mock.db.connection import connect, reset_schema
from blotato_mock.db.repository import SendLanes
from blotato_mock.domain.automations import ALL
from blotato_mock.domain.model import InboundEvent
from blotato_mock.engine import Engine
from blotato_mock.ingest import InboxWriter
from blotato_mock.sender import Sender
from blotato_mock.testing.events import comment_event, message_event
from blotato_mock.testing.fakes import FakeClock, FakeMeta
from blotato_mock.workers import run_until_idle


def main() -> None:
    reset_schema()
    clock, db = FakeClock(), connect()
    meta = FakeMeta(clock)
    SendLanes(db).configure("ca1", "private_reply", per_hour=750, now=clock.now())
    writer = InboxWriter(connect(), clock)
    engine, sender = Engine(connect(), clock, ALL), Sender(connect(), clock, meta)
    t0 = clock.now()

    def step(title: str, ev: InboundEvent | None = None, wait_s: int = 0) -> None:
        clock.advance(seconds=wait_s)
        if ev:
            writer.write(ev)
        run_until_idle(engine, sender)
        print(f"\n== +{(clock.now() - t0).total_seconds():>4.0f}s  {title}")

    step(
        "T0  Jane comments 'Pricing?' on P1",
        comment_event("U1", "Pricing?", clock.now(), cid="C1", username="jane"),
    )
    step("T6  Jane DMs her email", message_event("U1", "jane@x.com", clock.now(), mid="M2"), wait_s=5)
    step("T7b settle timer fires (8 s after her last message)", wait_s=9)

    print("\n-- run log (engine decisions) --")
    for r in db.execute("SELECT at, run_id, line FROM run_log ORDER BY id"):
        rid = str(r["run_id"])[:8] if r["run_id"] else "route   "
        print(f"+{(r['at'] - t0).total_seconds():>4.0f}s  {rid}  {r['line']}")
    print("\n-- Meta calls (FakeMeta) --")
    for c in meta.sent():
        print(f"+{((c.at or t0) - t0).total_seconds():>4.0f}s  {c.kind:<13} -> {c.user}: {c.text!r}")
    print("\n-- final rows --")
    for r in db.execute("SELECT automation_id, status, end_reason, effect_seq, wait_seq FROM run"):
        print("run    ", dict(r))
    for r in db.execute("SELECT kind, state, count(*) AS n FROM inbox GROUP BY kind, state ORDER BY kind"):
        print("inbox  ", dict(r))
    for r in db.execute("SELECT kind, state, attempt FROM outbox ORDER BY id"):
        print("outbox ", dict(r))
    print("contact", db.execute("SELECT fields, window_expires_at FROM contact").fetchone())


if __name__ == "__main__":
    main()
