"""Threads of their own for work that polls the database for as long as it waits.

``asyncio.to_thread`` runs everything on one small pool that every request
shares. A loop that polls there, once for each open stream or waiting call,
queues for a connection lock on those threads, and unrelated requests then wait
for a thread. Each kind of loop below polls on its own two threads instead: one
uses the connection while the next is ready. More would only wait for the lock.
Review claims have one thread, which keeps their order.

A stream also answers its client's frames (a check-in, an acknowledgement). Those
may wait a few seconds for a lock, so they have threads of their own as well.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from functools import partial
from typing import Any, TypeVar

T = TypeVar("T")
logger = logging.getLogger(__name__)

# A stream poll that takes longer than this, its wait for a thread included, is slow.
SLOW_POLL_SECONDS = 5.0
# While polls are slow, one line says so this often.
SLOW_LOG_SECONDS = 30.0

# Open agent and workstation streams. They use the registry connection.
_streams = ThreadPoolExecutor(max_workers=2, thread_name_prefix="stream-poll")
# What an open stream's client asked for.
_stream_frames = ThreadPoolExecutor(max_workers=2, thread_name_prefix="stream-frame")
# Review calls waiting for a seat's answer. They use the app connection.
_seat_calls = ThreadPoolExecutor(max_workers=2, thread_name_prefix="seat-poll")
# The review runner's claims, one at a time. A busy shared pool delays none.
_review_claims = ThreadPoolExecutor(max_workers=1, thread_name_prefix="review-claim")


async def _run(executor: ThreadPoolExecutor, fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    """``asyncio.to_thread`` on ``executor``."""
    call = partial(copy_context().run, fn, *args, **kwargs)
    return await asyncio.get_running_loop().run_in_executor(executor, call)


class _SlowPolls:
    """Says in the log when stream polls wait too long. Counts and times only."""

    def __init__(self) -> None:
        self._open: dict[object, float] = {}
        self._logged_at = float("-inf")

    async def watch(self, poll: Awaitable[T]) -> T:
        key, loop = object(), asyncio.get_running_loop()
        self._open[key] = time.monotonic()
        timer = loop.call_later(SLOW_POLL_SECONDS, self._note)
        try:
            return await poll
        finally:
            timer.cancel()
            del self._open[key]

    def _note(self) -> None:
        now = time.monotonic()
        # A timer may fire slightly before its time.
        if now - self._logged_at < SLOW_LOG_SECONDS - 0.05:
            return
        waits = [now - since for since in self._open.values()]
        slow = [wait for wait in waits if wait >= SLOW_POLL_SECONDS - 0.05]
        if not slow:
            return
        self._logged_at = now
        logger.warning(
            "Stream polls are slow: %d of %d open polls have waited over %.0f s, the longest %.1f s",
            len(slow),
            len(waits),
            SLOW_POLL_SECONDS,
            max(slow),
        )
        # The polls now waiting may be the last ones: ask again while they are stuck.
        asyncio.get_running_loop().call_later(SLOW_LOG_SECONDS, self._note)


_slow_polls = _SlowPolls()


async def stream_poll(fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    """Run one step of an open stream's loop."""
    return await _slow_polls.watch(_run(_streams, fn, *args, **kwargs))


async def stream_frame(fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    """Run what an open stream's client asked for."""
    return await _run(_stream_frames, fn, *args, **kwargs)


async def seat_poll(fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    """Run one read of a review call that waits for its answer."""
    return await _run(_seat_calls, fn, *args, **kwargs)


async def review_claim(fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    """Run the review runner's check for a newer release and its claim."""
    return await _run(_review_claims, fn, *args, **kwargs)
