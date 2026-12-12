"""Move registry records out of ``registry_objects`` into one table per kind.

Migration 016 creates the tables; :func:`run` fills them. It is also run at
startup and by the hourly jobs, so a record an older instance wrote during a
rolling deploy still moves. Every step is safe to repeat and to resume after a
crash: on PostgreSQL and SQLite the migration runs it in one transaction with
its ledger row, and on MySQL (where schema statements commit on their own) each
step skips what an earlier, interrupted run already did.

1. Each ``registry_objects`` row gets its new id, recorded in
   ``registry_id_aliases``: ``dec_`` / ``cpt_`` / ``evd_`` / ``doc_`` with the
   same 12 hex digits for decisions (rules, constraints and requirements are
   decisions), concepts, evidence and documents, and the lower-case ticket key
   for work. Work items that share a ticket become one: the copy mirrored from
   Linear wins, else the oldest. A work item with no ticket is not moved. It
   stays in ``registry_objects`` and :func:`unmoved` lists it for a person to
   decide on.
2. Each row is copied into its table under its new id. ``registry_objects``
   is left exactly as it was.
3. Every table that names a record moves to the new ids: relationships,
   anchors, conflict answers and prompts, decision evidence, attributions,
   decision versions, relationship and anchor evidence, owner corrections,
   pair comparisons, AGENTS.md rule identities and versions, learned rule
   weights, and mirrored comments. A row that would duplicate one already at
   the new id (two merged work items with the same link) is folded into it;
   relationship evidence moves to the link that stays. ``addresses`` links
   become ``records``. Stored source revisions are content-addressed and keep
   the ids they were written with; readers map those through the aliases.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Iterable
from typing import Any

from mira.registry import tables
from mira.registry.authority import pair_key
from mira.registry.model import LEGACY_CLAIM_KINDS, LEGACY_LINK_TYPES

logger = logging.getLogger(__name__)

LEGACY = "registry_objects"
# Alias reasons. Only ``split`` rows were copied; the others point at a record
# that took over another id.
SPLIT = "split"
MERGED = "merged_duplicate"
TICKET_MOVED = "ticket_moved"

_BATCH = 500
# Columns that name a record, with the unique key (if any) the column is part of.
# A table with no unique key over the column is moved with one statement.
REFERENCES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("registry_relationships", "source_id", ("source_id", "target_id", "type")),
    ("registry_relationships", "target_id", ("source_id", "target_id", "type")),
    ("registry_anchors", "object_id", ("object_id", "repo", "path", "qualified_name")),
    ("registry_conflict_answers", "object_id", ("object_id", "session")),
    ("registry_conflict_prompts", "object_id", ()),
    ("registry_conflict_prompts", "candidate_id", ()),
    (
        "registry_decision_evidence",
        "object_id",
        ("object_id", "decision_revision", "evidence_id", "evidence_role", "quote_start"),
    ),
    ("registry_attributions", "object_id", ()),
    ("registry_decision_versions", "object_id", ("object_id", "revision")),
    ("registry_relationship_evidence", "source_object_id", ()),
    ("registry_relationship_evidence", "target_object_id", ()),
    (
        "registry_anchor_evidence",
        "object_id",
        (
            "object_id",
            "evidence_id",
            "repository",
            "observed_commit",
            "path",
            "qualified_name",
            "line_start",
        ),
    ),
    (
        "registry_owner_corrections",
        "new_id",
        ("new_id", "old_id", "new_revision", "old_revision", "mode"),
    ),
    (
        "registry_owner_corrections",
        "old_id",
        ("new_id", "old_id", "new_revision", "old_revision", "mode"),
    ),
    (
        "registry_pair_comparisons",
        "first_id",
        ("access_key", "first_id", "first_revision", "second_id", "second_revision"),
    ),
    (
        "registry_pair_comparisons",
        "second_id",
        ("access_key", "first_id", "first_revision", "second_id", "second_revision"),
    ),
    ("registry_pair_comparisons", "subject_id", ()),
    ("registry_agent_rule_identities", "object_id", ()),
    ("registry_agent_rule_versions", "object_id", ("object_id", "version")),
    ("registry_learned_rule_weights", "object_id", ("object_id",)),
    # Filled after the copy; a ticket that moves later takes its comments along.
    ("registry_comments", "parent_id", ()),
)

_HEX_ID = re.compile(r"reg_(?P<hex>[0-9a-f]+)")


def legacy_kind(kind: str) -> str:
    """A ``registry_objects`` kind as today's kind."""
    return "decision" if kind in LEGACY_CLAIM_KINDS else kind


