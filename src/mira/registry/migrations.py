"""Versioned, additive registry migrations.

``db.SCHEMA`` stays the idempotent base. Everything added after it lives in
``registry/migrations/NNN_name.sql`` and is applied once, in order, inside one
transaction per file, and recorded in ``registry_schema_migrations`` with the
file's SHA-256.

- A rerun is a no-op. Concurrent startups serialize: SQLite on
  ``BEGIN IMMEDIATE``, PostgreSQL on a transaction-scoped advisory lock,
  MySQL on a named lock held until the transaction block ends, and each
  re-reads the ledger after taking the lock.
- MySQL commits each schema statement on its own, so a migration interrupted
  there can leave its first statements applied and no ledger row. Each
  statement runs behind an existence check (``mira.db.mysql``), so the
  restart skips what exists and records the ledger row last. Statement kinds
  without such a check are refused on MySQL.
- A ledger row this code does not know (a newer deployment ran first), or a
  checksum that no longer matches a released file, stops startup. Released
  migration files are never edited; add a new one instead.
- One audited exception: after release, a comment-only edit removed an internal
  reference from ``001_provenance.sql``. ``LEDGER_CHECKSUMS`` binds that exact
  current file to its released checksum, and the ledger keeps recording the
  released value, so databases stamped by either release start and roll back
  cleanly. Any other byte change still stops startup.
- A migration may name a data step (``STEPS``) that runs after its statements
  and before its ledger row, in the same transaction, under the startup lock.
  Keep such steps small: a long one holds every starting instance. Migration
  016 has none. Its data (``mira.registry.split``) is copied by the registry
  jobs in short committed batches after startup.
- Otherwise nothing here drops or rewrites data. Rollback is disabling the
  features that read the new tables, not deleting provenance.
"""

from __future__ import annotations

import hashlib
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from importlib import resources
from typing import Any

LEDGER = """
CREATE TABLE IF NOT EXISTS registry_schema_migrations (
    version BIGINT PRIMARY KEY,
    name TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    applied_at DOUBLE PRECISION NOT NULL DEFAULT 0
)
"""
# Arbitrary constant: the PostgreSQL advisory lock that serializes migrations.
ADVISORY_LOCK_KEY = 1282_5001
# (version, SHA-256 of the packaged file) -> SHA-256 the ledger records for it.
# Only for comment-only edits made after release; the SQL statements are
# byte-identical. Never add an entry for a change that alters a statement.
LEDGER_CHECKSUMS: dict[tuple[int, str], str] = {
    (
        1,
        "b5fb28a0e97ea1a944831b571fe558fdd9faa2efbfa4e053745c986be57f7cfd",
    ): "0fcb1bff083ff2355aa5ee0e40d6162cf98bce2fe89b4235ee5aead63a9798c6",  # v0.11.0
}
logger = logging.getLogger(__name__)


def _search_words_on_empty(db: Any) -> None:
    """A registry with no records yet has a complete word index (migration 020).

    Every later write indexes itself, so searches use the index at once. A
    registry with records leaves this to the registry jobs' backfill.
    """
    from mira.registry import search_words

    for table in ("registry_decisions", "registry_objects"):
        if db.execute(f"SELECT 1 FROM {table} LIMIT 1"):  # noqa: S608 - fixed names
            return
    search_words.mark_ready(db, 0.0)


def _search_count_indexes(db: Any) -> None:
    """The indexes that a wide search's count reads (migration 051).

    Migration 046 first built them, without the ``scope_owner`` that every read now
    tests. A registry that has those gets them again with it.
    MySQL has no index-only count over these text columns and keeps the join.
    A registry with no records has nothing to fill, so it counts this way at once.
    """
    from mira.registry import search_words

    if db.mysql:
        return
    for name in ("scope", "stale"):
        db.execute(f"DROP INDEX IF EXISTS registry_decisions_search_{name}")
    for statement in search_words.COUNT_INDEXES:
        db.execute(statement)
    for table in ("registry_decisions", "registry_objects"):
        if db.execute(f"SELECT 1 FROM {table} LIMIT 1"):  # noqa: S608 - fixed names
            return
    search_words.mark_filled(db, 0.0)


