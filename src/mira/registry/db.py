"""One org-wide registry database: Postgres or MySQL when ``DATABASE_URL`` names
one, otherwise ``$MIRA_INDEX_DIR/registry.db``.

SQL is written once with ``?`` placeholders and portable types; the server
paths rewrite placeholders to ``%s``. MySQL receives the same SQL as Postgres
and translates it (``mira.db.mysql``).
"""

from __future__ import annotations

import logging
import math
import os
import re
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, closing, contextmanager, suppress
from pathlib import Path
from typing import Any

from mira.db import naming
from mira.db.url import backend, is_server
from mira.db.write_log import WriteLog, name_transaction
from mira.registry import busy, call_timing
from mira.registry.busy import RegistryBusy
from mira.registry.model import RegistryError
from mira.registry.save_budget import (
    COMMIT_SECONDS,
    SaveBudget,
    SaveTimedOut,
    SaveUnconfirmed,
)
from mira.tracing import datadog

logger = logging.getLogger(__name__)

# Postgres syntax; the MySQL connection translates it.
_READ_ONLY = "SET default_transaction_read_only = on"
SEARCH_SECONDS = 5
SEARCH_STATEMENT_MS = 3000
# Memory for each sort or grouping of a search on Postgres. A topic of 15 words or
# more groups about 11 MB of matches at 76,000 decisions; the server default of
# 4 MB writes them to disk and reads them back.
SEARCH_WORK_MEM_MB = 16
# Idle read connections kept without a search deadline, per registry.
READER_POOL_SIZE = 4
# The same with one, counted apart so that reads without one never take their place.
# Three searches of each kind (``mcp._SEARCH_CONCURRENCY``) and their side reads
# (``side_reads._THREADS``, for each kind too) use fourteen at once. Reads by id share them. Opening one takes
# longer than most statements of a search.
SEARCH_READER_POOL_SIZE = 14
# An idle server connection older than this is checked with ``SELECT 1``
# before reuse; one that fails is replaced.
READER_PING_AFTER_SECONDS = 30.0
_SQLITE_BUSY_MS = 30_000
# A write transaction on a server holds its locks no longer than this. The idle
# limit (``mira.db.postgres``) ends only a session that stopped sending; this one
# ends a writer that goes on working.
WRITE_HOLD_SECONDS = 300.0
# The longest wait at startup for the schema lock. A server that cannot get it
# gives up and opens the registry on a later use.
SCHEMA_WAIT_SECONDS = 30.0
# PostgreSQL 17 added ``transaction_timeout``; an older server has no such row in
# ``pg_settings``, so only its statements are limited.
_LIMIT_HOLD = (
    "SELECT set_config(name, CASE name WHEN 'statement_timeout' THEN %s "
    "WHEN 'transaction_timeout' THEN %s ELSE %s END, true) FROM pg_settings "
    "WHERE name IN ('statement_timeout', 'transaction_timeout', 'application_name')"
)
_CREATE_INDEX = re.compile(r"\s*CREATE (?:UNIQUE )?INDEX IF NOT EXISTS (\w+)")


class WriteHeldTooLong(Exception):
    """A write transaction passed ``WRITE_HOLD_SECONDS`` and was rolled back.

    Not a ``RegistryError``, which an importer records as one bad item before it
    goes on, and not ``RegistryBusy``, which starts the same write again.
    """

    def __init__(self) -> None:
        super().__init__(
            "The registry write held its locks too long and was rolled back. "
            "Nothing of it was saved."
        )


class DecisionSearchTimeout(RegistryError):
    def __init__(self) -> None:
        super().__init__("Decision search timed out. Narrow the query or use repository filters.")