def new_record_id(old_id: str, kind: str) -> str:
    """The id a non-work record gets: its kind's prefix and the same hex digits."""
    match = _HEX_ID.fullmatch(old_id)
    return tables.PREFIXES[kind] + (match["hex"] if match else old_id)


def _marks(n: int) -> str:
    return ", ".join("?" for _ in range(n))


def _legacy_exists(db: Any) -> bool:
    try:
        db.execute(f"SELECT 1 FROM {LEGACY} WHERE 1 = 0")
    except Exception:
        return False
    return True


def resolve(db: Any, object_id: str) -> str:
    """The id ``object_id`` has now: itself, or where its aliases lead."""
    seen = {object_id}
    current = object_id
    for _ in range(8):
        rows = db.execute(f"SELECT new_id FROM {tables.ALIASES} WHERE old_id = ?", (current,))
        if not rows or rows[0][0] in seen:
            return current
        current = rows[0][0]
        seen.add(current)
    return current


def old_ids(db: Any, object_id: str) -> list[str]:
    """Every earlier id of ``object_id``, nearest first (for content-addressed reads)."""
    out: list[str] = []
    frontier = [object_id]
    while frontier and len(out) < 64:
        marks = _marks(len(frontier))
        found = [
            r[0]
            for r in db.execute(
                f"SELECT old_id FROM {tables.ALIASES} WHERE new_id IN ({marks}) ORDER BY old_id",
                frontier,
            )
            if r[0] not in out and r[0] != object_id
        ]
        out += found
        frontier = found
    return out


# ── step 1: ids ──────────────────────────────────────────────────────────


def _aliased(db: Any, ids: list[str]) -> set[str]:
    found: set[str] = set()
    for start in range(0, len(ids), _BATCH):
        chunk = ids[start : start + _BATCH]
        found |= {
            r[0]
            for r in db.execute(
                f"SELECT old_id FROM {tables.ALIASES} WHERE old_id IN ({_marks(len(chunk))})",
                chunk,
            )
        }
    return found


def _add_aliases(db: Any, rows: list[tuple[str, str, str, str]], now: float) -> int:
    """Insert ``(old_id, new_id, kind, reason)`` rows not already recorded."""
    known = _aliased(db, [r[0] for r in rows])
    fresh = [r for r in rows if r[0] not in known]
    for start in range(0, len(fresh), _BATCH):
        chunk = fresh[start : start + _BATCH]
        values = ", ".join("(?, ?, ?, ?, ?)" for _ in chunk)
        db.execute(
            f"INSERT INTO {tables.ALIASES} (old_id, new_id, kind, reason, created_at) "
            f"VALUES {values}",
            [v for r in chunk for v in (*r, now)],
        )
    return len(fresh)


def _work_winner(rows: list[tuple]) -> tuple:
    """Of work rows ``(id, ticket, source_system, created_at)`` for one ticket, the one kept."""
    return min(rows, key=lambda r: (r[2] != "linear", float(r[3] or 0), r[0]))


