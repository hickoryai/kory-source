"""Operator-only read and write operations for existing decision summaries."""

from __future__ import annotations

from typing import Any

from mira.registry import plain_text, search_words, wording
from mira.registry.access import SHARED_SQL, AccessContext, operator_context, require_import
from mira.registry.model import NotFound, RegistryError

# An import operator is no decision's owner, so it reads no Personal one.
_SCOPE = f"(corpus_id = ? OR (corpus_id = '' AND source_system = '')) AND {SHARED_SQL}"
MAX_PAGE = 50


def _corpus(access: AccessContext) -> str:
    policy = require_import(access)
    # Recheck the named operator, including an individual membership expiry.
    operator_context(access.principal.removeprefix("operator:"))
    return policy.corpus_id


def authorize(access: AccessContext) -> str:
    """Recheck the import operator against live policy; return its corpus."""
    return _corpus(access)


def list_missing(
    registry: Any, access: AccessContext, *, after: str = "", limit: int = MAX_PAGE
) -> dict:
    corpus = _corpus(access)
    if not isinstance(after, str) or len(after) > 128:
        raise RegistryError("after must be a decision cursor")
    if type(limit) is not int or not 1 <= limit <= MAX_PAGE:
        raise RegistryError(f"limit must be an integer between 1 and {MAX_PAGE}")
    rows = registry._select(
        f"{_SCOPE} AND plain_summary = '' AND id > ? ORDER BY id LIMIT ?",
        (corpus, after, limit + 1),
    )
    items = [
        {
            "id": row["id"],
            "wording_source": row["wording_source"] or wording.HAND_TYPED,
            "original_wording": {key: row[key] for key in wording.WORDING_FIELDS},
            **{key: row[key] for key in plain_text.PLAIN_FIELDS},
        }
        for row in rows[:limit]
    ]
    return {"items": items, "next_cursor": items[-1]["id"] if len(rows) > limit else None}


def set_plain(registry: Any, access: AccessContext, decision_id: str, fields: dict) -> dict:
    corpus = _corpus(access)
    if not isinstance(decision_id, str) or not decision_id or len(decision_id) > 128:
        raise RegistryError("decision_id must be a decision id")
    with registry._object_lock(decision_id):
        rows = registry._select(f"id = ? AND {_SCOPE}", (decision_id, corpus))
        if not rows:
            raise NotFound(decision_id)
        row = rows[0]
        pair = plain_text.validate(fields, required=True)
        if row["plain_summary"]:
            if any(row[key] != value for key, value in pair.items()):
                raise RegistryError("decision already has plain wording")
        else:
            plain_text.for_record(registry.db, row, pair)
            registry.db.execute(
                "UPDATE registry_decisions SET plain_title = ?, plain_summary = ? WHERE id = ?",
                (pair["plain_title"], pair["plain_summary"], decision_id),
            )
            search_words.reindex(registry.db, [decision_id])
    return {"decision_id": decision_id, **pair}
