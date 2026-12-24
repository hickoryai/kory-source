"""Indexes built while the server runs, not by a migration.

A migration builds an index inside the startup transaction. On PostgreSQL that
stops every write to the table until the build ends, and startup waits behind
any import that holds the table. These indexes only make a read faster: the
read returns the same rows without them, so nothing waits for them.
"""

from __future__ import annotations

import logging
import threading
import time
from contextlib import closing
from typing import Any

logger = logging.getLogger(__name__)

# Arbitrary constant: the advisory lock that lets one server build at a time.
LOCK_KEY = 1282_5039

# Index name -> what it covers.
INDEXES = {
    # The newest, most trusted decisions, which every wide search reads first.
    # The search ends its order on ``id`` upward. PostgreSQL could not use an
    # ``id`` column here, because the other two are read downward.
    "registry_decisions_newest": "registry_decisions (confidence, created_at)",
}

# How many decisions each repository has. Without it PostgreSQL guesses the same
# share for every repository, and for a small one it walks a whole index to find
# rows that a scan of the table finds sooner. So no index is built before it.
STATISTICS = "registry_decisions_repo_lower"
STATISTICS_ON = "(lower(repo))"


def build(db: Any) -> list[str]:
    """Build what is missing on PostgreSQL. Returns the names built by this call.

    MySQL and SQLite get none: for this read both keep to an index on the
    filter, so they would pay for a new one on every save and never use it.
    """
    if not db.postgres or not db.can_write:
        return []
    return _build(db._url)


def build_in_background(db: Any) -> None:
    """``build`` on a daemon thread: a build that waits for a long import must
    not hold a thread that requests share, or a shutdown."""

    def run() -> None:
        try:
            build(db)
        except Exception:  # noqa: BLE001 - searches work without it; the next start tries again
            logger.warning("Building the registry's live indexes failed", exc_info=True)

    threading.Thread(target=run, name="live-indexes", daemon=True).start()


def _build(url: str) -> list[str]:
    from mira.db.postgres import connect

    built = []
    # The lock and the builds share one session. If it ends, so do both, and no
    # other server can take a build that still runs for an interrupted one.
    with closing(connect(url)) as conn:
        # The build waits for open transactions to end, however long an import takes.
        conn.execute("SET statement_timeout = 0")
        conn.execute("SET lock_timeout = 0")
        if not conn.execute("SELECT pg_try_advisory_lock(%s)", (LOCK_KEY,)).fetchone()[0]:
            return []
        if _add_statistics(conn):
            built.append(STATISTICS)
        for name, target in INDEXES.items():
            row = conn.execute(
                "SELECT indisvalid FROM pg_index WHERE indexrelid = to_regclass(%s)", (name,)
            ).fetchone()
            if row and row[0]:
                continue
            if row:
                logger.info("Replacing index %s, whose build was interrupted", name)
                conn.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {name}")
            started = time.monotonic()
            conn.execute(f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {name} ON {target}")
            logger.info("Built index %s in %.1fs", name, time.monotonic() - started)
            built.append(name)
    return built


def _add_statistics(conn: Any) -> bool:
    """Create and fill the statistics unless they exist. Saves go on meanwhile.

    One transaction, so that statistics that exist have been filled. Autovacuum
    refreshes them later.
    """
    if conn.execute(
        "SELECT 1 FROM pg_statistic_ext "
        "WHERE stxname = %s AND stxrelid = to_regclass('registry_decisions')",
        (STATISTICS,),
    ).fetchone():
        return False
    with conn.transaction():
        conn.execute(f"CREATE STATISTICS {STATISTICS} ON {STATISTICS_ON} FROM registry_decisions")
        conn.execute("ANALYZE registry_decisions")
    return True
