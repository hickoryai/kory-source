"""Keep garbage collection out of tests that time the event loop."""

from __future__ import annotations

import gc
from collections.abc import Iterator
from contextlib import contextmanager


@contextmanager
def no_gc_pause() -> Iterator[None]:
    """Hold off automatic garbage collection while the block is timed.

    A full collection stops every thread. Late in the suite it can outlast a
    test's lag limit, which reads as a stalled loop when nothing blocked it.
    """
    enabled = gc.isenabled()
    gc.disable()
    try:
        yield
    finally:
        if enabled:
            gc.enable()
