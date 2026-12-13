"""Move registry records out of ``registry_objects`` into one table per kind.

Migration 016 only creates the tables, so startup never waits on the data.
:func:`run_locked` fills them from the registry jobs, after startup and then
hourly, in short committed batches, outside the migration lock and by one
instance at a time. Every batch is safe to repeat, so a pass that stops
anywhere resumes where it stopped. For two days after the first complete
pass the hourly job also moves records an older instance wrote during the
rolling deploy.

Until a record is copied, :func:`move_one` moves it the moment something
reads or writes it by id (its ``reg_`` id, its new id or its ticket), with its
references in indexed tables, so a write always lands in the record's table.
A read-only connection reads it through :func:`legacy_view`. Lists show what
is copied so far.

1. Each ``registry_objects`` row gets its new id, recorded in
   ``registry_id_aliases``: ``dec_`` / ``cpt_`` / ``evd_`` / ``doc_`` with the
   same 12 hex digits for decisions (rules, constraints and requirements are
   decisions), concepts, evidence and documents, and the lower-case ticket key
   for work. Work items that share a ticket become one: the copy mirrored from
   Linear wins, else the oldest. A work item with no ticket is not moved. It
   stays in ``registry_objects`` and :func:`unmoved` lists it for a person to
   decide on.
2. Each row is copied into its table under its new id, in the same batch.
   ``registry_objects`` is left exactly as it was. A row whose source item the
   newer release already imported joins that record instead.
3. Every table that names a record moves to the new ids, a page of its
   primary key at a time (so no index on the column is needed): relationships,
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
import time
from collections.abc import Iterable, Iterator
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


def _plan_rows(db: Any, rows: list[tuple], now: float) -> dict[str, int]:
    """Give the legacy rows ``(id, kind, ticket, source_system, source_id, created_at)`` their ids.

    A row whose source item the newer release already imported into its table
    (between the deploy and this copy) joins that record instead of being
    copied a second time.
    """
    counts = {"aliased": 0, "merged_duplicates": 0, "no_ticket": 0, "unknown_kind": 0}
    aliases: list[tuple[str, str, str, str]] = []
    work: dict[str, list[tuple]] = {}
    by_kind: dict[str, list[tuple]] = {}
    for oid, kind, ticket, system, source_id, created in rows:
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
        by_kind.setdefault(kind, []).append((oid, system, source_id))
    for kind, items in by_kind.items():
        held = _held_sources(db, kind, [(s, i) for _, s, i in items if s])
        for oid, system, source_id in items:
            if system and (system, source_id) in held:
                aliases.append((oid, held[(system, source_id)], kind, MERGED))
                counts["merged_duplicates"] += 1
            else:
                aliases.append((oid, new_record_id(oid, kind), kind, SPLIT))
    for key, group in work.items():
        existing = db.execute(
            "SELECT id, ticket, source_system, created_at FROM registry_work WHERE id = ?", (key,)
        )
        if existing:
            # Already moved (an earlier page, or written since): these join it. If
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
                counts["merged_duplicates"] += 1  # the work it displaced
            for row in group:
                won = row[0] == keep[0]
                aliases.append((row[0], key, "work", SPLIT if won else MERGED))
                counts["merged_duplicates"] += 0 if won else 1
            continue
        keep = _work_winner(group)
        aliases.append((keep[0], key, "work", SPLIT))
        for row in group:
            if row[0] != keep[0]:
                aliases.append((row[0], key, "work", MERGED))
                counts["merged_duplicates"] += 1
    counts["aliased"] = _add_aliases(db, aliases, now)
    return counts


def _held_sources(db: Any, kind: str, keys: list[tuple[str, str]]) -> dict[tuple[str, str], str]:
    """Which of these source items ``kind``'s table already holds, by id."""
    by_system: dict[str, list[str]] = {}
    for system, source_id in keys:
        by_system.setdefault(system, []).append(source_id)
    held: dict[tuple[str, str], str] = {}
    for system, ids in by_system.items():
        # An equality on source_system (never '') so the partial source index is used.
        for oid, source_id in db.execute(
            f"SELECT id, source_id FROM {tables.table(kind)} WHERE source_system = ? "
            f"AND source_system <> '' AND source_id IN ({_marks(len(ids))})",
            (system, *ids),
        ):
            held[(system, source_id)] = oid
    return held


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
    return [
        "a.new_id" if c == "id" else "''" if c in tables.WORDING_COLUMNS else f"o.{c}"
        for c in tables.columns(kind)
    ]


def _copy_rows(db: Any, ids: list[str]) -> int:
    """Copy the legacy rows ``ids`` that have a ``split`` alias into their tables, once."""
    copied = 0
    for kind, name in tables.TABLES.items():
        cols = tables.columns(kind)
        copied += db.execute_rowcount(
            f"INSERT INTO {name} ({', '.join(cols)}) "
            f"SELECT {', '.join(_legacy_columns(kind))} FROM {LEGACY} o "
            f"JOIN {tables.ALIASES} a ON a.old_id = o.id "
            f"WHERE o.id IN ({_marks(len(ids))}) AND a.kind = ? AND a.reason = ? "
            f"AND NOT EXISTS (SELECT 1 FROM {name} n WHERE n.id = a.new_id)",
            (*ids, kind, SPLIT),
        )
    return copied


