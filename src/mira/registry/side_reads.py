"""Reads that a wide decision search makes at the same time, all of one snapshot.

A search checks its 1,000 best matches with several statements that do not need each
other's rows. One after another they took about half of the search. Here a search hands
some of them to other pooled read connections that see the same snapshot
(``RegistryDB.share_snapshot``), and goes on with the rest on its own. PostgreSQL only.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any, TypeVar

from mira.registry.db import DecisionSearchTimeout

logger = logging.getLogger(__name__)

T = TypeVar("T")

# A server opens at most this many more connections for side reads. All its searches share
# them. One search has up to three at once, and the service admits two at a time
# (``mcp._SEARCH_CONCURRENCY``), so a read that finds no free thread runs on its own search.
_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="search-side")


class SideReads:
    """Side reads for one search. Use it on the thread that holds ``db``."""

    def __init__(self, db: Any) -> None:
        self.db = db
        self._beside: Callable[[], Any] | None = None

    def begin(self, read: Callable[[Any], T]) -> Callable[[], T]:
        """Start ``read(connection)`` if a thread is free. Returns how to get its result.

        A read that has not started when its result is wanted runs on the search's own
        connection, so a busy server never makes a search wait for a thread.
        """
        db = self.db
        if not db.postgres or not db._snapshot:
            return lambda: read(db)
        if self._beside is None:
            self._beside = db.share_snapshot()
        beside = self._beside

        def aside() -> T:
            with beside() as other:
                return read(other)

        begun = _pool.submit(aside)

        def result() -> T:
            if begun.cancel():
                return read(db)
            try:
                return begun.result()
            except DecisionSearchTimeout:
                raise
            except Exception as exc:  # noqa: BLE001 - such as no free connection
                logger.warning("Side read repeated: %s", type(exc).__name__)
                return read(db)

        return result