SCHEMA = [
    """
    CREATE TABLE IF NOT EXISTS registry_learned_rule_weights (
        object_id TEXT PRIMARY KEY,
        weight DOUBLE PRECISION NOT NULL DEFAULT 1,
        provenance TEXT NOT NULL DEFAULT '',
        source_event_ids TEXT NOT NULL DEFAULT '[]'
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS registry_objects (
        id TEXT PRIMARY KEY,
        kind TEXT NOT NULL,
        title TEXT NOT NULL DEFAULT '',
        summary TEXT NOT NULL DEFAULT '',
        body TEXT NOT NULL DEFAULT '',
        scope TEXT NOT NULL DEFAULT 'repo',
        repo TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT 'recorded',
        status_reason TEXT NOT NULL DEFAULT '',
        realization TEXT NOT NULL DEFAULT 'stated',
        confidence DOUBLE PRECISION NOT NULL DEFAULT 0,
        author_kind TEXT NOT NULL DEFAULT 'agent',
        author TEXT NOT NULL DEFAULT '',
        model TEXT NOT NULL DEFAULT '',
        decided_by TEXT NOT NULL DEFAULT '',
        decided_at DOUBLE PRECISION NOT NULL DEFAULT 0,
        ticket TEXT NOT NULL DEFAULT '',
        session TEXT NOT NULL DEFAULT '',
        branch TEXT NOT NULL DEFAULT '',
        pr TEXT NOT NULL DEFAULT '',
        merge_commit TEXT NOT NULL DEFAULT '',
        source_url TEXT NOT NULL DEFAULT '',
        basis TEXT NOT NULL DEFAULT 'statement',
        rationale TEXT NOT NULL DEFAULT '',
        alternatives TEXT NOT NULL DEFAULT '',
        conflict_check TEXT NOT NULL DEFAULT 'none',
        goal TEXT NOT NULL DEFAULT '',
        work_scope TEXT NOT NULL DEFAULT '',
        plan TEXT NOT NULL DEFAULT '',
        owner TEXT NOT NULL DEFAULT '',
        delivery_state TEXT NOT NULL DEFAULT '',
        tested_revision TEXT NOT NULL DEFAULT '',
        method TEXT NOT NULL DEFAULT '',
        result TEXT NOT NULL DEFAULT '',
        artifact_url TEXT NOT NULL DEFAULT '',
        source_system TEXT NOT NULL DEFAULT '',
        source_id TEXT NOT NULL DEFAULT '',
        source_version BIGINT NOT NULL DEFAULT 0,
        sync_status TEXT NOT NULL DEFAULT '',
        synced_at DOUBLE PRECISION NOT NULL DEFAULT 0,
        created_at DOUBLE PRECISION NOT NULL DEFAULT 0,
        updated_at DOUBLE PRECISION NOT NULL DEFAULT 0,
        restored_at DOUBLE PRECISION NOT NULL DEFAULT 0
    )
    """,
    "CREATE INDEX IF NOT EXISTS registry_objects_branch ON registry_objects (repo, branch)",
    "CREATE INDEX IF NOT EXISTS registry_objects_status ON registry_objects (kind, status)",
    """
    CREATE UNIQUE INDEX IF NOT EXISTS registry_objects_source
    ON registry_objects (source_system, source_id)
    WHERE source_system <> ''
    """,
    """
    CREATE TABLE IF NOT EXISTS registry_relationships (
        id TEXT PRIMARY KEY,
        source_id TEXT NOT NULL,
        target_id TEXT NOT NULL,
        type TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'active',
        relation TEXT NOT NULL DEFAULT '',
        new_clause TEXT NOT NULL DEFAULT '',
        existing_clause TEXT NOT NULL DEFAULT '',
        origin TEXT NOT NULL DEFAULT '',
        created_by TEXT NOT NULL DEFAULT '',
        created_at DOUBLE PRECISION NOT NULL DEFAULT 0,
        resolved_by TEXT NOT NULL DEFAULT '',
        resolved_at DOUBLE PRECISION NOT NULL DEFAULT 0,
        UNIQUE (source_id, target_id, type)
    )
    """,
    "CREATE INDEX IF NOT EXISTS registry_rel_target ON registry_relationships (target_id, type)",
    """
    CREATE TABLE IF NOT EXISTS registry_anchors (
        object_id TEXT NOT NULL,
        repo TEXT NOT NULL,
        path TEXT NOT NULL,
        qualified_name TEXT NOT NULL DEFAULT '',
        symbol_kind TEXT NOT NULL DEFAULT '',
        anchor_id TEXT NOT NULL DEFAULT '',
        created_at DOUBLE PRECISION NOT NULL DEFAULT 0,
        PRIMARY KEY (object_id, repo, path, qualified_name)
    )
    """,
    "CREATE INDEX IF NOT EXISTS registry_anchors_path ON registry_anchors (repo, path)",
    """
    CREATE TABLE IF NOT EXISTS registry_conflict_answers (
        object_id TEXT NOT NULL,
        session TEXT NOT NULL,
        choice TEXT NOT NULL,
        answered_by TEXT NOT NULL DEFAULT '',
        answered_at DOUBLE PRECISION NOT NULL DEFAULT 0,
        PRIMARY KEY (object_id, session)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS registry_conflict_prompts (
        id TEXT PRIMARY KEY,
        session TEXT NOT NULL DEFAULT '',
        object_id TEXT NOT NULL DEFAULT '',
        candidate_id TEXT NOT NULL DEFAULT '',
        created_at DOUBLE PRECISION NOT NULL DEFAULT 0
    )
    """,
    "CREATE INDEX IF NOT EXISTS registry_conflict_prompts_session "
    "ON registry_conflict_prompts (session)",
    # Comments mirrored from a source system. ``parent_source_id`` is
    # the source id of the object the comment sits on, so a comment can arrive
    # before its parent and still attach once the parent is imported.
    """
    CREATE TABLE IF NOT EXISTS registry_comments (
        id TEXT PRIMARY KEY,
        source_system TEXT NOT NULL,
        source_id TEXT NOT NULL,
        parent_source_id TEXT NOT NULL,
        author TEXT NOT NULL DEFAULT '',
        body TEXT NOT NULL DEFAULT '',
        source_url TEXT NOT NULL DEFAULT '',
        source_version BIGINT NOT NULL DEFAULT 0,
        source_created_at DOUBLE PRECISION NOT NULL DEFAULT 0,
        archived BIGINT NOT NULL DEFAULT 0,
        synced_at DOUBLE PRECISION NOT NULL DEFAULT 0,
        UNIQUE (source_system, source_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS registry_comments_parent "
    "ON registry_comments (source_system, parent_source_id)",
    # Resumable import walks: one row per (source system, stream).
    """
    CREATE TABLE IF NOT EXISTS registry_sync_state (
        source_system TEXT NOT NULL,
        stream TEXT NOT NULL,
        watermark DOUBLE PRECISION NOT NULL DEFAULT 0,
        walk_since DOUBLE PRECISION NOT NULL DEFAULT 0,
        walk_started_at DOUBLE PRECISION NOT NULL DEFAULT 0,
        after_cursor TEXT NOT NULL DEFAULT '',
        updated_at DOUBLE PRECISION NOT NULL DEFAULT 0,
        PRIMARY KEY (source_system, stream)
    )
    """,
    # Latest relay agent-call report. One row. days_json is the healthy
    # window only; an unhealthy reading keeps the previous window.
    """
    CREATE TABLE IF NOT EXISTS registry_agent_call_snapshot (
        id INTEGER PRIMARY KEY,
        healthy INTEGER NOT NULL,
        reason TEXT NOT NULL DEFAULT '',
        consecutive_zero_days INTEGER NOT NULL,
        tracked_since TEXT NOT NULL DEFAULT '',
        days_json TEXT NOT NULL,
        ingested_at DOUBLE PRECISION NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS registry_text_checks (
        id TEXT PRIMARY KEY,
        principal TEXT NOT NULL,
        person TEXT NOT NULL,
        session TEXT NOT NULL,
        access_key TEXT NOT NULL,
        deadline_at DOUBLE PRECISION NOT NULL,
        payload TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS registry_text_checks_deadline "
    "ON registry_text_checks (deadline_at)",
    """
    CREATE TABLE IF NOT EXISTS registry_text_check_answers (
        job_id TEXT NOT NULL,
        work_id TEXT NOT NULL,
        answer TEXT NOT NULL,
        PRIMARY KEY (job_id, work_id)
    )
    """,
    # Judge answers kept for a check that starts again. Hashes and positions, never words.
    """
    CREATE TABLE IF NOT EXISTS registry_text_check_verdicts (
        scope TEXT NOT NULL,
        item TEXT NOT NULL,
        answer TEXT NOT NULL,
        kept_at DOUBLE PRECISION NOT NULL,
        PRIMARY KEY (scope, item)
    )
    """,
    "CREATE INDEX IF NOT EXISTS registry_text_check_verdicts_kept "
    "ON registry_text_check_verdicts (kept_at)",
]


class RegistryDB:
    """Thread-safe connection wrapper. Rows come back as tuples."""

    postgres = False
    mysql = False
    _read_only = False
    _snapshot = False
    # The save that holds the connection, and when its limits were last set.
    _save: SaveBudget | None = None
    _limit = 0.0
    _limit_at = 0.0
    # The connection was given up: open a new one before the next statement.
    _discarded = False
    # The longest wait for one lock, and for one statement, in seconds. None: no limit.
    _lock_limit: float | None = None
    _statement_limit: float | None = None
    # When the open write transaction has held long enough, on the monotonic clock.
    _held_until: float | None = None
    # Whether the server has no limit on a whole transaction, so each statement
    # gets what is left of the hold; and when that was last set.
    _hold_by_statement = False
    _hold_limit_at = 0.0
    # Whether the open write transaction has moved on to its COMMIT.
    _committing = False

    def __init__(
        self,
        *,
        url: str | None = None,
        path: str | None = None,
        read_only: bool = False,
        search_deadline: float | None = None,
        migrate_schema: bool = True,
    ) -> None:
        self._lock = threading.RLock()
        self._depth = 0
        kind = backend(url) if url else "sqlite"
        if url and kind == "sqlite":
            raise ValueError("the registry URL must be a PostgreSQL or MySQL URL")
        self.postgres = kind == "postgres"
        self.mysql = kind == "mysql"
        self._url = url
        self._path = path
        self._read_only = read_only
        self._search_limited = search_deadline is not None
        self.search_deadline = search_deadline
        self.wording_cache_key: RegistryDB | None = None
        # Idle read connections: (connection, idle since).
        self._readers: list[tuple[RegistryDB, float]] = []
        self._readers_lock = threading.Lock()
        if url:
            from mira.db.postgres import connect

            self.check_search_deadline()
            self._conn: Any = connect(url) if search_deadline is None else connect(url, timeout=3)
            try:
                if search_deadline is not None:
                    if self.postgres:
                        self._conn.execute(f"SET statement_timeout = {SEARCH_STATEMENT_MS}")
                        # Never lowers a server's own larger setting.
                        self._conn.execute(
                            f"SELECT set_config('work_mem', '{SEARCH_WORK_MEM_MB}MB', false) "
                            "WHERE pg_size_bytes(current_setting('work_mem')) "
                            f"< {SEARCH_WORK_MEM_MB} * 1024 * 1024"
                        )
                        # After ten runs PostgreSQL may reuse one plan for every
                        # repository. That plan reads a whole index for a small one.
                        self._conn.execute("SET plan_cache_mode = force_custom_plan")
                        # Compiling a search's statement takes longer than it saves.
                        self._conn.execute("SET jit = off")
                    else:
                        self._conn.execute(
                            f"SET SESSION max_execution_time = {SEARCH_STATEMENT_MS}"
                        )
                        self._conn.execute("SET SESSION lock_wait_timeout = 3")
                if read_only:
                    self._conn.execute(_READ_ONLY)
            except BaseException:
                self._conn.close()
                raise
        else:
            assert path is not None
            if read_only:
                path = Path(path).resolve().as_uri() + "?mode=ro"
            else:
                Path(path).parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(
                path,
                uri=read_only,
                check_same_thread=False,
                isolation_level=None,
                timeout=30.0,
            )
            self._conn.execute(f"PRAGMA busy_timeout={_SQLITE_BUSY_MS}")
            if search_deadline is not None:
                self._conn.execute(f"PRAGMA busy_timeout={SEARCH_STATEMENT_MS}")
                # Reads the current deadline, so a pooled reader honours each use's own.
                self._conn.set_progress_handler(
                    lambda: int(
                        self.search_deadline is not None
                        and time.monotonic() >= self.search_deadline
                    ),
                    1000,
                )
            if not read_only:
                self._enable_wal()
        if read_only or not migrate_schema:
            return
        from mira.registry.migrations import ADVISORY_LOCK_KEY, migrate

        # Concurrent startups serialize on the schema: base tables, then the
        # versioned migrations, in one transaction. A migration may run longer
        # than any other write.
        try:
            with self.transaction(bounded=False):
                if self.server:
                    self._lock_schema(ADVISORY_LOCK_KEY)
                for stmt in SCHEMA:
                    if not self._index_exists(stmt):
                        self.execute(stmt)
                migrate(self)
        except BaseException:
            self.close_quietly()
            raise

    def _lock_schema(self, key: int) -> None:
        """Take the schema lock, waiting at most ``SCHEMA_WAIT_SECONDS``.

        The limit is for this lock only, not for the migrations that follow.
        Raises ``RegistryBusy`` when the time is up.
        """
        if self.postgres:
            previous = self.execute("SELECT current_setting('lock_timeout')")[0][0]
            self._conn.execute(f"SET LOCAL lock_timeout = {math.ceil(SCHEMA_WAIT_SECONDS * 1000)}")
        else:
            self._conn.limit_waits(math.ceil(SCHEMA_WAIT_SECONDS))
        try:
            self.execute("SELECT pg_advisory_xact_lock(?)", (key,))
        finally:
            if self.mysql:
                self._conn.unlimit_waits()
        if self.postgres:
            # A failed wait aborts the transaction, so only success gets here.
            self.execute("SELECT set_config('lock_timeout', ?, true)", (previous,))

    def _index_exists(self, stmt: str) -> bool:
        """Whether ``stmt`` would create an index that PostgreSQL already has.

        ``CREATE INDEX IF NOT EXISTS`` locks the table before it looks. Behind a
        long import it waits, and every later write to that table waits behind it.
        """
        index = _CREATE_INDEX.match(stmt) if self.postgres else None
        return bool(index and self.execute("SELECT to_regclass(?)", (index[1],))[0][0])

    # ── limits of every wait ──────────────────────────────────────────

    def limit_lock_waits(self, seconds: float, *, statement_seconds: float | None = None) -> None:
        """End any wait for a lock after ``seconds`` with ``RegistryBusy``.

        For a connection that many callers share. ``statement_seconds`` also
        ends a statement that runs longer. Lasts until the connection closes.
        """
        with self._lock:
            self._lock_limit, self._statement_limit = seconds, statement_seconds
            self._apply_limits()

    def _apply_limits(self) -> None:
        if self._lock_limit is None or not self.server:
            return
        statement = self._statement_limit or 0
        if self.mysql:
            # Whole seconds are the least MySQL can wait.
            self._conn.limit_session(math.ceil(self._lock_limit), math.ceil(statement))
            return
        self._conn.execute(f"SET lock_timeout = {math.ceil(self._lock_limit * 1000)}")
        if statement:
            self._conn.execute(f"SET statement_timeout = {math.ceil(statement * 1000)}")

    def _raise_if_busy(self, exc: Exception) -> None:
        # A search has its own deadline and its own error for it.
        if self.search_deadline is None and busy.is_refused_lock(
            exc, statement_limit=self._statement_limit is not None
        ):
            raise RegistryBusy() from exc

    @property
    def held_by_this_thread(self) -> bool:
        """Whether this thread has a transaction or a save open on the connection."""
        return bool(self._lock._is_owned())  # type: ignore[attr-defined]

    def _enable_wal(self) -> None:
        """Switching to WAL can fail fast while another opener holds the file; retry."""
        import time

        for attempt in range(50):
            try:
                self._conn.execute("PRAGMA journal_mode=WAL")
                return
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc) or attempt == 49:
                    raise
                time.sleep(0.05)

    @property
    def read_only(self) -> bool:
        """True for a connection opened read-only (no writes, no migrations)."""
        return self._read_only

    @property
    def can_write(self) -> bool:
        """Whether this thread may write: not read-only, not inside its own snapshot read.

        Another thread's snapshot read only makes a write wait for the connection.
        """
        return not self._read_only and not (self._snapshot and self.held_by_this_thread)

    @property
    def in_transaction(self) -> bool:
        return bool(self._depth)

    @property
    def server(self) -> bool:
        """True on a shared database server (Postgres or MySQL), not SQLite."""
        return self.postgres or self.mysql

    def _sql(self, sql: str) -> str:
        return sql.replace("?", "%s") if self.server else sql

    @contextmanager
    def _locked(self) -> Iterator[None]:
        """Hold the connection lock. A wait for another thread is traced."""
        if not self._lock.acquire(blocking=False):
            with call_timing.step("connection_wait"), datadog.span("mira.db.lock_wait"):
                self._lock.acquire()
        try:
            yield
        finally:
            self._lock.release()

    # ── limits of one save ────────────────────────────────────────────

    @contextmanager
    def save_limits(self, save: SaveBudget) -> Iterator[None]:
        """Hold the connection for ``save``; every wait inside ends by its deadline.

        The limits are gone when the block ends. A connection whose limits cannot
        be taken back, or whose COMMIT stalled or failed, is discarded, so the next
        writer never inherits either.
        """
        save.step("connection")
        if not self._lock.acquire(timeout=save.remaining()):
            raise SaveTimedOut()
        try:
            save.step("writes")
            save.check()
            self._save = save
            self._hold_connection(save)
            broken = False
            try:
                yield
            except (SaveTimedOut, SaveUnconfirmed) as exc:
                broken = isinstance(exc, SaveUnconfirmed)
                raise
            except Exception as exc:
                if save.expired:
                    # The database ended a wait at the limit set for this save.
                    raise SaveTimedOut() from exc
                raise
            finally:
                self._save = None
                if self.mysql:
                    self._conn.reconnects = True
                    if not broken:
                        try:
                            self._conn.unlimit_waits()
                        except Exception:
                            broken = True
                if (save.release() or broken) and self.server:
                    self._discard()
        finally:
            self._lock.release()

    def _hold_connection(self, save: SaveBudget) -> None:
        """Let ``save`` cut the connection it now uses."""
        if self.server:
            from mira.db.postgres import pin_socket

            save.hold(pin_socket(self._conn))
        if self.mysql:
            # Only ``_reconnect`` knows this save's time limit.
            self._conn.reconnects = False

    def _discard(self) -> None:
        self._discarded = True
        with suppress(Exception):
            self._conn.close()

    def _reconnect(self) -> None:
        """Replace a dead server connection. A save connects within its own limit."""
        from mira.db.postgres import reconnect

        save = self._save
        if save is None:
            self._conn = reconnect(self._url or "", self._conn)
        else:
            save.check()
            save.hold(None)
            self._conn = reconnect(
                self._url or "",
                self._conn,
                connect_timeout=max(2, math.ceil(save.remaining())),
            )
            self._hold_connection(save)
        if self._read_only:
            self._conn.execute(_READ_ONLY)
        self._apply_limits()
        self._discarded = False

    def _limit_statements(self, *, begin: bool = False) -> None:
        """Give the save's next statement no more than the time that is left.

        Renewed at most once a second. One second is the least, so a statement can
        outlive the deadline by that much; its save still cannot commit.
        """
        save = self._save
        if save is None:
            return
        save.check()
        now = time.monotonic()
        if begin or now - self._limit_at >= 1.0:
            self._set_limit(max(1.0, save.remaining()))

    def _set_limit(self, seconds: float) -> None:
        self._limit, self._limit_at = seconds, time.monotonic()
        if self.postgres:
            # Also ends lock waits. SET LOCAL ends with the transaction.
            self._conn.execute(f"SET LOCAL statement_timeout = {math.ceil(seconds * 1000)}")
        elif self.mysql:
            self._conn.limit_waits(math.ceil(seconds))

    def _claim_commit(self) -> None:
        """Take the save's right to commit, as the last act inside its transaction."""
        if self._save is None:
            return
        self._save.check()
        if self.postgres and self._limit != COMMIT_SECONDS:
            # The COMMIT has its own limit, not what is left of the writes' one.
            self._set_limit(COMMIT_SECONDS)
        self._save.claim()

    def _start_hold(self) -> None:
        """Start the time limit of the write transaction that just opened."""
        now = time.monotonic()
        self._held_until = now + WRITE_HOLD_SECONDS
        if self.postgres:
            version = getattr(getattr(self._conn, "info", None), "server_version", None)
            self._hold_by_statement = version is not None and version < 170000
            self._hold_limit_at = now
            statement = min(WRITE_HOLD_SECONDS, self._statement_limit or WRITE_HOLD_SECONDS)
            self._conn.execute(
                _LIMIT_HOLD,
                (
                    str(math.ceil(statement * 1000)),
                    str(math.ceil(WRITE_HOLD_SECONDS * 1000)),
                    # A shared connection shows the job that holds its locks.
                    naming.connection_name(),
                ),
            )

    def _limit_to_hold(self) -> None:
        """Before PostgreSQL 17, give the next statement only the time left.

        Renewed at most once a second, as ``_limit_statements`` is.
        """
        if self._held_until is None or not self._hold_by_statement:
            return
        now = time.monotonic()
        if now - self._hold_limit_at < 1.0:
            return
        self._hold_limit_at = now
        seconds = max(1.0, self._held_until - now)
        seconds = min(seconds, self._statement_limit or seconds)
        self._conn.execute(f"SET LOCAL statement_timeout = {math.ceil(seconds * 1000)}")

    def _hold_expired(self) -> bool:
        return self._held_until is not None and time.monotonic() >= self._held_until

    def _check_hold(self) -> None:
        if self._hold_expired():
            raise WriteHeldTooLong()

    def _ended_by_hold(self, exc: Exception) -> bool:
        """Whether ``exc`` is the end of a transaction that held too long."""
        if isinstance(exc, WriteHeldTooLong):
            return True
        if not self._hold_expired():
            return False
        # A cancelled statement or an ended transaction was rolled back.
        if getattr(exc, "sqlstate", None) in ("57014", "25P04"):
            return True
        # The session it ended with. A connection lost during COMMIT does not say
        # whether the write was stored, so that error stays as it is.
        return bool(not self._committing and self.postgres and getattr(self._conn, "broken", False))

    def check_search_deadline(self) -> None:
        if self.search_deadline is not None and time.monotonic() >= self.search_deadline:
            raise DecisionSearchTimeout()

    @contextmanager
    def search_reader(self, deadline: float, *, pooled: bool = True) -> Iterator[RegistryDB]:
        with self.reader(deadline=deadline, pooled=pooled) as reader:
            yield reader

    @contextmanager
    def reader(self, *, deadline: float | None = None, pooled: bool = True) -> Iterator[RegistryDB]:
        """A read-only connection with no access to the writer lock.

        Search sets connection-level timeouts at open, so reads without a
        deadline use a different connection from the same bounded idle pool.
        A caller with separate admission slots can use an unpooled connection.
        """
        with (
            call_timing.step("connection_wait"),
            datadog.span("mira.db.reader_checkout", tags={"mira.pooled": pooled}),
        ):
            reader = self._checkout_reader(deadline, pooled=pooled)
        healthy = False
        try:
            reader.wording_cache_key = self.wording_cache_key or self
            yield reader
            healthy = True
        except Exception as exc:
            code = getattr(exc, "sqlstate", None)
            mysql_code = exc.args[0] if self.mysql and exc.args else None
            sqlite_code = getattr(exc, "sqlite_errorcode", None)
            if deadline is not None and (
                time.monotonic() >= deadline
                or code == "57014"
                or mysql_code in (1205, 1317, 3024)
                or (sqlite_code or 0) & 0xFF in (sqlite3.SQLITE_INTERRUPT, sqlite3.SQLITE_BUSY)
            ):
                raise DecisionSearchTimeout() from exc
            raise
        finally:
            self._checkin_reader(reader, healthy and pooled)

    def share_snapshot(self) -> Callable[[], AbstractContextManager[RegistryDB]] | None:
        """A way for another thread to read what this snapshot transaction sees.

        PostgreSQL only. Call it on the connection's own thread, inside
        ``transaction(snapshot=True)``. What it returns opens a second pooled read
        connection in the same snapshot, with the same deadline. That has to begin
        while this transaction is open. Returns None if this database user may not share
        one: to try would fail, and end this transaction.
        """
        [(allowed,)] = self.execute(
            "SELECT has_function_privilege('pg_export_snapshot()', 'EXECUTE')"
        )
        if not allowed:
            return None
        [(name,)] = self.execute("SELECT pg_export_snapshot()")
        pool, deadline = self.wording_cache_key or self, self.search_deadline

        @contextmanager
        def beside() -> Iterator[RegistryDB]:
            with pool.reader(deadline=deadline) as other, other.transaction(snapshot=str(name)):
                yield other

        return beside

    def _checkout_reader(self, deadline: float | None, *, pooled: bool) -> RegistryDB:
        search_limited = deadline is not None
        while True:
            reader, idle_since = None, 0.0
            if pooled:
                with self._readers_lock:
                    for index in range(len(self._readers) - 1, -1, -1):
                        if self._readers[index][0]._search_limited == search_limited:
                            reader, idle_since = self._readers.pop(index)
                            break
            datadog.tag_current({"mira.reused": reader is not None})
            if reader is None:
                try:
                    return RegistryDB(
                        url=self._url, path=self._path, read_only=True, search_deadline=deadline
                    )
                except Exception as exc:
                    if deadline is not None and time.monotonic() >= deadline:
                        raise DecisionSearchTimeout() from exc
                    raise
            reader.search_deadline = deadline
            if reader.server and time.monotonic() - idle_since > READER_PING_AFTER_SECONDS:
                try:
                    reader.execute("SELECT 1")
                except Exception:
                    # A server may close an idle socket: replace it.
                    reader.close_quietly()
                    continue
            return reader

    def _checkin_reader(self, reader: RegistryDB, healthy: bool) -> None:
        reader.search_deadline = None
        reader.wording_cache_key = None
        if healthy and not reader.in_transaction:
            with self._readers_lock:
                self._readers.append((reader, time.monotonic()))
                same = [
                    i
                    for i, (idle, _) in enumerate(self._readers)
                    if idle._search_limited == reader._search_limited
                ]
                limited = reader._search_limited
                if len(same) <= (SEARCH_READER_POOL_SIZE if limited else READER_POOL_SIZE):
                    return
                # The returning reader replaces the oldest of its own mode.
                reader, _ = self._readers.pop(same[0])
        reader.close_quietly()

    def sibling(self) -> RegistryDB:
        """Another writable connection to this database, whose schema is already current."""
        return RegistryDB(url=self._url, path=self._path, migrate_schema=False)

    def close_quietly(self) -> None:
        # A dead socket has nothing left to close.
        with suppress(Exception):
            self.close()

    def execute(self, sql: str, params: tuple | list = ()) -> list[tuple]:
        return self._run(sql, params)[0]

    def execute_rowcount(self, sql: str, params: tuple | list = ()) -> int:
        """Run a write and return how many rows it matched."""
        return self._run(sql, params)[1]

    def _run(self, sql: str, params: tuple | list) -> tuple[list[tuple], int]:
        # Only the thread that holds the connection sees its own save here.
        if "pg_advisory" in sql and self._depth and self._save is not None:
            save = self._save
            previous = save.step("db_lock")
            # Left set when the wait fails, so the log can name who holds it.
            save.lock_wait = (sql, tuple(params))
            try:
                result = self._run_traced(sql, params)
                save.lock_wait = None
                return result
            finally:
                save.step(previous)
        return self._run_traced(sql, params)

    def _run_traced(self, sql: str, params: tuple | list) -> tuple[list[tuple], int]:
        if "pg_advisory" in sql and datadog.enabled():
            # The statement returns when the lock is granted: its time is the wait.
            with datadog.span("mira.db.advisory_lock"):
                return self._run_locked(sql, params)
        return self._run_locked(sql, params)

    def _run_locked(self, sql: str, params: tuple | list) -> tuple[list[tuple], int]:
        """Run one statement. Alone, it starts again while a lock it needs is held."""
        if self.server and not self.held_by_this_thread:
            return busy.call(self, self._run_once, sql, params)
        return self._run_once(sql, params)

    def _run_once(self, sql: str, params: tuple | list) -> tuple[list[tuple], int]:
        try:
            return self._run_statement(sql, params)
        except Exception as exc:
            self._raise_if_busy(exc)
            raise

    def _run_statement(self, sql: str, params: tuple | list) -> tuple[list[tuple], int]:
        with self._locked(), call_timing.step("database"):
            self.check_search_deadline()
            if self._discarded:
                self._reconnect()
            self._check_hold()
            if self._save is not None:
                if self._depth and self.server:
                    self._limit_statements()
                else:
                    self._save.check()
            if self._save is None and self._depth:
                self._limit_to_hold()
            if self.server and (self._depth or self.search_deadline is not None):
                # Inside a transaction a reconnect would silently drop the
                # statements already run, so a dropped connection raises instead.
                with self._conn.cursor() as cur:
                    cur.execute(self._sql(sql), tuple(params))
                    rows = [tuple(r) for r in cur.fetchall()] if cur.description else []
                    return rows, getattr(cur, "rowcount", -1)
            if self.server:
                from mira.db.postgres import ReconnectingCursor

                def _reopen() -> Any:
                    self._reconnect()
                    return self._conn

                with ReconnectingCursor(self._conn.cursor(), on_reconnect=_reopen) as cur:
                    cur.execute(self._sql(sql), tuple(params))
                    rows = [tuple(r) for r in cur.fetchall()] if cur.description else []
                    return rows, getattr(cur, "rowcount", -1)
            cur = self._conn.execute(sql, tuple(params))
            return [tuple(r) for r in cur.fetchall()], cur.rowcount

    @contextmanager
    def transaction(self, *, snapshot: bool | str = False, bounded: bool = True) -> Iterator[None]:
        """Run the enclosed statements atomically. Nested calls join the outer one.

        A snapshot transaction uses one consistent view for reads. A name is that of
        a snapshot another connection shares (``share_snapshot``).
        Holds the connection lock for the whole block, so other threads wait.
        A server socket that is already dead reconnects once before any
        statement runs. A failure after that still raises. On MySQL, locks
        taken with ``pg_advisory_xact_lock`` are released when the block ends.

        On a server, a write transaction that passes ``WRITE_HOLD_SECONDS`` is
        rolled back with ``WriteHeldTooLong``. A snapshot, which only reads, and
        a block opened with ``bounded=False`` have no such limit. A nested call
        keeps what the outer one chose.
        """
        with self._locked():
            if self._depth:
                self._depth += 1
                try:
                    yield
                finally:
                    self._depth -= 1
                return
            if self.server:
                with self._server_transaction(snapshot=snapshot, bounded=bounded):
                    self._depth, self._snapshot = 1, bool(snapshot)
                    try:
                        yield
                    finally:
                        self._depth, self._snapshot = 0, False
                return
            if self._save is not None:
                self._begin_sqlite_save(self._save)
            else:
                self._conn.execute("BEGIN" if snapshot else "BEGIN IMMEDIATE")
            self._depth, self._snapshot = 1, bool(snapshot)
            try:
                yield
                self._claim_commit()
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            else:
                self._commit_sqlite()
            finally:
                self._depth, self._snapshot = 0, False

    @contextmanager
    def transaction_holding(
        self,
        lock: str,
        params: tuple = (),
        *,
        nested: bool = True,
        seconds: float = busy.REQUEST_SECONDS,
    ) -> Iterator[None]:
        """``transaction`` whose first statement is ``lock``, on a server.

        While someone else holds that lock, this gives the connection up between
        attempts, for ``seconds`` or as long as the caller's ``busy.patience``
        lasts. Nothing in the block has run yet, so starting again is safe. In an
        open transaction there is one attempt, or none with ``nested=False``.
        """
        retry: busy.Retry | None = None
        while True:
            entered = outermost = False
            try:
                with self.transaction():
                    outermost = self._depth == 1 and self._save is None
                    if self.server and (nested or self._depth == 1):
                        self.execute(lock, params)
                    entered = True
                    yield
                    return
            except RegistryBusy:
                if entered or not outermost:
                    raise
                retry = retry or busy.Retry(seconds)
                if not retry.wait():
                    raise

    def _begin_sqlite_save(self, save: SaveBudget) -> None:
        """BEGIN for a save: wait for another process's write only until its deadline."""
        previous = save.step("db_lock")
        try:
            wait = math.ceil(save.remaining() * 1000)
            self._conn.execute(f"PRAGMA busy_timeout={wait}")
            self._conn.execute("BEGIN IMMEDIATE")
        finally:
            self._conn.execute(f"PRAGMA busy_timeout={_SQLITE_BUSY_MS}")
            save.step(previous)

    def _commit_sqlite(self) -> None:
        save = self._save
        try:
            if save is None:
                self._conn.execute("COMMIT")
            else:
                # Without WAL, another process's read makes a COMMIT wait.
                wait = math.ceil(save.commit_remaining() * 1000)
                self._conn.execute(f"PRAGMA busy_timeout={wait}")
                try:
                    self._conn.execute("COMMIT")
                finally:
                    self._conn.execute(f"PRAGMA busy_timeout={_SQLITE_BUSY_MS}")
        except Exception as exc:
            if save is None:
                raise
            if self._conn.in_transaction:
                # Refused, not lost: take it back so nothing can commit it later.
                self._conn.execute("ROLLBACK")
            raise SaveUnconfirmed(save.object_id) from exc
        if save is not None:
            save.confirm()

    @contextmanager
    def _server_transaction(self, *, snapshot: bool | str, bounded: bool) -> Iterator[None]:
        """Enter one Postgres or MySQL transaction.

        The server can close an idle socket. The next ``transaction()`` then
        raises before any statement runs. Reconnect once and enter again. A
        failure after the body starts still raises: reconnecting there would
        drop statements already run.
        """
        from mira.db.postgres import is_lost_connection

        save = self._save
        for attempt in range(2):
            started = committed = False
            log: WriteLog | None = None
            try:
                if self._discarded:
                    self._reconnect()
                txn = (
                    self._conn.transaction(snapshot=bool(snapshot))
                    if self.mysql
                    else self._conn.transaction()
                )
                with txn:
                    if snapshot and self.postgres:
                        self._conn.execute(
                            "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"
                        )
                        if isinstance(snapshot, str):
                            # The statement takes no parameters.
                            name = snapshot.replace("'", "''")
                            self._conn.execute(f"SET TRANSACTION SNAPSHOT '{name}'")
                    if bounded and not snapshot:
                        self._start_hold()
                    elif not snapshot and self.postgres:
                        name_transaction(self._conn)
                    self._limit_statements(begin=True)
                    if not snapshot:
                        log = WriteLog(self._conn)
                    started = True
                    yield
                    self._check_hold()
                    self._claim_commit()
                    self._committing = True
                committed = True
                if save is not None:
                    save.confirm()
                return
            except Exception as exc:
                if self.postgres and getattr(self._conn, "broken", False):
                    # The server ended the session, as it does with a transaction
                    # left idle. ``cursor()`` on it raises before any retry can run.
                    self._discarded = True
                if save is not None and save.committing:
                    raise SaveUnconfirmed(save.object_id) from exc
                if self._ended_by_hold(exc):
                    logger.warning(
                        "Registry write rolled back: its transaction passed %.0f seconds",
                        WRITE_HOLD_SECONDS,
                    )
                    if isinstance(exc, WriteHeldTooLong):
                        raise
                    raise WriteHeldTooLong() from exc
                if (
                    isinstance(exc, SaveTimedOut)
                    or attempt
                    or started
                    or self.search_deadline is not None
                    or not is_lost_connection(exc)
                ):
                    raise
                self._reconnect()
            finally:
                if log is not None:
                    failed = "commit_failed" if self._committing else "rolled_back"
                    log.ended("committed" if committed else failed)
                self._held_until = None
                self._committing = False

    @contextmanager
    def import_lock(self, key: int) -> Iterator[bool]:
        """Try a process-wide import lock without keeping a transaction open."""
        if self._url:
            from mira.db.postgres import connect

            # Dedicated connection so registry reconnects cannot release the lock.
            # The lock is session-scoped on both servers: closing releases it.
            with closing(connect(self._url)) as conn:
                with conn.cursor() as cursor:
                    cursor.execute("SELECT pg_try_advisory_lock(%s)", (key,))
                    (locked,) = cursor.fetchone()
                yield bool(locked)
            return

        import fcntl

        assert self._path is not None
        with Path(self._path).open("rb") as database:
            try:
                fcntl.flock(database, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield False
            else:
                yield True

    def close(self) -> None:
        with self._readers_lock:
            readers, self._readers = self._readers, []
        for reader, _ in readers:
            reader.close_quietly()
        with self._lock:
            self._conn.close()


def default_location() -> tuple[str | None, str]:
    """Return ``(server_url, sqlite_path)`` for this deployment.

    ``server_url`` is the Postgres or MySQL ``DATABASE_URL``, or None.
    """
    db_url = os.environ.get("DATABASE_URL", "")
    url = db_url if is_server(db_url) else None
    index_dir = os.environ.get("MIRA_INDEX_DIR", "/data/indexes")
    return url, os.path.join(index_dir, "registry.db")


def is_unique_violation(exc: BaseException) -> bool:
    """True when ``exc`` is a unique-constraint failure on either backend."""
    if isinstance(exc, sqlite3.IntegrityError):
        return "UNIQUE" in str(exc)
    from mira.db.mysql import is_duplicate_key

    if is_duplicate_key(exc):
        return True
    try:
        from psycopg.errors import UniqueViolation
    except ImportError:  # pragma: no cover - psycopg is a dependency
        return False
    return isinstance(exc, UniqueViolation)
