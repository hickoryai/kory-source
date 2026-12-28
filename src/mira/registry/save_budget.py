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
holds numbers, the outcome and the trace id, never a decision's text or id. It is
on unless ``KORY_SOURCE_DECISION_SAVE_LOG`` turns it off.
"""

from __future__ import annotations

import atexit
import json
import logging
import os
import queue
import socket
import sys
import threading
import time
from collections.abc import Callable
from contextlib import suppress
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
LOG_SWITCH = "KORY_SOURCE_DECISION_SAVE_LOG"
LOG_OFF = ("off", "0", "false", "no")
STEPS = ("queue", "connection", "db_lock", "writes", "commit", "check", "reply")
OUTCOMES = ("saved", "existing", "challenged", "timed_out", "unconfirmed", "refused", "error")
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
        # Called on the worker's thread once it has claimed the commit.
        self.on_claim: Callable[[], object] | None = None
        # Our own duplicate of the socket this save's connection uses.
        self._socket: socket.socket | None = None
        self._was_cut = False
        # The new record's id, and what the worker returns once it is stored.
        self.object_id = ""
        self.record: Any = None
        self.outcome = "error"
        # The advisory lock this save is waiting for: its statement and values.
        self.lock_wait: tuple[str, tuple] | None = None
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
        if self.on_claim is not None:
            # The event loop may be closed. The commit goes on without it.
            with suppress(RuntimeError):
                self.on_claim()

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

    def hold(self, sock: socket.socket | None) -> None:
        """The worker now uses the connection behind ``sock``, a duplicate this owns.

        A duplicate, because the worker may close the connection at any moment and
        the system may then give its descriptor to an unrelated socket.
        """
        with self._lock:
            self._drop_socket()
            self._socket, self._was_cut = sock, False

    def release(self) -> bool:
        """The worker is about to free the connection. True when it was cut."""
        with self._lock:
            self._drop_socket()
            return self._was_cut

    def _drop_socket(self) -> None:
        if self._socket is not None:
            self._socket.close()
            self._socket = None

    def cut(self) -> None:
        """Break a stalled statement or COMMIT by shutting down its socket.

        Does nothing once the save released the connection: another writer may
        hold it then.
        """
        with self._lock:
            if self._socket is not None:
                self._was_cut = True
                with suppress(OSError):
                    self._socket.shutdown(socket.SHUT_RDWR)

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


# Lines waiting for stdout. A reader that stops reading blocks the writer thread
# only; past this many lines, new ones are dropped rather than kept in memory.
_lines: queue.Queue[str | threading.Event] = queue.Queue(maxsize=1000)
_writer: threading.Thread | None = None
_writer_lock = threading.Lock()


def emit(save: SaveBudget) -> None:
    """Hand the save's one line to the writer thread."""
    write(save.line)


def write(make: Callable[[], dict[str, Any]]) -> None:
    """Hand the line ``make`` returns to the writer thread. Never waits for stdout."""
    if os.environ.get(LOG_SWITCH, "").strip().lower() in LOG_OFF:
        return
    try:
        _lines.put_nowait(json.dumps(make(), separators=(",", ":")) + "\n")
        _start_writer()
    except Exception:
        logger.debug("timing line not written", exc_info=True)


def flush(timeout: float = 1.0) -> bool:
    """Wait until the lines handed over so far are written. False when out of time."""
    if _lines.empty() and _writer is None:
        return True
    done = threading.Event()
    try:
        _lines.put_nowait(done)
    except queue.Full:
        return False
    return done.wait(timeout)


def _start_writer() -> None:
    global _writer
    with _writer_lock:
        if _writer is None:
            atexit.register(flush)
        # A forked process has no copy of the thread.
        if _writer is None or not _writer.is_alive():
            _writer = threading.Thread(target=_write_lines, name=SAVE_EVENT, daemon=True)
            _writer.start()


def _write_lines() -> None:
    while True:
        line = _lines.get()
        if isinstance(line, threading.Event):
            line.set()
            continue
        try:
            sys.stdout.write(line)
            sys.stdout.flush()
        except Exception:
            logger.debug("timing line not written", exc_info=True)