_PAGE_COLUMNS = "o.id, o.kind, o.ticket, o.source_system, o.source_id, o.created_at"


def _records_page(
    db: Any, after: str, now: float, limit: int, *, by_row: bool
) -> tuple[str | None, dict]:
    """Ids, rows and indexed references for the next ``limit`` unmoved legacy rows.

    The rows and the references to them in indexed tables commit together, so
    a copied record is never listed without its links. ``by_row`` rewrites
    those references one at a time, folding duplicates (after a set-based try
    collided).
    """
    # The next ids by key, then the moved ones dropped by key: an anti-join here
    # would read the alias table from its start on every page.
    rows = db.execute(
        f"SELECT {_PAGE_COLUMNS} FROM {LEGACY} o WHERE o.id > ? ORDER BY o.id LIMIT {limit}",
        (after,),
    )
    if not rows:
        return None, {}
    moved = _aliased(db, [r[0] for r in rows])
    todo = [tuple(r) for r in rows if r[0] not in moved]
    counts: dict[str, int] = {"aliased": 0, "copied": 0}
    if todo:
        ids = [r[0] for r in todo]
        counts = _plan_rows(db, todo, now)
        counts["copied"] = _copy_rows(db, ids)
        counts["references"] = _rewrite_ids(db, ids, indexed_only=True, by_row=by_row)["moved"]
        current = _alias_map(db, ids)
        _after_ids(db, sorted(set(current.values())), by_row=by_row, evidence=False)
    return rows[-1][0], counts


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


def _stale_rows(db: Any) -> list[tuple[str, str]]:
    """``(kind, old_id)`` for copied rows an older instance changed since (a first look)."""
    out = []
    for kind, name in tables.TABLES.items():
        out += [
            (kind, old)
            for (old,) in db.execute(
                f"SELECT a.old_id FROM {LEGACY} o JOIN {tables.ALIASES} a ON a.old_id = o.id "
                f"JOIN {name} n ON n.id = a.new_id "
                "WHERE a.kind = ? AND a.reason = ? AND o.updated_at > n.updated_at",
                (kind, SPLIT),
            )
        ]
    return out


def _refresh_row(db: Any, kind: str, old: str) -> int:
    """Take a newer ``registry_objects`` row into its table (an older instance wrote it).

    A row only the older release changed since the copy is taken whole. If the
    new table's row changed after the copy too, the newer release has acted on
    it (an approval, a retirement, a revision): the older release's edit
    updates what the record says and leaves those decisions in place.

    Both are decided in the caller's transaction from a fresh read, and the
    update applies only if the new row is still the one read: a decision made
    in between makes it a no-op, and the next pass looks again.
    """
    cols = tables.columns(kind)
    name = tables.table(kind)
    row = db.execute(
        f"SELECT {', '.join(_legacy_columns(kind))}, o.updated_at, n.updated_at, a.created_at "
        f"FROM {LEGACY} o JOIN {tables.ALIASES} a ON a.old_id = o.id "
        f"JOIN {name} n ON n.id = a.new_id WHERE o.id = ? AND a.reason = ?",
        (old, SPLIT),
    )
    if not row:
        return 0
    *legacy, legacy_at, new_at, copied_at = row[0]
    if not float(legacy_at or 0) > float(new_at or 0):
        return 0
    both = float(new_at or 0) > float(copied_at or 0)
    values = dict(zip(cols, legacy, strict=True))
    # The older release's edit changed what the record says, so its wording is
    # classified again (an empty wording_source); its plain text stays until rewritten.
    keep = [
        c
        for c in cols[1:]
        if not (both and c in _LIFECYCLE) and c not in ("plain_title", "plain_summary")
    ]
    sets = ", ".join(f"{c} = ?" for c in keep)
    return db.execute_rowcount(
        f"UPDATE {name} SET {sets} WHERE id = ? AND updated_at = ?",
        [*(values[c] for c in keep), values["id"], new_at],
    )


# ── step 3: references ───────────────────────────────────────────────────

# Each referencing table's primary key: the reference pass walks it in pages,
# so it needs no index on the columns it rewrites.
PRIMARY_KEYS: dict[str, tuple[str, ...]] = {
    "registry_relationships": ("id",),
    "registry_anchors": ("object_id", "repo", "path", "qualified_name"),
    "registry_conflict_answers": ("object_id", "session"),
    "registry_conflict_prompts": ("id",),
    "registry_decision_evidence": ("id",),
    "registry_attributions": ("attribution_id",),
    "registry_decision_versions": ("object_id", "revision"),
    "registry_relationship_evidence": ("id",),
    "registry_anchor_evidence": ("id",),
    "registry_owner_corrections": ("id",),
    "registry_pair_comparisons": (
        "access_key",
        "first_id",
        "first_revision",
        "second_id",
        "second_revision",
    ),
    "registry_agent_rule_identities": ("identity_id",),
    "registry_agent_rule_versions": ("object_id", "version"),
    "registry_learned_rule_weights": ("object_id",),
    "registry_comments": ("id",),
}

