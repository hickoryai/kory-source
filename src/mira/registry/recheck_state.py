"""What the background conflict recheck keeps in the database between passes.

A lease lets one pass run at a time across every server. Each verdict is kept
until its record's check finishes, so a restart or a timeout loses none, and
each unfinished record has its own retry time.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any
from uuid import uuid4

from mira.registry.conflicts import judge_messages
from mira.registry.imports import upsert_sync_state_if

_LEASE = ("registry", "conflict_recheck")
# Renewed before each candidate. Longer than one judgment plus its database
# work, and than the two minutes a seat call left by a crash can stay open.
LEASE_SECONDS = 180.0
# Judge calls in a rolling hour, all servers together, at which the recheck
# starts no more. A write's own judge calls and a retry that collects a late
# answer count too.
RECHECK_CALLS_PER_HOUR = 300
# A worker's late answer is ready once its call's deadline passed: at most two
# minutes and ten seconds after the call was queued.
FIRST_RETRY_SECONDS = 300.0
RECHECK_BACKOFF_SECONDS = 3600.0


def _database_now(db: Any) -> str:
    """SQL for seconds since 1970 on the database's clock, which every server shares.

    By the servers' own clocks, one that runs ahead could take a lease early, or
    count no calls in the last hour.
    """
    if not db.server:
        return "((julianday('now') - 2440587.5) * 86400.0)"
    return f"EXTRACT(EPOCH FROM {'NOW(6)' if db.mysql else 'clock_timestamp()'})"


def database_time(db: Any) -> float:
    """Seconds since 1970 on the database's clock."""
    return float(db.execute(f"SELECT {_database_now(db)}")[0][0])  # noqa: S608


def claim_lease(db: Any) -> str | None:
    """The new lease owner, or None while another pass holds an unexpired lease."""
    owner = uuid4().hex
    now = database_time(db)
    if db.mysql:
        won = upsert_sync_state_if(
            db,
            *_LEASE,
            insert={"after_cursor": owner, "updated_at": now},
            update=("after_cursor", "updated_at"),
            accept=lambda row: row["updated_at"] <= now - LEASE_SECONDS,
        )
        return owner if won else None
    claimed = db.execute(
        "INSERT INTO registry_sync_state (source_system, stream, after_cursor, updated_at) "
        "VALUES (?, ?, ?, ?) ON CONFLICT (source_system, stream) DO UPDATE SET "
        "after_cursor = excluded.after_cursor, updated_at = excluded.updated_at "
        "WHERE registry_sync_state.updated_at <= ? RETURNING after_cursor",
        (*_LEASE, owner, now, now - LEASE_SECONDS),
    )
    return owner if claimed else None


def renew_lease(db: Any, owner: str) -> bool:
    """Extend the lease. False when another pass took it over."""
    renewed = db.execute_rowcount(
        f"UPDATE registry_sync_state SET updated_at = {_database_now(db)} "  # noqa: S608
        "WHERE source_system = ? AND stream = ? AND after_cursor = ?",
        (*_LEASE, owner),
    )
    return renewed == 1


def release_lease(db: Any, owner: str) -> None:
    db.execute(
        "DELETE FROM registry_sync_state "
        "WHERE source_system = ? AND stream = ? AND after_cursor = ?",
        (*_LEASE, owner),
    )


def limit_reached(db: Any) -> bool:
    """Whether the last hour already holds ``RECHECK_CALLS_PER_HOUR`` judge calls."""
    rows = db.execute(
        "SELECT COUNT(*) FROM registry_conflict_prompts WHERE created_at > ?",
        (database_time(db) - 3600.0,),
    )
    return int(rows[0][0]) >= RECHECK_CALLS_PER_HOUR


def input_hash(new: dict, existing: dict) -> str:
    """Digest of the judge's whole input: its instructions and both statements."""
    text = json.dumps(judge_messages(new, existing), ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def verdicts(db: Any, object_id: str) -> dict[str, tuple[str, str]]:
    """``{candidate id: (input hash, relation)}`` kept for one record."""
    return {
        row[0]: (row[1], row[2])
        for row in db.execute(
            "SELECT candidate_id, input_hash, relation FROM registry_conflict_verdicts "
            "WHERE object_id = ?",
            (object_id,),
        )
    }


def keep_verdict(
    db: Any, object_id: str, candidate_id: str, digest: str, relation: str, now: float
) -> None:
    db.execute(
        "INSERT INTO registry_conflict_verdicts "
        "(object_id, candidate_id, input_hash, relation, judged_at) VALUES (?, ?, ?, ?, ?) "
        "ON CONFLICT (object_id, candidate_id) DO UPDATE SET input_hash = excluded.input_hash, "
        "relation = excluded.relation, judged_at = excluded.judged_at",
        (object_id, candidate_id, digest, relation, now),
    )


def jev_candidates(db: Any, object_id: str) -> list[str]:
    """The ordered Jev selections from the last successful screen."""
    rows = db.execute(
        "SELECT jev_candidates FROM registry_conflict_rechecks WHERE object_id = ?", (object_id,)
    )
    return json.loads(rows[0][0]) if rows and rows[0][0] is not None else []


def remember_jev(db: Any, object_id: str, candidates: list[str]) -> None:
    """Keep the selection without changing the retry time or attempt count."""
    if candidates:
        db.execute(
            "INSERT INTO registry_conflict_rechecks (object_id, jev_candidates) VALUES (?, ?) "
            "ON CONFLICT (object_id) DO UPDATE SET jev_candidates = excluded.jev_candidates",
            (object_id, json.dumps(candidates)),
        )
    else:
        db.execute(
            "UPDATE registry_conflict_rechecks SET jev_candidates = NULL WHERE object_id = ?",
            (object_id,),
        )


def put_off(db: Any, object_id: str, now: float, *, same_turn: bool = False) -> None:
    """Leave an unfinished record alone: five minutes the first time, then an hour.

    Called at every failed candidate, so a crash keeps the wait. ``same_turn``
    marks a further failure of one turn: it restarts the wait, not the count.
    """
    rows = db.execute(
        "SELECT attempts FROM registry_conflict_rechecks WHERE object_id = ?", (object_id,)
    )
    attempts = (int(rows[0][0]) if rows else 0) + (not same_turn)
    wait = FIRST_RETRY_SECONDS if attempts <= 1 else RECHECK_BACKOFF_SECONDS
    db.execute(
        "INSERT INTO registry_conflict_rechecks (object_id, attempts, retry_at) VALUES (?, ?, ?) "
        "ON CONFLICT (object_id) DO UPDATE SET attempts = excluded.attempts, "
        "retry_at = excluded.retry_at",
        (object_id, attempts, now + wait),
    )


def forget(db: Any, object_id: str) -> None:
    """Drop a finished record's rows."""
    for table in ("registry_conflict_verdicts", "registry_conflict_rechecks"):
        db.execute(f"DELETE FROM {table} WHERE object_id = ?", (object_id,))  # noqa: S608


def sweep(db: Any, unfinished: str, params: tuple) -> None:
    """Drop the rows of every record that is no longer live and unfinished.

    A record superseded, retired, answered by a person or moved to another id
    between passes never reaches ``forget``. ``unfinished`` is the queue's own
    condition on ``registry_decisions``.
    """
    for table in ("registry_conflict_verdicts", "registry_conflict_rechecks"):
        db.execute(
            f"DELETE FROM {table} WHERE NOT EXISTS (SELECT 1 FROM registry_decisions "  # noqa: S608
            f"WHERE registry_decisions.id = {table}.object_id AND {unfinished})",
            params,
        )