def _plan_ids(db: Any, now: float) -> dict[str, int]:
    """Give every unmoved ``registry_objects`` row its new id. Returns counts."""
    counts = {"aliased": 0, "merged_duplicates": 0, "no_ticket": 0, "unknown_kind": 0}
    rows = db.execute(
        f"SELECT o.id, o.kind, o.ticket, o.source_system, o.created_at FROM {LEGACY} o "
        f"WHERE NOT EXISTS (SELECT 1 FROM {tables.ALIASES} a WHERE a.old_id = o.id) "
        "ORDER BY o.id"
    )
    aliases: list[tuple[str, str, str, str]] = []
    work: dict[str, list[tuple]] = {}
    for oid, kind, ticket, system, created in rows:
        kind = legacy_kind(str(kind))
        if kind == "work":
            key = tables.work_key(ticket)
            if key:
                work.setdefault(key, []).append((oid, ticket, system, created))
            else:
                counts["no_ticket"] += 1
            continue
        if kind not in tables.TABLES:
            counts["unknown_kind"] += 1
            continue
        aliases.append((oid, new_record_id(oid, kind), kind, SPLIT))
    for key, group in work.items():
        existing = db.execute(
            "SELECT id, ticket, source_system, created_at FROM registry_work WHERE id = ?", (key,)
        )
        if existing:
            # Already moved (an earlier pass, or written since): these join it. If
            # one of them wins over the row there (Linear's copy over a hand-made
            # one), its fields take over that row; the key stays.
            keep = _work_winner([*group, existing[0]])
            if keep[0] != key:
                _take_over(db, key, keep[0])
                # The winner's legacy row is now the one a later edit refreshes
                # from; the row it displaced must never be copied back over it.
                db.execute(
                    f"UPDATE {tables.ALIASES} SET reason = ? WHERE new_id = ? AND reason = ?",
                    (MERGED, key, SPLIT),
                )
            for row in group:
                won = row[0] == keep[0]
                aliases.append((row[0], key, "work", SPLIT if won else MERGED))
                counts["merged_duplicates"] += 0 if won else 1
            if keep[0] != key:
                counts["merged_duplicates"] += 1  # the work it displaced
            continue
        keep = _work_winner(group)
        aliases.append((keep[0], key, "work", SPLIT))
        for row in group:
            if row[0] != keep[0]:
                aliases.append((row[0], key, "work", MERGED))
                counts["merged_duplicates"] += 1
    counts["aliased"] = _add_aliases(db, aliases, now)
    return counts


def _take_over(db: Any, key: str, old_id: str) -> None:
    """Write legacy work ``old_id``'s fields over the work keyed ``key``."""
    cols = tables.columns("work")
    row = db.execute(
        f"SELECT {', '.join(_legacy_columns('work')[1:])} FROM {LEGACY} o WHERE o.id = ?",
        (old_id,),
    )
    if row:
        sets = ", ".join(f"{c} = ?" for c in cols[1:])
        db.execute(f"UPDATE registry_work SET {sets} WHERE id = ?", [*row[0], key])


# ── step 2: rows ─────────────────────────────────────────────────────────


def _legacy_columns(kind: str) -> list[str]:
    """The ``registry_objects`` expression feeding each of ``kind``'s columns."""
    return ["a.new_id" if c == "id" else f"o.{c}" for c in tables.columns(kind)]


def _copy_rows(db: Any) -> dict[str, int]:
    """Copy every row with a ``split`` alias into its table, once."""
    copied: dict[str, int] = {}
    for kind, name in tables.TABLES.items():
        cols = tables.columns(kind)
        copied[kind] = db.execute_rowcount(
            f"INSERT INTO {name} ({', '.join(cols)}) "
            f"SELECT {', '.join(_legacy_columns(kind))} FROM {LEGACY} o "
            f"JOIN {tables.ALIASES} a ON a.old_id = o.id "
            f"WHERE a.kind = ? AND a.reason = ? "
            f"AND NOT EXISTS (SELECT 1 FROM {name} n WHERE n.id = a.new_id)",
            (kind, SPLIT),
        )
    return copied


# What a person or the registry decided about a record, rather than what it says.
# A row both releases changed during the deploy keeps the new table's.
_LIFECYCLE = frozenset(
    {
        "status",
        "status_reason",
        "confidence",
        "decided_by",
        "decided_at",
        "authority_tier",
        "decision_revision",
        "restored_at",
        "corpus_id",
        "policy_version",
    }
)