def _search_copy(db: Any) -> None:
    """The change log that lets a server match words in memory (migration 049)."""
    from mira.registry import search_postings

    if not db.postgres:
        return
    # Older servers have no 64-bit transaction ids. Without the flag they match in SQL.
    if int(db.execute("SELECT current_setting('server_version_num')")[0][0]) < 130000:
        return
    for statement in search_postings.SCHEMA:
        db.execute(statement)


STEPS: dict[int, Callable[[Any], None]] = {
    20: _search_words_on_empty,
    49: _search_copy,
    51: _search_count_indexes,
}
_FILE = re.compile(r"^(?P<version>\d{3})_(?P<name>[a-z0-9_]+)\.sql$")


class MigrationError(RuntimeError):
    """The database and this code disagree about the schema. Startup stops."""


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    sql: str

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.sql.encode()).hexdigest()

    @property
    def ledger_sha256(self) -> str:
        """The checksum recorded in, and required of, the migration ledger."""
        return LEDGER_CHECKSUMS.get((self.version, self.sha256), self.sha256)

    def statements(self) -> list[str]:
        body = "\n".join(
            line for line in self.sql.splitlines() if not line.strip().startswith("--")
        )
        return [s.strip() for s in re.split(r";\s*$", body, flags=re.M) if s.strip()]


def available() -> list[Migration]:
    """Every migration packaged with this code, in version order."""
    root = resources.files("mira.registry").joinpath("migrations")
    found: list[Migration] = []
    for entry in root.iterdir():
        match = _FILE.match(entry.name)
        if match:
            found.append(
                Migration(int(match["version"]), match["name"], entry.read_text(encoding="utf-8"))
            )
    found.sort(key=lambda m: m.version)
    versions = [m.version for m in found]
    if versions != list(range(1, len(found) + 1)):
        raise MigrationError(f"registry migrations are not contiguous: {versions}")
    return found


def applied(db: Any) -> dict[int, tuple[str, str]]:
    rows = db.execute("SELECT version, name, sha256 FROM registry_schema_migrations")
    return {int(r[0]): (r[1], r[2]) for r in rows}


def _check(known: list[Migration], done: dict[int, tuple[str, str]]) -> None:
    by_version = {m.version: m for m in known}
    for version, (name, sha) in sorted(done.items()):
        mig = by_version.get(version)
        if mig is None:
            raise MigrationError(
                f"registry schema has migration {version} ({name}) that this code does not "
                "know; deploy the newer code or restore the matching image"
            )
        if mig.ledger_sha256 != sha:
            raise MigrationError(
                f"registry migration {version} ({name}) changed after it was applied; "
                "released migrations are immutable"
            )


def migrate(db: Any, *, now: float = 0.0, known: list[Migration] | None = None) -> list[int]:
    """Apply pending migrations. Returns the versions applied by this call."""
    known = available() if known is None else known
    db.execute(LEDGER)
    ran: list[int] = []
    for mig in known:
        with db.transaction():
            if db.server:
                db.execute("SELECT pg_advisory_xact_lock(?)", (ADVISORY_LOCK_KEY,))
            done = applied(db)
            _check(known, done)
            if mig.version in done:
                continue
            for stmt in mig.statements():
                db.execute(stmt)
            step = STEPS.get(mig.version)
            if step is not None:
                step(db)
            db.execute(
                "INSERT INTO registry_schema_migrations (version, name, sha256, applied_at) "
                "VALUES (?, ?, ?, ?)",
                (mig.version, mig.name, mig.ledger_sha256, now),
            )
            ran.append(mig.version)
    _check(known, applied(db))
    return ran
