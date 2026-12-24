"""Threads of their own for work that polls the database for as long as it waits.

``asyncio.to_thread`` runs everything on one small pool that every request
shares. A loop that polls there, once for each open stream or waiting call,
queues for a connection lock on those threads, and unrelated requests then wait
for a thread. Each kind of loop below polls on its own two threads instead: one
uses the connection while the next is ready. More would only wait for the lock.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from functools import partial
from typing import Any, TypeVar

T = TypeVar("T")

# Open agent and workstation streams. They use the registry connection.
_streams = ThreadPoolExecutor(max_workers=2, thread_name_prefix="stream-poll")
# Review calls waiting for a seat's answer. They use the app connection.
_seat_calls = ThreadPoolExecutor(max_workers=2, thread_name_prefix="seat-poll")


async def _run(executor: ThreadPoolExecutor, fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    """``asyncio.to_thread`` on ``executor``."""
    call = partial(copy_context().run, fn, *args, **kwargs)
    return await asyncio.get_running_loop().run_in_executor(executor, call)


async def stream_poll(fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    """Run one step of an open stream's loop."""
    return await _run(_streams, fn, *args, **kwargs)


async def seat_poll(fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    """Run one read of a review call that waits for its answer."""
    return await _run(_seat_calls, fn, *args, **kwargs)