def _refresh_rows(db: Any) -> int:
    """Take a newer ``registry_objects`` row into its table (an older instance wrote it).

    A row only the older release changed since the copy is taken whole. If the
    new table's row changed after the copy too, the newer release has acted on
    it (an approval, a retirement, a revision): the older release's edit
    updates what the record says and leaves those decisions in place.
    """
    refreshed = 0
    for kind, name in tables.TABLES.items():
        cols = tables.columns(kind)
        stale = db.execute(
            f"SELECT a.old_id, CASE WHEN n.updated_at > a.created_at THEN 1 ELSE 0 END "
            f"FROM {LEGACY} o JOIN {tables.ALIASES} a ON a.old_id = o.id "
            f"JOIN {name} n ON n.id = a.new_id "
            "WHERE a.kind = ? AND a.reason = ? AND o.updated_at > n.updated_at",
            (kind, SPLIT),
        )
        for old, both in stale:
            row = db.execute(
                f"SELECT {', '.join(_legacy_columns(kind))} FROM {LEGACY} o "
                f"JOIN {tables.ALIASES} a ON a.old_id = o.id WHERE o.id = ?",
                (old,),
            )
            if not row:
                continue
            values = dict(zip(cols, row[0], strict=True))
            keep = [c for c in cols[1:] if not (int(both) and c in _LIFECYCLE)]
            sets = ", ".join(f"{c} = ?" for c in keep)
            db.execute(
                f"UPDATE {name} SET {sets} WHERE id = ?",
                [*(values[c] for c in keep), values["id"]],
            )
            refreshed += 1
    return refreshed


# ── step 3: references ───────────────────────────────────────────────────


def _fold_relationship(db: Any, gone: str, kept: str) -> None:
    """Move a duplicate link's evidence to the link that stays, then drop it."""
    db.execute(
        "UPDATE registry_relationship_evidence SET relationship_id = ? WHERE relationship_id = ?",
        (kept, gone),
    )
    db.execute("DELETE FROM registry_relationships WHERE id = ?", (gone,))


def _one_by_one(db: Any, name: str, column: str, key: tuple[str, ...]) -> dict[str, int]:
    """Move each row naming an old id, folding a duplicate into the row already there."""
    out = {"moved": 0, "folded": 0}
    extra = ", id" if name == "registry_relationships" else ""
    while True:
        rows = db.execute(
            f"SELECT {', '.join(key)}{extra} FROM {name} "
            f"WHERE {column} IN (SELECT old_id FROM {tables.ALIASES}) LIMIT {_BATCH}"
        )
        if not rows:
            return out
        for row in rows:
            current = dict(zip(key, row, strict=False))
            new = resolve(db, current[column])
            target = {**current, column: new}
            where = " AND ".join(f"{c} = ?" for c in key)
            if name == "registry_relationships" and target["source_id"] == target["target_id"]:
                # Two merged work items linked to each other: the link would name one
                # item twice. Its evidence stays, as history of the link.
                db.execute("DELETE FROM registry_relationships WHERE id = ?", (row[-1],))
                out["folded"] += 1
                continue
            dup = db.execute(
                f"SELECT {key[0]}{extra} FROM {name} WHERE {where}", [target[c] for c in key]
            )
            if dup:
                if name == "registry_relationships":
                    _fold_relationship(db, row[-1], dup[0][-1])
                else:
                    db.execute(f"DELETE FROM {name} WHERE {where}", [current[c] for c in key])
                out["folded"] += 1
                continue
            db.execute(
                f"UPDATE {name} SET {column} = ? WHERE {where}", [new, *[current[c] for c in key]]
            )
            out["moved"] += 1


def _bulk(db: Any, name: str, column: str, reasons: Iterable[str] | None = None) -> int:
    """Move every row naming an old id in one statement (no unique key can collide)."""
    reason_sql = ""
    params: list[str] = []
    if reasons is not None:
        reasons = list(reasons)
        reason_sql = f" AND a.reason IN ({_marks(len(reasons))})"
        params = reasons
    return db.execute_rowcount(
        f"UPDATE {name} SET {column} = (SELECT a.new_id FROM {tables.ALIASES} a "
        f"WHERE a.old_id = {name}.{column}) "
        f"WHERE {column} IN (SELECT a.old_id FROM {tables.ALIASES} a WHERE 1 = 1{reason_sql})",
        params,
    )


