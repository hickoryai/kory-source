"""Reads that a wide decision search makes at the same time, all of one snapshot.

A search checks its 1,000 best matches with several statements that do not need each
other's rows. One after another they took about half of the search. Here a search hands
some of them to other pooled read connections that see the same snapshot
(``RegistryDB.share_snapshot``), and goes on with the rest on its own. PostgreSQL only.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor, wait
from contextvars import ContextVar
from typing import Any, TypeVar

from mira.registry.db import DecisionSearchTimeout

logger = logging.getLogger(__name__)

T = TypeVar("T")

# A server opens at most twice this many more connections for side reads: these are for
# searches such as the one beside a save, and as many are for ``get_live_decisions``. One
# search has up to three at once, or four on a server that has just started. The service
# admits three of each kind at a time (``mcp._SEARCH_CONCURRENCY``), so a read that finds
# no free thread runs on its own search.
_THREADS = 4
_pool = ThreadPoolExecutor(max_workers=_THREADS, thread_name_prefix="search-side")
# Held from handing over a read until it ends or is cancelled, so reads do not queue.
_free = threading.Semaphore(_THREADS)
_grouped_pool = ThreadPoolExecutor(max_workers=_THREADS, thread_name_prefix="grouped-side")
_grouped_free = threading.Semaphore(_THREADS)
# Set for a ``get_live_decisions`` search, in the context its thread runs in.
GROUPED: ContextVar[bool] = ContextVar("grouped_search", default=False)


class SideReads:
    """Side reads for one search. Use it on the thread that holds ``db``.

    As a context manager it cancels, at the end, each read that has not started. Leave it
    before the snapshot transaction ends: no other connection can join the snapshot later.
    """

    def __init__(self, db: Any) -> None:
        self.db = db
        self._beside: Callable[[], Any] | None = None
        self._refused = False
        self._begun: list[Future] = []

    def __enter__(self) -> SideReads:
        return self

    def __exit__(self, *_: object) -> None:
        for begun in self._begun:
            begun.cancel()
        self._begun.clear()

    def prepare(self) -> None:
        """Share the snapshot now, for reads that begin inside a savepoint."""
        db = self.db
        if self._beside is None and not self._refused and db.postgres and db._snapshot:
            self._beside = db.share_snapshot()
            self._refused = self._beside is None

    def begin(self, read: Callable[[Any], T]) -> Callable[[], T]:
        """Start ``read(connection)`` if a thread is free. Returns how to get its result.

        A read that has not started when its result is wanted runs on the search's own
        connection, so a busy server never makes a search wait for a thread.
        """
        db = self.db
        if self._refused or not db.postgres or not db._snapshot:
            return lambda: read(db)
        free = _grouped_free if GROUPED.get() else _free
        if not free.acquire(blocking=False):
            return lambda: read(db)
        try:
            begun = self._hand_over(read)
        except BaseException:
            free.release()
            raise
        if begun is None:
            free.release()
            return lambda: read(db)
        begun.add_done_callback(lambda _: free.release())
        self._begun.append(begun)

        def result() -> T:
            if begun.cancel():
                return read(db)
            # Its connection may still be opening, which no statement limit covers.
            deadline = db.search_deadline
            left = None if deadline is None else max(0.0, deadline - time.monotonic())
            if not wait([begun], left).done:
                raise DecisionSearchTimeout()
            try:
                return begun.result()
            except DecisionSearchTimeout:
                raise
            except Exception as exc:  # noqa: BLE001 - such as no free connection
                logger.warning("Side read repeated: %s", type(exc).__name__)
                return read(db)

        return result

    def _hand_over(self, read: Callable[[Any], T]) -> Future[T] | None:
        """Give ``read`` to a thread, or return None if the snapshot cannot be shared."""
        self.prepare()
        beside = self._beside
        if beside is None:
            return None

        def aside() -> T:
            with beside() as other:
                return read(other)

        return (_grouped_pool if GROUPED.get() else _pool).submit(aside)