# Reference columns with an index leading on them: one record's references
# there are found without a scan, so a record moved on demand takes them along.
_INDEXED = frozenset(
    {
        ("registry_relationships", "source_id"),
        ("registry_relationships", "target_id"),
        ("registry_anchors", "object_id"),
        ("registry_conflict_answers", "object_id"),
        ("registry_decision_evidence", "object_id"),
        ("registry_attributions", "object_id"),
        ("registry_decision_versions", "object_id"),
        ("registry_anchor_evidence", "object_id"),
        ("registry_owner_corrections", "new_id"),
        ("registry_agent_rule_versions", "object_id"),
        ("registry_learned_rule_weights", "object_id"),
        ("registry_comments", "parent_id"),
    }
)


def _columns_of(name: str) -> list[tuple[str, tuple[str, ...]]]:
    return [(column, key) for table, column, key in REFERENCES if table == name]


def _fold_relationship(db: Any, gone: str, kept: str) -> None:
    """Move a duplicate link's evidence to the link that stays, then drop it."""
    db.execute(
        "UPDATE registry_relationship_evidence SET relationship_id = ? WHERE relationship_id = ?",
        (kept, gone),
    )
    db.execute("DELETE FROM registry_relationships WHERE id = ?", (gone,))


def _ref_columns(name: str) -> list[str]:
    return [column for table, column, _ in REFERENCES if table == name]


def _unique_key(name: str) -> tuple[str, ...]:
    """The unique key a rewrite of ``name`` can collide on (empty when none)."""
    return next((key for table, _, key in REFERENCES if table == name and key), ())


def _alias_map(db: Any, values: Iterable[str]) -> dict[str, str]:
    """``{old_id: current id}`` for those of ``values`` that are old ids."""
    wanted = sorted({v for v in values if v})
    out: dict[str, str] = {}
    for start in range(0, len(wanted), _BATCH):
        chunk = wanted[start : start + _BATCH]
        out.update(
            db.execute(
                f"SELECT old_id, new_id FROM {tables.ALIASES} "
                f"WHERE old_id IN ({_marks(len(chunk))})",
                chunk,
            )
        )
    return out


def _named(name: str, columns: list[str], *, reason: str = "") -> str:
    """SQL true when any of ``columns`` holds an old id.

    ``reason`` is ``"split"`` for one-to-one aliases only, ``"other"`` for any
    other (merged or re-keyed), and empty for any alias.

    A correlated ``EXISTS`` is one primary-key lookup per value. ``IN (SELECT
    ...)`` is not: once the aliases outgrow Postgres's ``work_mem`` it scans
    them all for every row, so each batch got slower as the copy went on.
    """
    only = {"": "", "split": f" AND a.reason = '{SPLIT}'", "other": f" AND a.reason <> '{SPLIT}'"}[
        reason
    ]
    return " OR ".join(
        f"EXISTS (SELECT 1 FROM {tables.ALIASES} a WHERE a.old_id = {name}.{c}{only})"
        for c in columns
    )


def _set_based(db: Any, name: str, scope: str, params: list) -> int:
    """Rewrite the rows in ``scope`` through one-to-one (``split``) aliases, in one statement.

    One-to-one renames cannot make two of these rows equal, so this collides
    only with a row the newer release already wrote at a new id; the caller
    then redoes the page row by row. Merged and re-keyed ids (many to one) are
    left for :func:`_by_row`, which folds duplicates.

    One statement for all columns: ``scope`` is read once, so rewriting a
    column that is part of the page's key cannot drop the row from the page
    before its other columns are rewritten.
    """
    columns = _ref_columns(name)
    sets = ", ".join(
        f"{c} = COALESCE((SELECT a.new_id FROM {tables.ALIASES} a "
        f"WHERE a.old_id = {name}.{c} AND a.reason = '{SPLIT}'), {c})"
        for c in columns
    )
    # A row that also names a merged or re-keyed id is left whole for
    # _by_row: rewriting only its one-to-one column here could take it out of
    # ``scope`` before its other column is rewritten.
    return db.execute_rowcount(
        f"UPDATE {name} SET {sets} WHERE ({scope}) "
        f"AND ({_named(name, columns, reason='split')}) "
        f"AND NOT ({_named(name, columns, reason='other')})",
        params,
    )