def rewrite_references(db: Any, *, fresh: bool = False) -> dict[str, int]:
    """Move every reference to an old id to the id it has now.

    With ``fresh`` (the migration's first pass, before anything wrote a new
    id) the one-to-one ``split`` aliases move in one statement per column: a
    one-to-one rename cannot make two rows equal. Everything else (merged
    work, a moved ticket, rows an older instance wrote later) moves row by
    row, folding a duplicate into the row already at the new id.
    """
    counts = {"moved": 0, "folded": 0}
    for name, column, key in REFERENCES:
        if not key:
            counts["moved"] += _bulk(db, name, column)
            continue
        if fresh:
            counts["moved"] += _bulk(db, name, column, (SPLIT,))
        done = _one_by_one(db, name, column, key)
        counts["moved"] += done["moved"]
        counts["folded"] += done["folded"]
    counts["folded"] += _merged_self_links(db)
    counts["pair_keys"] = _pair_keys(db)
    counts["links_renamed"] = _legacy_links(db)
    counts["comments"] = fill_comment_parents(db)
    return counts


def _merged_self_links(db: Any) -> int:
    """Drop links between two work items that became one; their evidence stays as history.

    A link's two ends can move in different passes (one row by row, the other in
    bulk), so this runs once both have.
    """
    return db.execute_rowcount(
        "DELETE FROM registry_relationships WHERE source_id = target_id AND source_id IN "
        f"(SELECT new_id FROM {tables.ALIASES} WHERE reason = ?)",
        (MERGED,),
    )


def _pair_keys(db: Any) -> int:
    """Recompute symmetric links' pair keys, which are built from the endpoint ids."""
    fixed = 0
    for rel_id, src, dst, type, key in db.execute(
        "SELECT id, source_id, target_id, type, pair_key FROM registry_relationships "
        "WHERE pair_key <> ''"
    ):
        want = pair_key(src, dst, type)
        if want != key:
            db.execute(
                "UPDATE registry_relationships SET pair_key = ? WHERE id = ?", (want, rel_id)
            )
            fixed += 1
    for ev_id, src, dst, type, key in db.execute(
        "SELECT id, source_object_id, target_object_id, relation_type, pair_key "
        "FROM registry_relationship_evidence WHERE pair_key <> ''"
    ):
        want = pair_key(src, dst, type)
        if want != key:
            db.execute(
                "UPDATE registry_relationship_evidence SET pair_key = ? WHERE id = ?", (want, ev_id)
            )
            fixed += 1
    return fixed


def _legacy_links(db: Any) -> int:
    """``addresses`` links become ``records``; their evidence keeps the type it was written as."""
    renamed = 0
    for old, new in LEGACY_LINK_TYPES.items():
        for rel_id, src, dst in db.execute(
            "SELECT id, source_id, target_id FROM registry_relationships WHERE type = ?", (old,)
        ):
            dup = db.execute(
                "SELECT id FROM registry_relationships "
                "WHERE source_id = ? AND target_id = ? AND type = ?",
                (src, dst, new),
            )
            if dup:
                _fold_relationship(db, rel_id, dup[0][0])
            else:
                db.execute("UPDATE registry_relationships SET type = ? WHERE id = ?", (new, rel_id))
            renamed += 1
    return renamed


def fill_comment_parents(db: Any) -> int:
    """Name the record each mirrored comment sits on, once that record is here."""
    filled = 0
    for name in tables.TABLES.values():
        filled += db.execute_rowcount(
            f"UPDATE registry_comments SET parent_id = (SELECT n.id FROM {name} n "
            "WHERE n.source_system = registry_comments.source_system "
            "AND n.source_id = registry_comments.parent_source_id) "
            f"WHERE parent_id = '' AND EXISTS (SELECT 1 FROM {name} n "
            "WHERE n.source_system = registry_comments.source_system "
            "AND n.source_id = registry_comments.parent_source_id)"
        )
    return filled


# ── entry points ─────────────────────────────────────────────────────────


def run(db: Any, *, now: float = 0.0, fresh: bool = False) -> dict[str, Any]:
    """Move whatever is still in ``registry_objects``; safe to repeat. Returns counts."""
    if not _legacy_exists(db):
        return {}
    counts: dict[str, Any] = _plan_ids(db, now)
    counts["copied"] = _copy_rows(db)
    counts["refreshed"] = _refresh_rows(db)
    counts.update(rewrite_references(db, fresh=fresh))
    return counts


