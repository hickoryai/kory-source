"""Name the database session a save was waiting behind.

A save that times out says nothing about who held it up, and by the time anyone
looks the holder is usually gone. This writes one log line with the holder's
PostgreSQL process id, the age of its transaction and its state. It never reads
or logs a statement, a record or a value.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from typing import Any

logger = logging.getLogger(__name__)

_QUERY_SECONDS = 3.0
_LIMIT = 3
# Saves that time out together wait behind the same holder, and the server is
# then short of sessions: one of them looks at a time.
_looking = threading.Lock()
_ADVISORY = re.compile(r"SELECT pg_advisory_xact_lock(_shared)?\((.+)\)$")

# Holders of the one advisory lock the save asked for. ``{modes}`` leaves out the
# shared holders when the save asked for the lock shared: they do not block it.
_HOLDERS = (
    "SELECT pid FROM pg_locks WHERE locktype = 'advisory' AND granted AND objsubid = 1 "
    "AND ((classid::bigint << 32) | objid::bigint) = ({key})::bigint{modes}"
)
# Otherwise (the save waited for the app's own connection, or for a table or row):
# whoever some session waits behind now, and holders of locks that stop writes.
_ANY_BLOCKER = (
    "SELECT unnest(pg_blocking_pids(pid)) FROM pg_stat_activity "
    "WHERE datname = current_database() AND wait_event_type = 'Lock' "
    "UNION SELECT pid FROM pg_locks WHERE granted AND ("
    "(locktype = 'advisory' AND mode = 'ExclusiveLock') OR "
    "(locktype = 'relation' AND mode IN ('ShareLock', 'ShareRowExclusiveLock', "
    "'ExclusiveLock', 'AccessExclusiveLock')))"
)


def log_later(db: Any, lock_wait: tuple[str, tuple] | None) -> threading.Thread | None:
    """Write the line on a thread of its own, so the save's answer does not wait."""
    if not db.postgres:
        return None
    if not _looking.acquire(blocking=False):
        logger.warning("Save timed out. Blocking session not read: another save is reading it")
        return None
    thread = threading.Thread(target=_look, args=(db, lock_wait), name="save-blockers", daemon=True)
    try:
        thread.start()
    except RuntimeError:
        # No thread to be had. The save still answers that it timed out.
        _looking.release()
        return None
    return thread


def _look(db: Any, lock_wait: tuple[str, tuple] | None) -> None:
    try:
        _log(db, lock_wait)
    finally:
        _looking.release()


def _log(db: Any, lock_wait: tuple[str, tuple] | None) -> None:
    try:
        source, params = _ANY_BLOCKER, ()
        found = _ADVISORY.match(lock_wait[0]) if lock_wait else None
        if lock_wait and found:
            modes = " AND mode = 'ExclusiveLock'" if found[1] else ""
            source, params = _HOLDERS.format(key=found[2], modes=modes), lock_wait[1]
        # Its own connection: the shared one may be the thing that is stuck.
        with db.reader(deadline=time.monotonic() + _QUERY_SECONDS, pooled=False) as reader:
            rows = reader.execute(
                "SELECT pid, EXTRACT(EPOCH FROM clock_timestamp() - xact_start), state "  # noqa: S608
                "FROM pg_stat_activity WHERE datname = current_database() "
                f"AND pid <> pg_backend_pid() AND pid IN ({source}) "
                f"ORDER BY xact_start NULLS LAST LIMIT {_LIMIT}",
                params,
            )
        holders = "; ".join(
            f"session={pid} transaction_age_seconds="
            f"{'unknown' if age is None else round(float(age), 1)} state={state or 'unknown'}"
            for pid, age, state in rows
        )
        logger.warning("Save timed out. Blocking: %s", holders or "no blocking session found")
    except Exception as exc:
        # Only the type: a database error can quote a statement's values.
        logger.warning("Save timed out. Blocking session not read: %s", type(exc).__name__)