def _by_row(db: Any, name: str, scope: str, params: list) -> dict[str, int]:
    """Rewrite the rows in ``scope`` one at a time, folding a row that would duplicate another.

    The rows are read once up front and then addressed by primary key, so a
    rewrite that changes a key column cannot hide a row from the rest. Each
    row is first claimed with an update that matches only while it still holds
    the values read (which also locks it on a server), so a row another writer
    changed meanwhile, for example by re-keying a ticket, is left as it wrote it.
    """
    out = {"moved": 0, "folded": 0}
    columns = _ref_columns(name)
    key = _unique_key(name)
    pk = PRIMARY_KEYS[name]
    read = list(dict.fromkeys([*pk, *columns, *key]))
    rows = [
        dict(zip(read, row, strict=True))
        for row in db.execute(
            f"SELECT {', '.join(read)} FROM {name} WHERE ({scope}) AND ({_named(name, columns)})",
            params,
        )
    ]
    current = _alias_map(db, (row[c] for row in rows for c in columns))
    at_pk = " AND ".join(f"{c} = ?" for c in pk)
    for row in rows:
        changed = {c: current[row[c]] for c in columns if row[c] in current}
        if not changed:
            continue
        where = [row[c] for c in pk]
        if not _claim(db, name, pk, row, [c for c in read if c not in pk]):
            continue
        target = {**row, **changed}
        if name == "registry_relationships" and target["source_id"] == target["target_id"]:
            # Two merged work items linked to each other: the link would name one
            # item twice. Its evidence stays, as history of the link.
            db.execute(f"DELETE FROM {name} WHERE {at_pk}", where)
            out["folded"] += 1
            continue
        if key and any(c in changed for c in key):
            dup = db.execute(
                f"SELECT {', '.join(pk)} FROM {name} WHERE "
                + " AND ".join(f"{c} = ?" for c in key),
                [target[c] for c in key],
            )
            dup = [d for d in dup if list(d) != where]
            if dup:
                if name == "registry_relationships":
                    _fold_relationship(db, row["id"], dup[0][0])
                else:
                    db.execute(f"DELETE FROM {name} WHERE {at_pk}", where)
                out["folded"] += 1
                continue
        sets = ", ".join(f"{c} = ?" for c in changed)
        db.execute(f"UPDATE {name} SET {sets} WHERE {at_pk}", [*changed.values(), *where])
        out["moved"] += 1
    return out


def _claim(db: Any, name: str, pk: tuple[str, ...], row: dict, seen: list[str]) -> bool:
    """Lock ``row`` by primary key if it still holds the values read for ``seen``."""
    parts = [f"{c} = ?" for c in pk]
    values = [row[c] for c in pk]
    for c in seen:
        if row[c] is None:
            parts.append(f"{c} IS NULL")
        else:
            parts.append(f"{c} = ?")
            values.append(row[c])
    return (
        db.execute_rowcount(
            f"UPDATE {name} SET {pk[0]} = {pk[0]} WHERE {' AND '.join(parts)}", values
        )
        == 1
    )


def _rewrite(db: Any, name: str, scope: str, params: list, *, by_row: bool) -> dict[str, int]:
    """Rewrite ``name``'s references in ``scope``, then what is built from them."""
    out = {"moved": 0, "folded": 0, "pair_keys": 0, "links_renamed": 0, "comments": 0}
    if not by_row:
        out["moved"] = _set_based(db, name, scope, params)
    # What one-to-one renames left: merged and re-keyed ids, one row at a time.
    done = _by_row(db, name, scope, params)
    out["moved"] += done["moved"]
    out["folded"] = done["folded"]
    if name == "registry_relationships":
        out["links_renamed"] = _legacy_links(db, scope, params, by_row=by_row)
        out["pair_keys"] = _pair_keys(db, name, scope, params)
    elif name == "registry_relationship_evidence":
        out["pair_keys"] = _pair_keys(db, name, scope, params)
    elif name == "registry_comments":
        out["comments"] = fill_comment_parents(db, scope, params)
    return out


def _range(pk: tuple[str, ...], lo: tuple | None, hi: tuple | None) -> tuple[str, list]:
    """SQL for the primary keys after ``lo`` up to and including ``hi``."""
    cols = pk[0] if len(pk) == 1 else f"({', '.join(pk)})"
    marks = "?" if len(pk) == 1 else f"({_marks(len(pk))})"
    parts, params = ["1 = 1"], []
    if lo is not None:
        parts.append(f"{cols} > {marks}")
        params += list(lo)
    if hi is not None:
        parts.append(f"{cols} <= {marks}")
        params += list(hi)
    return " AND ".join(parts), params


def _next_bound(
    db: Any, name: str, pk: tuple[str, ...], lo: tuple | None, limit: int, hi: tuple | None = None
):
    """The primary key ``limit`` rows after ``lo`` (up to ``hi``), or None when fewer remain."""
    after, params = _range(pk, lo, hi)
    order = ", ".join(pk)
    rows = db.execute(
        f"SELECT {order} FROM {name} WHERE {after} ORDER BY {order} LIMIT 1 OFFSET {limit - 1}",
        params,
    )
    return tuple(rows[0]) if rows else None


def _pending(db: Any, name: str) -> bool:
    """Whether ``name`` still has a row naming an old id (or an ``addresses`` link).

    Checked on every pass, not only when aliases were added: an older instance
    may write a reference to an already-moved record during the deploy.
    """
    for column in _ref_columns(name):
        if db.execute(
            f"SELECT 1 FROM {name} WHERE {column} IN "
            f"(SELECT a.old_id FROM {tables.ALIASES} a) LIMIT 1"
        ):
            return True
    if name == "registry_relationships":
        olds = list(LEGACY_LINK_TYPES)
        return bool(
            db.execute(f"SELECT 1 FROM {name} WHERE type IN ({_marks(len(olds))}) LIMIT 1", olds)
        )
    return False


