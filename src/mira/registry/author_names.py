"""Replace session ids stored as decision authors with a name, or with nothing.

Two earlier write paths stored a session id where a person's name
belongs, in ``author`` and ``decided_by``:

- ``session_import``: the session-history importer stored a person's record
  with its session's id. The name is the session's owner: the admitted
  subject whose history the cited revision came from (``wording.Store``, the
  same lookup that sets ``typed_by``).
- ``agent_write``: an agent's own write stored its token's ``sub``, which is
  its session id. An agent's record now stores no name (``""``); readers show
  the agent's label from its attribution rows, which keep the session id.

A value changes only when it is that record's own session id: the session its
person's quote was imported from, or the agent token ``sub`` its registry
write recorded. A value that looks like a session id and is neither is listed
under ``other`` and left as it is. A session-imported record whose owner is not
found keeps its value and is listed under ``unresolved``; readers show it as
"A person (name not recorded)".

Only ``author`` and ``decided_by`` change, with one direct update under the
record's lock: no new revision, no lifecycle version, no change to who counts
as a person or to the authority tier. Run it after ``session_history
reattribute``. A dry run (the default) writes nothing. A second apply changes
nothing.
"""

from __future__ import annotations

import re
from collections import Counter
from typing import Any

from mira.registry import tables as _tables
from mira.registry.wording import Store

FIELDS = ("author", "decided_by")
SESSION_ID = re.compile(r"^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$", re.I)
SESSION_IMPORT = "session_import"
AGENT_WRITE = "agent_write"
OTHER = "other"
_SESSION_URL = re.compile(r"^session:([^#]+)#")
_CHUNK = 500
_COLS = (
    "id",
    "author_kind",
    "authority_tier",
    "status",
    "decision_revision",
    "source_system",
    "source_url",
    "author",
    "decided_by",
)


def _session_systems() -> tuple[str, ...]:
    from mira.registry.session_history import SYSTEMS

    return SYSTEMS


class AuthorNames:
    def __init__(self, registry: Any):
        self.registry = registry
        self.db = registry.db
        self.store = Store(self.db)
        self.table = _tables.table("decision")

    def run(self, *, apply: bool = False) -> dict:
        counts: Counter[str] = Counter(records_checked=0, records_changed=0)
        by_path: Counter[str] = Counter()
        changes: list[dict] = []
        unresolved: list[dict] = []
        other: list[dict] = []
        for oid in self._candidates():
            counts["records_checked"] += 1
            if apply:
                with self.registry._object_lock(oid):
                    found = self._plan(self._row(oid))
                    if found and found["change"]:
                        self.db.execute(
                            f"UPDATE {self.table} SET author = ?, decided_by = ? WHERE id = ?",  # noqa: S608
                            (found["new"]["author"], found["new"]["decided_by"], oid),
                        )
            else:
                found = self._plan(self._row(oid))
            if found is None:
                continue
            for item in found["fields"]:
                by_path[f"{item['path']}/{found['author_kind']}/{item['outcome']}"] += 1
                if item["outcome"] == "unresolved":
                    unresolved.append({"id": oid, **item})
                elif item["path"] == OTHER:
                    other.append({"id": oid, **item})
            if found["change"]:
                counts["records_changed"] += 1
                changes.append(found["change"])
        counts["records_unresolved"] = len({u["id"] for u in unresolved})
        counts["records_other"] = len({o["id"] for o in other})
        return {
            "apply": apply,
            "counts": counts,
            "by_path": dict(sorted(by_path.items())),
            "AFFECTED_ROWS": len(changes),
            "changes": changes,
            "unresolved": unresolved,
            "other": other,
        }

    def _candidates(self) -> list[str]:
        # A session id is 36 ASCII characters, so LENGTH agrees on every database.
        rows = self.db.execute(
            f"SELECT id, author, decided_by FROM {self.table}"  # noqa: S608
            " WHERE LENGTH(author) = 36 OR LENGTH(decided_by) = 36 ORDER BY id",
        )
        return [
            oid
            for oid, author, decided_by in rows
            if SESSION_ID.match(author or "") or SESSION_ID.match(decided_by or "")
        ]

    def _row(self, oid: str) -> dict | None:
        rows = self.db.execute(
            f"SELECT {', '.join(_COLS)} FROM {self.table} WHERE id = ?",  # noqa: S608
            (oid,),
        )
        return dict(zip(_COLS, rows[0], strict=True)) if rows else None

    def _plan(self, row: dict | None) -> dict | None:
        """What each field becomes, and the change if any field does."""
        if row is None:
            return None
        new = {f: row[f] or "" for f in FIELDS}
        items = []
        for field in FIELDS:
            value = row[field] or ""
            if not SESSION_ID.match(value):
                continue
            path, outcome, name = self._resolve(row, value)
            items.append({"field": field, "value": value, "path": path, "outcome": outcome})
            if outcome in ("named", "blanked"):
                new[field] = name
        if not items:
            return None
        previous = {f: row[f] or "" for f in FIELDS}
        change = None
        if new != previous:
            change = {
                "id": row["id"],
                "author_kind": row["author_kind"],
                "authority_tier": row["authority_tier"],
                "paths": sorted({i["path"] for i in items if i["outcome"] in ("named", "blanked")}),
                "previous": previous,
                "new": new,
            }
        return {"author_kind": row["author_kind"], "fields": items, "change": change, "new": new}

    def _resolve(self, row: dict, value: str) -> tuple[str, str, str]:
        """``(path, outcome, new value)`` for one stored session id."""
        oid = row["id"]
        if row["author_kind"] == "human" and row["source_system"] in _session_systems():
            match = _SESSION_URL.match(row["source_url"] or "")
            if match and match.group(1) == value:
                owner = self.session_owner(oid)
                if owner:
                    return SESSION_IMPORT, "named", owner
                return SESSION_IMPORT, "unresolved", value
        if row["author_kind"] == "agent" and self._agent_sub(oid, value):
            return AGENT_WRITE, "blanked", ""
        return OTHER, "reported", value

    def session_owner(self, oid: str) -> str:
        """The admitted subject whose session history the record's quotes came from."""
        evidence = [
            r[0]
            for r in self.db.execute(
                "SELECT evidence_id FROM registry_decision_evidence WHERE object_id = ?"
                " ORDER BY quote_start",
                (oid,),
            )
        ]
        revisions = self.store.revisions(evidence)
        owners = {
            self.store.subject(rev["corpus_id"], rev["source_id"])
            for eid in evidence
            if (rev := revisions.get(eid)) and rev["source_system"] in _session_systems()
        }
        owners.discard("")
        # Quotes from two people's histories name nobody.
        return owners.pop() if len(owners) == 1 else ""

    def _agent_sub(self, oid: str, value: str) -> bool:
        """Whether ``value`` is the agent token ``sub`` this record's registry write recorded."""
        return bool(
            self.db.execute(
                "SELECT 1 FROM registry_attributions WHERE object_id = ?"
                " AND role = 'decision_author' AND actor_kind IN ('bot', 'automation')"
                " AND original_identity = ? AND normalized_identity = ? LIMIT 1",
                (oid, value, f"registry-actor:{value}"),
            )
        )
