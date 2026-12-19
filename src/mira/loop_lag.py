"""Event-loop stall probe: logs whenever the HTTP event loop stops answering.

One blocked loop stalls every request on the instance at once. A probe sleeps
``INTERVAL_SECONDS`` and measures how late it woke. A wake later than
``WARN_SECONDS`` logs one warning with the delay and the MCP tools in flight,
so the call that held the loop is named in production logs.

That recovery warning only arrives once the loop is free again, so it names
the tools but not the code that held the loop. A small watchdog thread
therefore watches the probe's heartbeat. Once per stall, when the loop has
been unresponsive for longer than the current ``warn`` threshold, it samples
the loop thread's stack and logs it. The sample is sanitized and bounded:
each frame is reduced to module name, function name and line number. No file
paths, arguments or local values are read or logged.
"""

from __future__ import annotations

import asyncio
import logging
import re
import sys
import threading
import time
from collections import deque
from itertools import islice
from types import FrameType

from mira.registry import tool_memory

logger = logging.getLogger(__name__)

INTERVAL_SECONDS = 0.25
WARN_SECONDS = 1.0
MAX_STACK_FRAMES = 20
OUTER_STACK_FRAMES = 8
MAX_NAME_CHARS = 80

_UNSAFE_NAME = re.compile(r"[^A-Za-z0-9_.<>]")


async def watch(*, interval: float = INTERVAL_SECONDS, warn: float = WARN_SECONDS) -> None:
    """Run until cancelled."""
    watchdog = _StallWatchdog(threading.get_ident(), interval=interval, warn=warn)
    watchdog.start()
    try:
        while True:
            started = time.monotonic()
            watchdog.beat(started)
            await asyncio.sleep(interval)
            late = time.monotonic() - started - interval
            if late >= warn:
                tools = ", ".join(tool_memory.in_flight()) or "none"
                logger.warning("Event loop blocked %.2fs; MCP tools in flight: %s", late, tools)
    finally:
        watchdog.stop()


class _StallWatchdog:
    """Thread that samples the loop's stack once per stall over ``warn``."""

    def __init__(self, loop_thread_id: int, *, interval: float, warn: float) -> None:
        self._loop_thread_id = loop_thread_id
        self._interval = interval
        self._warn = warn
        self._lock = threading.Lock()
        self._beat_at: float | None = None
        self._beat_count = 0
        self._sampled_beat = -1
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="loop-lag-watchdog", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        """Stop the thread; it wakes at once, so the join is brief and bounded."""
        self._stop.set()
        if self._thread.is_alive() and self._thread is not threading.current_thread():
            self._thread.join(timeout=1.0)

    def beat(self, at: float) -> None:
        with self._lock:
            self._beat_at = at
            self._beat_count += 1

    def _run(self) -> None:
        poll = max(min(self._warn / 4, self._interval), 0.005)
        while not self._stop.wait(poll):
            self.check(time.monotonic())

    def check(self, now: float) -> bool:
        """Sample and log the stack if the current stall needs it; True if it did."""
        with self._lock:
            if self._beat_at is None or self._sampled_beat == self._beat_count:
                return False
            stalled = now - self._beat_at - self._interval
            if stalled < self._warn:
                return False
            self._sampled_beat = self._beat_count
            frame = sys._current_frames().get(self._loop_thread_id)
            stack = " > ".join(loop_stack(frame)) or "unavailable"
        logger.warning(
            "Event loop stalled %.2fs and counting; MCP tools in flight: %s; loop stack: %s",
            stalled,
            _tools_in_flight(),
            stack,
        )
        return True


def loop_stack(frame: FrameType | None, *, limit: int = MAX_STACK_FRAMES) -> list[str]:
    """Keep the blocking frames and earlier callers, prioritizing application callers."""
    if limit <= 0:
        return []
    outer_limit = min(OUTER_STACK_FRAMES, limit // 2)
    inner_limit = limit - outer_limit
    inner: list[FrameType] = []
    while frame is not None and len(inner) < inner_limit:
        inner.append(frame)
        frame = frame.f_back

    app_callers: deque[tuple[int, FrameType]] = deque(maxlen=outer_limit)
    other_callers: deque[tuple[int, FrameType]] = deque(maxlen=outer_limit)
    depth = 0
    while frame is not None and outer_limit:
        module = frame.f_globals.get("__name__")
        callers = (
            app_callers if isinstance(module, str) and module.startswith("mira.") else other_callers
        )
        callers.append((depth, frame))
        depth += 1
        frame = frame.f_back
    # Prefer application callers, then fill remaining slots with outer framework frames.
    fallback = islice(reversed(other_callers), outer_limit - len(app_callers))
    outer = [*app_callers, *fallback]
    outer.sort(reverse=True)
    return [_stack_entry(caller) for _, caller in outer] + [
        _stack_entry(caller) for caller in reversed(inner)
    ]


def _stack_entry(frame: FrameType) -> str:
    module = frame.f_globals.get("__name__")
    code = frame.f_code
    function = getattr(code, "co_qualname", code.co_name)
    return f"{_safe_name(module)}:{_safe_name(function)}:{int(frame.f_lineno or 0)}"


def _safe_name(name: object) -> str:
    if not isinstance(name, str) or not name:
        return "?"
    return _UNSAFE_NAME.sub("_", name)[:MAX_NAME_CHARS]


def _tools_in_flight() -> str:
    # Called off the loop thread; a concurrent registry change must not kill the sample.
    try:
        return ", ".join(tool_memory.in_flight()) or "none"
    except RuntimeError:
        return "unavailable"
