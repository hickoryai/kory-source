"""Where a slow MCP call spent its time.

Each call has one :class:`CallTimer`, found through a context variable that
``asyncio.to_thread`` and the read pools copy to their threads. A step's time
leaves out the steps inside it, so the steps of one call never count a second
twice. A call over :data:`SLOW_SECONDS`, or refused as busy, writes one JSON
line through the writer of the ``decision_save`` line. It holds the tool's name,
the trace id, counts and times, never an argument or a word of the answer.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from mira.registry import save_budget
from mira.tracing import datadog

CALL_EVENT = "mcp_call"
SLOW_SECONDS = 3.0
STEPS = ("slot_wait", "thread_wait", "connection_wait", "database", "reply")
OUTCOMES = ("ok", "error", "busy")
CALL_FIELDS = (
    "event",
    "trace_id",
    "tool",
    "outcome",
    "reply_bytes",
    "heavy_calls",
    "total_seconds",
    *(f"{step}_seconds" for step in STEPS),
)


class _Open:
    """A step in progress, and how much of it belongs to steps inside it."""

    def __init__(self) -> None:
        self.inner = 0.0


class CallTimer:
    """One call's step times. Thread-safe."""

    def __init__(self, tool: str, heavy_calls: int) -> None:
        self.tool, self.heavy_calls = tool, heavy_calls
        self.outcome = "error"
        self.reply_bytes: int | None = None
        self.started = time.monotonic()
        self._times: dict[str, float] = {}
        self._lock = threading.Lock()
        self._reply: tuple[_Open, float] | None = None

    def add(self, name: str, seconds: float, outer: _Open | None) -> None:
        with self._lock:
            self._times[name] = self._times.get(name, 0.0) + seconds
            if outer is not None:
                outer.inner += seconds

    def leave(self, name: str, seconds: float, step: _Open, outer: _Open | None) -> None:
        with self._lock:
            own = max(0.0, seconds - step.inner)
            self._times[name] = self._times.get(name, 0.0) + own
            if outer is not None:
                outer.inner += seconds

    def begin_reply(self) -> _Open:
        self._reply = _Open(), time.monotonic()
        return self._reply[0]

    def end(self) -> None:
        if self._reply is not None:
            step, started = self._reply
            self.leave("reply", time.monotonic() - started, step, None)

    def line(self) -> dict[str, Any]:
        """The log line. A step the call never reached is null."""
        with self._lock:
            times = dict(self._times)
        return {
            "event": CALL_EVENT,
            "trace_id": datadog.correlation().get("dd.trace_id", ""),
            "tool": self.tool,
            "outcome": self.outcome,
            "reply_bytes": self.reply_bytes,
            "heavy_calls": self.heavy_calls,
            "total_seconds": round(time.monotonic() - self.started, 3),
            **{f"{s}_seconds": round(times[s], 3) if s in times else None for s in STEPS},
        }


_timer: ContextVar[CallTimer | None] = ContextVar("mcp_call_timer", default=None)
_open: ContextVar[_Open | None] = ContextVar("mcp_call_step", default=None)


@contextmanager
def timed_call(tool: str, heavy_calls: int) -> Iterator[CallTimer]:
    """Time one call and write its line when it was slow or refused as busy."""
    timer = CallTimer(tool, heavy_calls)
    timer_token, open_token = _timer.set(timer), _open.set(None)
    try:
        yield timer
    finally:
        timer.end()
        _open.reset(open_token)
        _timer.reset(timer_token)
        if timer.outcome == "busy" or time.monotonic() - timer.started > SLOW_SECONDS:
            save_budget.write(timer.line)


@contextmanager
def step(name: str) -> Iterator[None]:
    """Count the enclosed time as ``name``. Free of cost outside an MCP call."""
    timer = _timer.get()
    if timer is None:
        yield
        return
    outer, mine = _open.get(), _Open()
    token = _open.set(mine)
    started = time.monotonic()
    try:
        yield
    finally:
        _open.reset(token)
        timer.leave(name, time.monotonic() - started, mine, outer)


def waited(name: str, since: float) -> None:
    """Count a wait that began at ``time.monotonic()`` value ``since`` and ends now."""
    timer = _timer.get()
    if timer is not None:
        timer.add(name, max(0.0, time.monotonic() - since), _open.get())


def reply_begins() -> None:
    """The call has its result. The rest of it, less the steps inside, is ``reply``."""
    timer = _timer.get()
    if timer is not None:
        _open.set(timer.begin_reply())


def refused_busy() -> None:
    """The current call, or a search inside it, is turned away as the server is busy."""
    timer = _timer.get()
    if timer is not None:
        timer.outcome = "busy"
