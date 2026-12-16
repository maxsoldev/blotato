"""Interpretation of a settled batch: the interpreter proposes, our check decides (05 §6, ADR 0024).

`rules_interpreter` is the v1 adapter and the fallback when an LLM adapter fails.
"""

import re
from collections.abc import Sequence
from typing import NamedTuple

from ..ports import Interpreter
from .model import Check, Message, OpenQuestion, Proposal

EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")


class Accepted(NamedTuple):
    value: str
    msg_ids: tuple[int, ...]


def interpret(
    questions: Sequence[OpenQuestion], batch: Sequence[Message], interpreter: Interpreter
) -> dict[str, Accepted]:
    """Call the interpreter port, then our check on every value: field -> accepted value.
    A failing interpreter (LLM down, timeout) falls back to the rules adapter."""
    if not questions:
        return {}
    try:
        proposals = interpreter(questions, batch)
    except Exception:  # noqa: BLE001 - any adapter failure means "use the rules"; the batch must go on
        proposals = rules_interpreter(questions, batch)
    by_id, batch_ids = {q.qid: q for q in questions}, {m.id for m in batch}
    accepted: dict[str, Accepted] = {}
    for p in proposals:
        q = by_id.get(p.question_id)
        if q is None or q.field in accepted:
            continue
        value = check_value(q.check, p.value)
        ids = tuple(i for i in p.msg_ids if i in batch_ids)
        if value is not None and ids:
            accepted[q.field] = Accepted(value, ids)
    return accepted


def rules_interpreter(questions: Sequence[OpenQuestion], batch: Sequence[Message]) -> list[Proposal]:
    """Each open question extracts its field from the batch (newest message first).
    Two questions that want the same kind of value: only the newest question proposes."""
    proposals: list[Proposal] = []
    kinds_seen: set[tuple[str, tuple[str, ...]]] = set()
    for q in sorted(questions, key=lambda q: q.asked_at, reverse=True):
        kind = _value_kind(q.check)
        if kind in kinds_seen:
            continue
        kinds_seen.add(kind)
        for m in reversed(batch):
            value = extract(q.check, m.text)
            if value:
                proposals.append(Proposal(q.qid, value, (m.id,)))
                break
    return proposals


def _value_kind(check: Check) -> tuple[str, tuple[str, ...]]:
    options = check["options"] if check["type"] == "choice" else []
    return check["type"], tuple(o["value"] for o in options)


def extract(check: Check, text: str) -> str | None:
    if check["type"] == "email":
        m = EMAIL_RE.search(text)
        return m[0] if m else None
    words = set(re.findall(r"\w+", text.lower()))
    for o in check["options"]:
        if o["value"].lower() in words or o.get("title", "").lower() in words:
            return o["value"]
    return None


def check_value(check: Check, value: str) -> str | None:
    """Our check decides; an interpreter only proposes. Returns the normalized value or None."""
    value = value.strip()
    if check["type"] == "email":
        return value.lower() if EMAIL_RE.fullmatch(value) else None
    return next((o["value"] for o in check["options"] if o["value"].lower() == value.lower()), None)
