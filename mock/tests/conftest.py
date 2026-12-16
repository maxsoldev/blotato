"""Test world: a clean schema per test, a fake clock, FakeMeta, one ingest, one engine, one sender."""

from collections.abc import Iterator
from datetime import datetime
from typing import Any, LiteralString

import pytest

from blotato_mock.db.connection import Conn, connect, reset_schema
from blotato_mock.db.repository import SendLanes
from blotato_mock.domain.automations import ALL
from blotato_mock.domain.interpret import rules_interpreter
from blotato_mock.domain.model import Automation
from blotato_mock.engine import Engine
from blotato_mock.ingest import InboxWriter
from blotato_mock.ports import Interpreter
from blotato_mock.sender import Sender
from blotato_mock.testing.events import comment_event, message_event
from blotato_mock.testing.fakes import FakeClock, FakeMeta
from blotato_mock.workers import CrashPoints, run_until_idle


class World:
    def __init__(self) -> None:
        self.clock = FakeClock()
        self.meta = FakeMeta(self.clock)
        self.crash = CrashPoints()
        self.conns: list[Conn] = []
        self.db = self.connect()
        self.lanes = SendLanes(self.db)
        self.lanes.configure("ca1", "private_reply", per_hour=750, now=self.clock.now())
        self.writer = InboxWriter(self.connect(), self.clock)
        self.sender = Sender(self.connect(), self.clock, self.meta, self.crash)
        self.engine = self.use(ALL)

    def connect(self) -> Conn:
        c = connect()
        self.conns.append(c)
        return c

    def use(self, automations: list[Automation], interpreter: Interpreter = rules_interpreter) -> Engine:
        self.engine = Engine(self.connect(), self.clock, automations, interpreter, self.crash)
        return self.engine

    # inputs
    def comment(self, user: str, text: str, post: str = "P1", cid: str | None = None) -> bool:
        return self.writer.write(comment_event(user, text, self.clock.now(), post=post, cid=cid))

    def dm(self, user: str, text: str, at: datetime | None = None) -> bool:
        self.clock.advance(seconds=1)
        return self.writer.write(message_event(user, text, at or self.clock.now()))

    # time
    def idle(self) -> None:
        run_until_idle(self.engine, self.sender)

    def settle(self) -> None:
        self.clock.advance(seconds=9)
        self.idle()

    # reads
    def q(self, sql: LiteralString, *params: object) -> list[dict[str, Any]]:
        return self.db.execute(sql, params).fetchall()

    def runs(self, automation_id: str | None = None) -> list[dict[str, Any]]:
        rows = self.q("SELECT * FROM run ORDER BY created_at, id")
        return [r for r in rows if automation_id in (None, r["automation_id"])]

    def fields(self, user: str = "U1") -> dict[str, str]:
        return self.q("SELECT fields FROM contact WHERE platform_user_id = %s", user)[0]["fields"]

    def close(self) -> None:
        for c in self.conns:
            c.close()


@pytest.fixture
def world() -> Iterator[World]:
    reset_schema()
    w = World()
    yield w
    w.close()
