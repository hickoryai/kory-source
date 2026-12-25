"""One log line when a server write transaction opens, and one when it ends.

The lines hold numbers and a job label only, never a statement or a value.
``db_session`` is the PostgreSQL process id or the MySQL connection id, so a
session seen holding a lock leads to the job that opened its transaction. The
lines are on unless ``KORY_SOURCE_WRITE_LOG`` turns them off.
"""

from __future__ import annotations

import itertools
import logging
import os
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from mira.db import naming

logger = logging.getLogger(__name__)

LOG_SWITCH = "KORY_SOURCE_WRITE_LOG"
LOG_OFF = ("off", "0", "false", "no")

_numbers = itertools.count(1)


def _session_id(conn: Any) -> int | str:
    try:
        raw = getattr(conn, "raw", None)
        return int(conn.info.backend_pid if raw is None else raw.thread_id())
    except Exception:  # A connection that cannot say still gets its lines.
        return "unknown"


def _reach_a_log() -> None:
    """A command that set up no logging would drop the lines: send them to stderr."""
    if not logger.hasHandlers():
        logger.addHandler(logging.StreamHandler(sys.stderr))
        logger.setLevel(logging.INFO)


class WriteLog:
    """The two lines of one write transaction."""

    def __init__(self, conn: Any) -> None:
        self._ids = (f"{os.getpid()}-{next(_numbers)}", _session_id(conn), naming.current_job())
        self._started = time.monotonic()
        # Read once, so a transaction never logs only one of its two lines.
        self._on = os.environ.get(LOG_SWITCH, "").strip().lower() not in LOG_OFF
        if self._on:
            _reach_a_log()
            logger.info("write opened txn=%s db_session=%s job=%s", *self._ids)

    def ended(self, result: str) -> None:
        if not self._on:
            return
        logger.info(
            "write ended txn=%s db_session=%s job=%s seconds=%.3f result=%s",
            *self._ids,
            time.monotonic() - self._started,
            result,
        )


def name_transaction(conn: Any) -> None:
    """Show the current job on ``conn``'s PostgreSQL session until the transaction ends.

    A shared connection is named for whoever opened it. MySQL fixes a
    connection's attributes when it connects, so there the log lines say.
    """
    if getattr(conn, "raw", None) is None:
        conn.execute("SELECT set_config('application_name', %s, true)", (naming.connection_name(),))


@contextmanager
def write_transaction(conn: Any) -> Iterator[None]:
    """``conn.transaction()``, named and logged."""
    log: WriteLog | None = None
    result = "rolled_back"
    try:
        with conn.transaction():
            name_transaction(conn)
            log = WriteLog(conn)
            yield
            result = "commit_failed"
        result = "committed"
    finally:
        if log is not None:
            log.ended(result)