# How long after the split the jobs keep looking for rows an older instance wrote.
CATCH_UP_SECONDS = 2 * 86400.0


def split_started(db: Any) -> float:
    """When the split first ran; nothing it writes later moves this.

    The ledger's time when it has one (callers may leave it 0); else the
    first alias the migration wrote. Aliases keep their time even when a
    later takeover changes their reason, so neither can be pushed back.
    """
    rows = db.execute("SELECT applied_at FROM registry_schema_migrations WHERE version = 16")
    if rows and rows[0][0]:
        return float(rows[0][0])
    first = db.execute(f"SELECT MIN(created_at) FROM {tables.ALIASES}")
    return float(first[0][0]) if first and first[0][0] else 0.0


def run_locked(db: Any, *, now: float) -> dict[str, Any]:
    """:func:`run` under the migration lock, for startup and the hourly jobs.

    Only in the first days after the split: an older instance still serving
    during the rolling deploy may write to ``registry_objects`` after the
    migration copied it. Later it returns ``{}`` without reading anything.
    """
    from mira.registry.migrations import ADVISORY_LOCK_KEY

    if not _legacy_exists(db):
        return {}
    started = split_started(db)
    if started and now - started > CATCH_UP_SECONDS:
        return {}
    with db.transaction():
        if db.server:
            db.execute("SELECT pg_advisory_xact_lock(?)", (ADVISORY_LOCK_KEY,))
        counts = run(db, now=now)
        if not started:
            # Nothing moved and no time recorded (an empty table): the window
            # starts at the first catch-up that succeeds. Written in its
            # transaction, so a failed pass leaves the window unstarted.
            db.execute(
                "UPDATE registry_schema_migrations SET applied_at = ? WHERE version = 16 "
                "AND applied_at = 0",
                (now,),
            )
        return counts


def unmoved(db: Any) -> list[dict]:
    """``registry_objects`` rows that have no table yet: work with no ticket key.

    They are left where they are for a person to decide on. Each comes with
    the links that still name it.
    """
    if not _legacy_exists(db):
        return []
    out = []
    for oid, kind, title, ticket, system, source_id, created in db.execute(
        f"SELECT o.id, o.kind, o.title, o.ticket, o.source_system, o.source_id, o.created_at "
        f"FROM {LEGACY} o WHERE NOT EXISTS "
        f"(SELECT 1 FROM {tables.ALIASES} a WHERE a.old_id = o.id) ORDER BY o.created_at, o.id"
    ):
        links = db.execute(
            "SELECT COUNT(*) FROM registry_relationships WHERE source_id = ? OR target_id = ?",
            (oid, oid),
        )
        out.append(
            {
                "id": oid,
                "kind": kind,
                "title": title,
                "ticket": ticket,
                "source_system": system,
                "source_id": source_id,
                "created_at": created,
                "links": int(links[0][0]) if links else 0,
            }
        )
    return out


def rekey_work(db: Any, old: str, new: str, *, now: float, reason: str = TICKET_MOVED) -> None:
    """Give work ``old`` the id ``new`` (its ticket moved); ``old`` keeps resolving.

    The caller holds the transaction. ``new`` must be free.
    """
    cols = tables.columns("work")
    rows = db.execute(f"SELECT {', '.join(cols[1:])} FROM registry_work WHERE id = ?", (old,))
    if not rows:
        return
    # Delete first: the row keeps its source key, which is unique.
    db.execute("DELETE FROM registry_work WHERE id = ?", (old,))
    db.execute(
        f"INSERT INTO registry_work ({', '.join(cols)}) VALUES ({_marks(len(cols))})",
        (new, *rows[0]),
    )
    # Anything that already pointed at ``old`` through an alias follows it.
    db.execute(f"UPDATE {tables.ALIASES} SET new_id = ? WHERE new_id = ?", (new, old))
    db.execute(f"DELETE FROM {tables.ALIASES} WHERE old_id = ?", (new,))
    _add_aliases(db, [(old, new, "work", reason)], now)
    rewrite_references(db)


def summary(counts: dict[str, Any]) -> str:
    return json.dumps(counts, sort_keys=True, default=str)
