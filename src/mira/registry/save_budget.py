"""The time limit of one save, and the switch that decides whether it commits.

A caller stops waiting for a save after a while (a gateway commonly after 30
seconds). A save that answers "timed out" must therefore never commit later.
The request and the worker thread share one :class:`SaveBudget`:

* The worker calls :meth:`SaveBudget.claim` just before COMMIT.
* The request calls :meth:`SaveBudget.abandon` when the time is up.

Only the first of the two succeeds. If the request wins, the worker rolls back
(or never starts). If the worker wins, the request waits a little longer for the
commit; when the database does not confirm it, the answer says so and names the
record, because nobody can then know whether it was stored.

The budget also times each step. ``put_decision`` writes them as one JSON line
on stdout (:func:`emit`), which a log collector can turn into a metric. The line
holds numbers, the outcome and the trace id, never a decision's text or id.
"""

from __future__ import annotations

import json
import logging
import sys
import threading
import time
from collections.abc import Callable
from typing import Any

from mira.registry.model import RegistryError
from mira.tracing import datadog

logger = logging.getLogger(__name__)

# From the start of a save to its COMMIT: the queue, every lock, the writes.
RECORD_SECONDS = 15.0
# A COMMIT already sent, before the answer is "unconfirmed".
COMMIT_SECONDS = 5.0
# Reading a stored work item back, and building the reply, after the commit.
READ_BACK_SECONDS = 2.0
REPLY_SECONDS = 2.0

SAVE_EVENT = "decision_save"
STEPS = ("queue", "connection", "db_lock", "writes", "commit", "check", "reply")
OUTCOMES = ("saved", "existing", "timed_out", "unconfirmed", "refused", "error")
SAVE_FIELDS = (
    "event",
    "trace_id",
    "outcome",
    "total_seconds",
    *(f"{step}_seconds" for step in STEPS),
)

# A database clock may end a wait slightly early.
_CLOCK_SLACK = 0.05

_OPEN, _COMMITTING, _COMMITTED, _ABANDONED = range(4)


class SaveTimedOut(RegistryError):
    """The save was given up before its commit. It is not stored and never will be."""

    def __init__(self) -> None:
        super().__init__("The save timed out. Nothing was saved. Retry.")


class SaveUnconfirmed(RegistryError):
    """COMMIT was sent and its result is unknown."""

    def __init__(self, object_id: str) -> None:
        self.object_id = object_id
        super().__init__(
            f"Could not confirm this save. Read {object_id} first. If it is there, it is "
            "saved. If not, read it again in a minute before sending it again."
        )


class SaveBudget:
    """One save's deadline, commit switch and step times. Thread-safe."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.started = time.monotonic()
        self.deadline = self.started + RECORD_SECONDS
        self._state = _OPEN
        self._claimed_at = 0.0
        # Closes the socket of the connection this save holds, while it holds it.
        self._cut: Callable[[], None] | None = None
        self._was_cut = False
        # The new record's id, and what the worker returns once it is stored.
        self.object_id = ""
        self.record: Any = None
        self.outcome = "error"
        self._times: dict[str, float] = {}
        self._step, self._step_at = "", self.started
        self._worker_timing = True

    # ── deadline and commit switch ────────────────────────────────────

    def remaining(self) -> float:
        """Seconds left to reach the commit, never negative."""
        return max(0.0, self.deadline - time.monotonic())

    def commit_remaining(self) -> float:
        return max(0.0, self._claimed_at + COMMIT_SECONDS - time.monotonic())

    @property
    def expired(self) -> bool:
        """Given up, or out of time before the commit."""
        with self._lock:
            return self._state == _ABANDONED or (
                self._state == _OPEN and time.monotonic() >= self.deadline - _CLOCK_SLACK
            )

    def check(self) -> None:
        """Stop the worker between statements once the save is given up or late."""
        with self._lock:
            if self._state == _ABANDONED or (
                self._state == _OPEN and time.monotonic() >= self.deadline
            ):
                raise SaveTimedOut()

    def claim(self) -> None:
        """The worker's right to send COMMIT. Raises when the request gave up first."""
        with self._lock:
            now = time.monotonic()
            if self._state != _OPEN or now >= self.deadline:
                self._state = _ABANDONED
                raise SaveTimedOut()
            self._state, self._claimed_at = _COMMITTING, now
        self.step("commit")

    def abandon(self) -> bool:
        """The request gives up. False when the worker already claimed the commit."""
        with self._lock:
            if self._state in (_COMMITTING, _COMMITTED):
                return False
            self._state = _ABANDONED
            return True

    def confirm(self) -> None:
        """The database confirmed the commit."""
        with self._lock:
            self._state = _COMMITTED

    @property
    def committing(self) -> bool:
        with self._lock:
            return self._state == _COMMITTING

    @property
    def committed(self) -> bool:
        with self._lock:
            return self._state == _COMMITTED

    # ── the connection this save holds ────────────────────────────────

    def hold(self, cut: Callable[[], None]) -> None:
        with self._lock:
            self._cut, self._was_cut = cut, False

    def release(self) -> bool:
        """The worker is about to free the connection. True when it was cut."""
        with self._lock:
            self._cut = None
            return self._was_cut

    def cut(self) -> None:
        """Break a stalled statement or COMMIT by closing its socket.

        Does nothing once the save released the connection: another writer may
        hold it then.
        """
        with self._lock:
            if self._cut is not None:
                self._was_cut = True
                self._cut()

    # ── step times ────────────────────────────────────────────────────

    def step(self, name: str) -> str:
        """The worker enters step ``name``. Returns the step it leaves."""
        with self._lock:
            return self._switch(name) if self._worker_timing else self._step

    def request_step(self, name: str) -> None:
        """The request goes on with step ``name``; a late worker no longer counts."""
        with self._lock:
            self._worker_timing = False
            self._switch(name)

    def _switch(self, name: str) -> str:
        now, previous = time.monotonic(), self._step
        if previous:
            self._times[previous] = self._times.get(previous, 0.0) + now - self._step_at
        self._step, self._step_at = name, now
        return previous

    def line(self) -> dict[str, Any]:
        """The log line. A step the save never reached is null."""
        self.request_step("")
        total = time.monotonic() - self.started
        times = {
            f"{step}_seconds": round(self._times[step], 3) if step in self._times else None
            for step in STEPS
        }
        return {
            "event": SAVE_EVENT,
            "trace_id": datadog.correlation().get("dd.trace_id", ""),
            "outcome": self.outcome,
            "total_seconds": round(total, 3),
            **times,
        }


def emit(save: SaveBudget) -> None:
    """Write the save's one line. A failed write is swallowed."""
    try:
        sys.stdout.write(json.dumps(save.line(), separators=(",", ":")) + "\n")
        sys.stdout.flush()
    except Exception:
        logger.debug("%s line not written", SAVE_EVENT, exc_info=True)
