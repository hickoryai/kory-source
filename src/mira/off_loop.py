"""Run one blocking step in a thread without letting a cancellation split it.

``asyncio.to_thread`` stops waiting as soon as its caller is cancelled, but the
thread goes on. Code that handles the cancellation could then act on a row the
thread is still about to change. ``finish`` waits for the step first, so a
cancelled caller sees the same database state as if the step ran on the loop.

A cancellation can still land between two steps. Steps that belong together, such
as marking a review posted and recording its findings, go in one ``fn``.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable
from typing import ParamSpec, TypeVar

P = ParamSpec("P")
T = TypeVar("T")


async def finish(fn: Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
    """``fn(...)`` in a worker thread. A cancellation is raised once ``fn`` has returned."""
    step = asyncio.ensure_future(asyncio.to_thread(fn, *args, **kwargs))
    try:
        return await asyncio.shield(step)
    except asyncio.CancelledError:
        while not step.done():
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.wait({step})
        raise
