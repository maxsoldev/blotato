"""Worker harness: the Worker protocol, the run loops, and named crash points (06 §11).

A worker does one unit of work per `run_once()` and returns False when it found nothing to do.
"""

import threading
import time
from typing import Protocol

MAX_ATTEMPTS = 5  # inbox rows and outbox rows go 'dead' after this many failed attempts (06 §7)


class Worker(Protocol):
    def run_once(self) -> bool: ...


def run_until_idle(*workers: Worker, max_passes: int = 10_000) -> None:
    """Call run_once on every worker until one full pass does no work."""
    for _ in range(max_passes):
        # A list, not a generator: every worker must run in each pass, even after one returned True.
        if not any([w.run_once() for w in workers]):  # noqa: C419
            return
    raise RuntimeError("workers did not become idle")


def loop(worker: Worker, stop: threading.Event, idle_sleep: float = 0.2) -> None:
    """The production loop: `while: if not run_once(): sleep`."""
    while not stop.is_set():
        if not worker.run_once():
            time.sleep(idle_sleep)


class Crash(Exception):  # noqa: N818 - models a process that dies, not an error to handle
    """Simulated process death at a named point: the open transaction rolls back, nothing else runs."""


class CrashPoints:
    """Named points where a test can make a worker die.

    Points: `engine.before_commit`, `sender.after_call_before_record`."""

    def __init__(self) -> None:
        self._armed: dict[str, int] = {}

    def arm(self, name: str, times: int = 1) -> None:
        self._armed[name] = times

    def hit(self, name: str) -> None:
        if self._armed.get(name, 0) > 0:
            self._armed[name] -= 1
            raise Crash(name)
