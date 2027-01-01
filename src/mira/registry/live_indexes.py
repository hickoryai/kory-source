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

from mira.db.write_log import write_transaction
from mira.registry.wording import AUTHOR_ROLES

logger = logging.getLogger(__name__)

# Arbitrary constant: the advisory lock that lets one server build at a time.
LOCK_KEY = 1282_5039

# How long a server waits before it asks for that lock, or tries a failed build, again.
RETRY_S = 30.0

# Index name -> what it covers.
INDEXES = {
    # The newest, most trusted decisions, which every wide search reads first.
    # The search ends its order on ``id`` upward. PostgreSQL could not use an
    # ``id`` column here, because the other two are read downward.
    "registry_decisions_newest": "registry_decisions (confidence, created_at)",
    # Whose words a source holds, which every wide search checks for each source of its
    # matches (``wording.text_stamps``). An import adds a row to its source for each
    # decision it finds there, so one source can have thousands. Without this index
    # PostgreSQL reads all of them to find the one or two that name an author.
    "registry_attributions_author": (
        f"registry_attributions (evidence_id) WHERE role IN ({AUTHOR_ROLES})"
    ),
    # Wording reads check both endpoints for approving messages. Most evidence
    # rows have none, so scanning the table for every stamp batch is wasteful.
    "registry_rel_evidence_approving_source": (
        "registry_relationship_evidence (source_object_id) WHERE approving_evidence_id <> ''"
    ),
    "registry_rel_evidence_approving_target": (
        "registry_relationship_evidence (target_object_id) WHERE approving_evidence_id <> ''"
    ),
}

# How many decisions each repository has. Without it PostgreSQL guesses the same
# share for every repository, and for a small one it walks a whole index to find
# rows that a scan of the table finds sooner. So no index is built before it.
STATISTICS = "registry_decisions_repo_lower"
STATISTICS_ON = "(lower(repo))"


def build(db: Any) -> list[str] | None:
    """Build what is missing on PostgreSQL. Returns the names built by this call,
    or None when another server holds the lock, so nothing was checked.

    MySQL and SQLite get none. For the newest decisions both keep to an index on the
    filter, so they would pay for a new one on every save and never use it. The stamps
    that read the authors exist on PostgreSQL only.
    """
    if not db.postgres or not db.can_write:
        return []
    return _build(db._url)


def build_in_background(db: Any) -> None:
    """``build`` on a daemon thread: a build that waits for a long import must
    not hold a thread that requests share, or a shutdown.

    While another server builds, this one keeps asking: a restart may stop that
    server halfway, and then no one else would finish the index. It also tries
    again after an error that passes, such as a lost connection or a deadlock.
    """

    def run() -> None:
        while True:
            try:
                if build(db) is not None:
                    return
            except Exception as exc:  # noqa: BLE001 - searches work without the indexes
                if not _may_pass(exc):
                    logger.warning("Building the registry's live indexes failed", exc_info=True)
                    return
                logger.warning(
                    "Building the registry's live indexes failed; trying again in %.0fs",
                    RETRY_S,
                    exc_info=True,
                )
            time.sleep(RETRY_S)

    threading.Thread(target=run, name="live-indexes", daemon=True).start()


def _may_pass(exc: Exception) -> bool:
    """True for a lost or refused connection, a deadlock and the like. A wrong
    column or a missing permission fails the same way every time.
    """
    try:
        import psycopg
    except ImportError:  # pragma: no cover - MySQL-only install
        return False
    return isinstance(exc, psycopg.OperationalError)


def _build(url: str) -> list[str] | None:
    from mira.db.postgres import connect

    built = []
    # The lock and the builds share one session. If it ends, so do both, and no
    # other server can take a build that still runs for an interrupted one.
    with closing(connect(url)) as conn:
        # The build waits for open transactions to end, however long an import takes.
        conn.execute("SET statement_timeout = 0")
        conn.execute("SET lock_timeout = 0")
        # Never wait inside PostgreSQL for the lock: the other server's build waits
        # for every open statement, so the two would wait for each other.
        if not conn.execute("SELECT pg_try_advisory_lock(%s)", (LOCK_KEY,)).fetchone()[0]:
            return None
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
    with write_transaction(conn):
        conn.execute(f"CREATE STATISTICS {STATISTICS} ON {STATISTICS_ON} FROM registry_decisions")
        conn.execute("ANALYZE registry_decisions")
    return True
