"""InboxWriter: the one write path for platform events (webhook ingest and, later, the reconciler).

Implements 05 §3 rule 1 and ADR 0006: dedupe + contact upsert + inbox row in one transaction,
committed before the 200. The engine never inserts a contact, so a claim never waits on an insert.
"""

from .db.connection import Conn
from .db.repository import Repository
from .domain.model import InboundEvent
from .ports import Clock


class InboxWriter:
    def __init__(self, conn: Conn, clock: Clock) -> None:
        self._conn, self._clock, self._db = conn, clock, Repository(conn)

    def write(self, ev: InboundEvent) -> bool:
        """Store one inbound event. Returns False for a duplicate delivery (same platform ID)."""
        now = self._clock.now()
        with self._conn.transaction():
            if not self._db.dedupe.first_delivery(ev.account, f"{ev.kind}:{ev.id}", now):
                return False
            self._db.contacts.ensure(ev.account, ev.user, ev.username)
            self._db.inbox.add_inbound(ev, now)
        return True