def _reference_pages(db: Any, name: str, limit: int) -> Iterator[tuple[float, dict]]:
    """Rewrite ``name``'s references one committed page of primary keys at a time.

    A page is one statement. If moving a page would duplicate a row already at
    the new id, the page is split into smaller committed pages, down to single
    rows done one by one, folding the duplicate in (relationship evidence moves
    to the link that stays). No transaction grows past a page.
    """
    pk = PRIMARY_KEYS[name]
    lo: tuple | None = None
    while True:
        hi = _next_bound(db, name, pk, lo, limit)
        yield from _rewrite_range(db, name, pk, lo, hi, limit)
        if hi is None:
            return
        lo = hi


# A page that collides is split into this many smaller pages.
_SPLIT_FACTOR = 10


def _rewrite_range(
    db: Any, name: str, pk: tuple[str, ...], lo: tuple | None, hi: tuple | None, limit: int
) -> Iterator[tuple[float, dict]]:
    from mira.registry.db import is_unique_violation

    started = time.monotonic()
    scope, params = _range(pk, lo, hi)
    try:
        with db.transaction():
            counts = _rewrite(db, name, scope, params, by_row=limit <= 1)
    except Exception as exc:
        if limit <= 1 or not is_unique_violation(exc):
            raise
    else:
        yield time.monotonic() - started, counts
        return
    smaller = max(limit // _SPLIT_FACTOR, 1)
    sub = lo
    while True:
        bound = _next_bound(db, name, pk, sub, smaller, hi)
        if bound is None:
            bound = hi
        yield from _rewrite_range(db, name, pk, sub, bound, smaller)
        if bound is hi:
            return
        sub = bound


def _rewrite_ids(db: Any, ids: list[str], *, indexed_only: bool, by_row: bool) -> dict[str, int]:
    """Rewrite the references to these old ids now, in the caller's transaction.

    With ``indexed_only`` only tables whose columns are indexed are read, so it
    costs a lookup per column, not a scan; the background pass does the rest.
    """
    out = {"moved": 0, "folded": 0}
    if not ids:
        return out
    marks = _marks(len(ids))
    for name in PRIMARY_KEYS:
        columns = [c for c in _ref_columns(name) if not indexed_only or (name, c) in _INDEXED]
        if not columns:
            continue
        scope = " OR ".join(f"{c} IN ({marks})" for c in columns)
        params = [i for _ in columns for i in ids]
        if not by_row:
            out["moved"] += _set_based(db, name, scope, params)
        done = _by_row(db, name, scope, params)
        out["moved"] += done["moved"]
        out["folded"] += done["folded"]
    return out


def _after_ids(db: Any, new_ids: list[str], *, by_row: bool, evidence: bool) -> None:
    """What is built from moved records' references: link names, pair keys, comments.

    ``evidence`` also recomputes relationship evidence pair keys, which means
    scanning that table (its endpoint columns have no index).
    """
    if not new_ids:
        return
    marks = _marks(len(new_ids))
    both = [*new_ids, *new_ids]
    links = f"(source_id IN ({marks}) OR target_id IN ({marks}))"
    _legacy_links(db, links, both, by_row=by_row)
    _pair_keys(db, "registry_relationships", links, both)
    if evidence:
        _pair_keys(
            db,
            "registry_relationship_evidence",
            f"(source_object_id IN ({marks}) OR target_object_id IN ({marks}))",
            both,
        )
    # Only the comments these records' sources carry.
    sources: dict[str, list[str]] = {}
    for name in tables.TABLES.values():
        for system, source_id in db.execute(
            f"SELECT source_system, source_id FROM {name} WHERE id IN ({marks}) "
            "AND source_system <> ''",
            new_ids,
        ):
            sources.setdefault(system, []).append(source_id)
    for system, source_ids in sources.items():
        fill_comment_parents(
            db,
            f"source_system = ? AND parent_source_id IN ({_marks(len(source_ids))})",
            [system, *source_ids],
        )


def _merged_self_links(db: Any) -> int:
    """Drop links between two work items that became one; their evidence stays as history.

    A link's two ends can move in different pages, so this runs once both have.
    """
    return db.execute_rowcount(
        "DELETE FROM registry_relationships WHERE source_id = target_id AND source_id IN "
        f"(SELECT new_id FROM {tables.ALIASES} WHERE reason = ?)",
        (MERGED,),
    )


def _pair_keys(db: Any, name: str, scope: str, params: list) -> int:
    """Recompute symmetric links' pair keys, which are built from the endpoint ids."""
    src, dst, kind = (
        ("source_id", "target_id", "type")
        if name == "registry_relationships"
        else ("source_object_id", "target_object_id", "relation_type")
    )
    fixed = 0
    for row_id, a, b, type, key in db.execute(
        f"SELECT id, {src}, {dst}, {kind}, pair_key FROM {name} WHERE {scope} AND pair_key <> ''",
        params,
    ):
        want = pair_key(a, b, type)
        if want != key:
            db.execute(f"UPDATE {name} SET pair_key = ? WHERE id = ?", (want, row_id))
            fixed += 1
    return fixed


def _legacy_links(db: Any, scope: str, params: list, *, by_row: bool) -> int:
    """``addresses`` links become ``records``; their evidence keeps the type it was written as."""
    renamed = 0
    for old, new in LEGACY_LINK_TYPES.items():
        if not by_row:
            # Raises on a duplicate; the page is then done again row by row.
            renamed += db.execute_rowcount(
                f"UPDATE registry_relationships SET type = ? WHERE {scope} AND type = ?",
                [new, *params, old],
            )
            continue
        for rel_id, src, dst in db.execute(
            f"SELECT id, source_id, target_id FROM registry_relationships "
            f"WHERE {scope} AND type = ?",
            [*params, old],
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


def fill_comment_parents(db: Any, scope: str | None = None, params: list | None = None) -> int:
    """Name the record each mirrored comment sits on, once that record is here.

    With ``scope`` (a condition on ``registry_comments``) only those comments
    are filled, and the work is driven from them: they are read by the caller's
    indexed condition, their parents looked up by source, and each updated by
    id. One statement per table would leave the join order to the planner,
    which, with statistics taken while the new tables were still empty, walks
    the whole comment index instead.
    """
    if scope is not None:
        return _fill_scoped(db, scope, list(params or []))
    filled = 0
    for name in tables.TABLES.values():
        # ``n.source_system <> ''`` lets the lookup use the partial source index.
        filled += db.execute_rowcount(
            f"UPDATE registry_comments SET parent_id = (SELECT n.id FROM {name} n "
            "WHERE n.source_system = registry_comments.source_system "
            "AND n.source_id = registry_comments.parent_source_id AND n.source_system <> '') "
            "WHERE parent_id = '' AND source_system <> '' "
            f"AND EXISTS (SELECT 1 FROM {name} n "
            "WHERE n.source_system = registry_comments.source_system "
            "AND n.source_id = registry_comments.parent_source_id AND n.source_system <> '')",
        )
    return filled


_CHUNK = 500


def _fill_scoped(db: Any, scope: str, params: list) -> int:
    """Attach the waiting comments in ``scope``, in one transaction.

    The parent rows found are locked until the comments are written. A ticket
    re-key deletes its work row before rewriting comments, so the two run one
    after the other: either the re-key waits and then rewrites the comment
    attached here, or it went first and the comment finds the current row (or,
    on Postgres, waits for a later pass). SQLite write transactions are
    already serialized.
    """
    lock = " FOR UPDATE" if db.server else ""
    with db.transaction():
        waiting: dict[tuple[str, str], list[str]] = {}
        for comment_id, system, parent in db.execute(
            "SELECT id, source_system, parent_source_id FROM registry_comments "
            f"WHERE ({scope}) AND parent_id = '' AND source_system <> ''",
            params,
        ):
            waiting.setdefault((system, parent), []).append(comment_id)
        systems: dict[str, list[str]] = {}
        for system, parent in waiting:
            systems.setdefault(system, []).append(parent)
        found: dict[tuple[str, str], str] = {}
        # Tables in the order the full fill tries them, so both pick the same parent.
        for name in tables.TABLES.values():
            for system, parents in systems.items():
                todo = [p for p in parents if (system, p) not in found]
                for at in range(0, len(todo), _CHUNK):
                    chunk = todo[at : at + _CHUNK]
                    for source_id, new_id in db.execute(
                        f"SELECT source_id, id FROM {name} WHERE source_system = ? "
                        f"AND source_system <> '' AND source_id IN ({_marks(len(chunk))})"
                        f"{lock}",
                        [system, *chunk],
                    ):
                        found.setdefault((system, source_id), new_id)
        filled = 0
        for key, parent_id in found.items():
            ids = waiting[key]
            for at in range(0, len(ids), _CHUNK):
                chunk = ids[at : at + _CHUNK]
                filled += db.execute_rowcount(
                    f"UPDATE registry_comments SET parent_id = ? "
                    f"WHERE id IN ({_marks(len(chunk))}) AND parent_id = ''",
                    [parent_id, *chunk],
                )
    return filled


# ── state ────────────────────────────────────────────────────────────────

STATE = "registry_split_state"
# Set once the first complete pass commits; the catch-up window runs from it.
COMPLETED = "completed_at"


def _state(db: Any, name: str) -> float:
    rows = db.execute(f"SELECT value FROM {STATE} WHERE name = ?", (name,))
    return float(rows[0][0]) if rows else 0.0


def _set_state(db: Any, name: str, value: float, *, only_unset: bool = False) -> None:
    with db.transaction():
        if db.execute(f"SELECT 1 FROM {STATE} WHERE name = ?", (name,)):
            if not only_unset:
                db.execute(f"UPDATE {STATE} SET value = ? WHERE name = ?", (value, name))
        else:
            db.execute(f"INSERT INTO {STATE} (name, value) VALUES (?, ?)", (name, value))


def catching_up(db: Any) -> bool:
    """Whether old releases may still write ``registry_objects``: before the first complete
    pass, and for :data:`CATCH_UP_SECONDS` after it."""
    if not _legacy_exists(db):
        return False
    started = split_started(db)
    return not started or time.time() - started <= CATCH_UP_SECONDS


def split_started(db: Any) -> float:
    """When the first complete copy committed (0 before): the catch-up window's start."""
    return _state(db, COMPLETED)


# ── entry points ─────────────────────────────────────────────────────────

# Rows per committed batch.
BATCH = 1000
# Records per committed batch. Each carries its references in indexed tables
# (about twenty rows per record on a busy registry), and keeping it to about
# two thousand row updates keeps each batch, and the row locks it holds, short.
RECORD_BATCH = 100


def run_batches(
    db: Any, *, now: float, batch: int = BATCH
) -> Iterator[tuple[str, float, dict[str, int]]]:
    """Move whatever is still in ``registry_objects``, one short committed batch at a time.

    Yields ``(step, seconds, counts)`` after each batch commits. Every batch is
    safe to repeat, so a pass that stops anywhere resumes on the next run. No
    batch takes the migration lock: instances keep starting and serving
    throughout.
    """
    from mira.registry.db import is_unique_violation

    if not _legacy_exists(db):
        return
    pass_started = time.monotonic()
    after = ""
    while True:
        started = time.monotonic()
        for attempt in range(3):
            try:
                with db.transaction():
                    # Set-based first; if that collides (a merged duplicate, or a
                    # record moved on demand at the same moment) row by row.
                    last, counts = _records_page(
                        db, after, now, min(batch, RECORD_BATCH), by_row=attempt > 0
                    )
                break
            except Exception as exc:
                if attempt == 2 or not is_unique_violation(exc):
                    raise
        if last is None:
            break
        yield "records", time.monotonic() - started, counts
        after = last

    stale = _stale_rows(db)
    for start in range(0, len(stale), batch):
        started = time.monotonic()
        with db.transaction():
            done = sum(_refresh_row(db, *row) for row in stale[start : start + batch])
        yield "refresh", time.monotonic() - started, {"refreshed": done}

    for name in PRIMARY_KEYS:
        if _pending(db, name):
            for seconds, counts in _reference_pages(db, name, batch):
                yield f"references:{name}", seconds, counts
    # Comments an older instance mirrored after their record moved.
    yield from _late_comments(db, batch)
    started = time.monotonic()
    with db.transaction():
        folded = _merged_self_links(db)
    yield "finish", time.monotonic() - started, {"folded": folded}
    _set_state(db, COMPLETED, now + (time.monotonic() - pass_started), only_unset=True)


def _late_comments(db: Any, batch: int) -> Iterator[tuple[str, float, dict]]:
    """Attach comments still waiting for a parent, one committed page of comment ids at a time."""
    after = ""
    while True:
        started = time.monotonic()
        with db.transaction():
            ids = [
                r[0]
                for r in db.execute(
                    "SELECT id FROM registry_comments WHERE parent_id = '' "
                    "AND source_system <> '' AND id > ? ORDER BY id LIMIT ?",
                    (after, batch),
                )
            ]
            if not ids:
                return
            filled = fill_comment_parents(db, f"id IN ({_marks(len(ids))})", ids)
        yield "comments", time.monotonic() - started, {"comments": filled}
        after = ids[-1]


def run(db: Any, *, now: float = 0.0, batch: int = BATCH) -> dict[str, Any]:
    """:func:`run_batches` to the end. Returns the summed counts per step."""
    totals: dict[str, Any] = {}
    for step, _, counts in run_batches(db, now=now, batch=batch):
        name = step.split(":", 1)[0]
        into = totals.setdefault(name, {})
        for key, value in counts.items():
            into[key] = into.get(key, 0) + value
    return totals


# How long after the first complete copy the jobs keep looking for rows an
# older instance wrote during the rolling deploy.
CATCH_UP_SECONDS = 2 * 86400.0
# Session lock (not the migration lock) so one instance copies at a time.
COPY_LOCK_KEY = 0x4B52_5350


def run_locked(db: Any, *, now: float) -> dict[str, Any]:
    """:func:`run` from the startup and hourly jobs, by one instance at a time.

    It never waits: if another instance holds the copy lock this run is
    skipped. It runs until a pass completes, then for two more days, since an
    older instance still serving during the rolling deploy may write to
    ``registry_objects`` after its rows were copied. Later it reads nothing.
    """
    if not _legacy_exists(db):
        return {}
    started = split_started(db)
    if started and now - started > CATCH_UP_SECONDS:
        return {}
    with db.import_lock(COPY_LOCK_KEY) as locked:
        if not locked:
            return {"skipped": "another instance is copying"}
        return run(db, now=now)


def _legacy_ids_for(db: Any, object_id: str) -> list[str]:
    """The unmoved legacy rows an id may name: itself, its ``reg_`` twin, or its ticket's work."""
    kind = tables.kind_of_id(object_id)
    if object_id.startswith(tables.LEGACY_PREFIX):
        ids = [object_id]
    elif kind in tables.PREFIXES:
        ids = [tables.LEGACY_PREFIX + object_id[len(tables.PREFIXES[kind]) :]]
    elif kind == "work" and catching_up(db):
        # While old releases may still write, work may wait under its ticket.
        ids = [
            r[0]
            for r in db.execute(
                f"SELECT id FROM {LEGACY} WHERE kind = 'work' AND LOWER(ticket) = ?",
                (tables.work_key(object_id),),
            )
        ]
    else:
        return []
    if not ids:
        return []
    rows = db.execute(
        f"SELECT o.id, o.kind, o.ticket FROM {LEGACY} o WHERE o.id IN ({_marks(len(ids))}) "
        f"AND NOT EXISTS (SELECT 1 FROM {tables.ALIASES} a WHERE a.old_id = o.id)",
        ids,
    )
    out = [r[0] for r in rows]
    # A work item moves with its ticket's other copies, so the right one wins.
    for _, legacy, ticket in rows:
        key = tables.work_key(ticket)
        if legacy == "work" and key:
            out += [
                r[0]
                for r in db.execute(
                    f"SELECT o.id FROM {LEGACY} o WHERE o.kind = 'work' AND LOWER(o.ticket) = ? "
                    f"AND NOT EXISTS (SELECT 1 FROM {tables.ALIASES} a WHERE a.old_id = o.id)",
                    (key,),
                )
                if r[0] not in out
            ]
    return out


def move_one(db: Any, object_id: str, *, now: float) -> bool:
    """Move the record ``object_id`` names now, ahead of the background copy.

    A read or write by id that finds no row in the new tables calls this, so a
    write always lands in the record's table. The record's references in
    indexed tables move with it; the rest follow in the background pass.
    Returns whether anything moved.
    """
    from mira.registry.db import is_unique_violation

    if not _legacy_exists(db):
        return False
    # Inside a caller's transaction a failed statement may abort it, so only
    # a move in its own transaction is tried again.
    attempts = 1 if db.in_transaction else 3
    for attempt in range(attempts):
        try:
            with db.transaction():
                ids = _legacy_ids_for(db, object_id)
                if not ids:
                    return False
                rows = db.execute(
                    f"SELECT {_PAGE_COLUMNS} FROM {LEGACY} o WHERE o.id IN ({_marks(len(ids))})",
                    ids,
                )
                _plan_rows(db, [tuple(r) for r in rows], now)
                _copy_rows(db, ids)
                _rewrite_ids(db, ids, indexed_only=True, by_row=True)
                new_ids = sorted({resolve(db, i) for i in ids})
                _after_ids(db, new_ids, by_row=True, evidence=False)
            return True
        except Exception as exc:
            # The background pass moved it at the same moment.
            if attempt == attempts - 1 or not is_unique_violation(exc):
                raise
    return False


def move_sources(db: Any, source_system: str, source_ids: list[str], *, now: float) -> int:
    """Move the unmoved legacy records mirroring these source items. Returns how many."""
    if not source_ids or not catching_up(db):
        return 0
    moved = 0
    for start in range(0, len(source_ids), _BATCH):
        chunk = source_ids[start : start + _BATCH]
        for (oid,) in db.execute(
            f"SELECT o.id FROM {LEGACY} o WHERE o.source_system = ? AND o.source_system <> '' "
            f"AND o.source_id IN ({_marks(len(chunk))}) "
            f"AND NOT EXISTS (SELECT 1 FROM {tables.ALIASES} a WHERE a.old_id = o.id)",
            (source_system, *chunk),
        ):
            moved += move_one(db, oid, now=now)
    return moved


def legacy_view(db: Any, object_id: str) -> tuple[str, tuple] | None:
    """``(kind, row)`` (``tables.columns(kind)`` order) of the unmoved legacy record ``object_id`` names.

    For a read-only connection, which cannot move it: the record reads as it
    will once copied, under the id it will have. An id with another kind's
    prefix names nothing; a ticket's work is the copy that will win.
    """
    if not _legacy_exists(db):
        return None
    ids = _legacy_ids_for(db, object_id)
    if not ids:
        return None
    marks = _marks(len(ids))
    found = db.execute(
        f"SELECT id, kind, ticket, source_system, created_at FROM {LEGACY} WHERE id IN ({marks})",
        ids,
    )
    asked = tables.kind_of_id(object_id)
    work = [(i, t, sys, c) for i, k, t, sys, c in found if k == "work" and tables.work_key(t)]
    if work:
        keep = _work_winner(work)
        old, kind, new_id = keep[0], "work", tables.work_key(keep[1])
    else:
        old, legacy, *_ = found[0]
        kind = legacy_kind(str(legacy))
        if kind not in tables.TABLES or kind == "work":
            # Work with no ticket key stays in registry_objects: nothing to read.
            return None
        new_id = new_record_id(old, kind)
    if asked is not None and asked != kind:
        return None
    if kind == "work" and asked == "work" and new_id != tables.work_key(object_id):
        return None
    values = db.execute(
        f"SELECT {', '.join(_legacy_columns(kind)[1:])} FROM {LEGACY} o WHERE o.id = ?", (old,)
    )
    return kind, (new_id, *values[0])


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
    _rewrite_ids(db, [old, *old_ids(db, new)], indexed_only=False, by_row=True)
    _after_ids(db, [new], by_row=True, evidence=True)


def summary(counts: Any) -> str:
    return json.dumps(counts, sort_keys=True, default=str)
