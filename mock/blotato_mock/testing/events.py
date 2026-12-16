"""Builders for normalized webhook events (the input of InboxWriter). All on channel account `ca1`."""

import itertools
from datetime import datetime

from ..domain.model import InboundEvent

ACCOUNT = "ca1"
_ids = itertools.count(1)


def next_id() -> int:
    """One counter for every fake platform ID in a test session, so no two IDs collide."""
    return next(_ids)


def comment_event(
    user: str,
    text: str,
    ts: datetime,
    *,
    post: str = "P1",
    cid: str | None = None,
    username: str | None = None,
) -> InboundEvent:
    comment_id = cid or f"C{next_id()}"
    return InboundEvent("comment", ACCOUNT, user, username or user.lower(), comment_id, ts, text, post)


def message_event(user: str, text: str, ts: datetime, *, mid: str | None = None) -> InboundEvent:
    return InboundEvent("message", ACCOUNT, user, user.lower(), mid or f"M{next_id()}", ts, text)
