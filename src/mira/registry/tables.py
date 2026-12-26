"""Where each kind of registry record lives, and how its id is formed.

Decisions, work, concepts, verification evidence and mirrored documents each
have their own table with only the columns that kind uses. A decision id is
``dec_`` and 12 hex digits. A work item's id is its ticket key in lower case
(``abc-123``), so a work page and a link name the ticket itself. Concepts,
evidence and documents use ``cpt_``, ``evd_`` and ``doc_``.

Ids from before the split (``reg_`` and 12 hex digits) and a ticket's earlier
keys stay valid: ``registry_id_aliases`` maps each to the id it has now.

In memory a record is still one dict with every field in ``COLUMNS``. Reading
a row fills the fields its table does not store with their defaults, and
``kind`` comes from the table, never from a column.
"""

from __future__ import annotations

import re
from typing import Any

COLUMNS = (
    "id",
    "kind",
    "title",
    "summary",
    "body",
    "scope",
    "scope_owner",
    "repo",
    "repo_platform",
    "status",
    "status_reason",
    "realization",
    "confidence",
    "author_kind",
    "author",
    "model",
    "decided_by",
    "decided_at",
    "ticket",
    "session",
    "branch",
    "pr",
    "merge_commit",
    "source_url",
    "basis",
    "rationale",
    "alternatives",
    "conflict_check",
    "goal",
    "work_scope",
    "plan",
    "owner",
    "delivery_state",
    "tested_revision",
    "method",
    "result",
    "artifact_url",
    "source_system",
    "source_id",
    "source_version",
    "sync_status",
    "synced_at",
    "created_at",
    "updated_at",
    "restored_at",
    "corpus_id",
    "policy_version",
    "authority_tier",
    "decision_revision",
    "source_created_at",
    "source_updated_at",
    "source_archived_at",
    "source_refs",
    "priority",
    "priority_label",
    "due_date",
    "status_name",
    "plain_title",
    "plain_summary",
    "wording_source",
    "typed_by",
)

# Stored by every table: what the record says, who said it, where it came from,
# and who may read it.
_CORE = (
    "id",
    "title",
    "summary",
    "body",
    "scope",
    "scope_owner",
    "repo",
    "repo_platform",
    "status",
    "status_reason",
    "confidence",
    "author_kind",
    "author",
    "model",
    "decided_by",
    "decided_at",
    "authority_tier",
    "source_url",
    "source_system",
    "source_id",
    "source_version",
    "sync_status",
    "synced_at",
    "source_created_at",
    "source_updated_at",
    "source_archived_at",
    "source_refs",
    "corpus_id",
    "policy_version",
    "created_at",
    "updated_at",
    "restored_at",
)

# Decisions only (migration 017): plain-language text, and whose words the
# stored text is (``mira.registry.wording``). ``registry_objects`` has none of
# them, so the split copies empty values and the wording job classifies the row.
WORDING_COLUMNS = ("plain_title", "plain_summary", "wording_source", "typed_by")
# Columns ``registry_objects`` never had: the split copies empty values for them.
NEW_COLUMNS = (*WORDING_COLUMNS, "scope_owner")

TABLES = {
    "decision": "registry_decisions",
    "work": "registry_work",
    "concept": "registry_concepts",
    "verification_evidence": "registry_evidence",
    "document": "registry_documents",
}
TABLE_COLUMNS: dict[str, tuple[str, ...]] = {
    "decision": (
        *_CORE,
        "ticket",
        "session",
        "branch",
        "pr",
        "merge_commit",
        "basis",
        "rationale",
        "alternatives",
        "realization",
        "conflict_check",
        "decision_revision",
        *WORDING_COLUMNS,
    ),
    "work": (
        *_CORE,
        "ticket",
        "goal",
        "work_scope",
        "plan",
        "owner",
        "delivery_state",
        "status_name",
        "priority",
        "priority_label",
        "due_date",
        "session",
        "branch",
        "merge_commit",
    ),
    "concept": _CORE,
    "verification_evidence": (
        *_CORE,
        "ticket",
        "session",
        "tested_revision",
        "method",
        "result",
        "artifact_url",
    ),
    "document": _CORE,
}
PREFIXES = {
    "decision": "dec_",
    "concept": "cpt_",
    "verification_evidence": "evd_",
    "document": "doc_",
}
# Ids minted before the split. Every one is in ``registry_id_aliases``.
LEGACY_PREFIX = "reg_"
ALIASES = "registry_id_aliases"

# The value a field holds when its table does not store it.
_NUMERIC = {
    "confidence": 0.0,
    "decided_at": 0.0,
    "source_version": 0,
    "synced_at": 0.0,
    "created_at": 0.0,
    "updated_at": 0.0,
    "restored_at": 0.0,
    "decision_revision": 0,
    "source_created_at": 0.0,
    "source_updated_at": 0.0,
    "source_archived_at": 0.0,
    "priority": 0,
}
DEFAULTS: dict[str, Any] = {
    **dict.fromkeys(COLUMNS, ""),
    **_NUMERIC,
    "scope": "repo",
    "status": "recorded",
    "realization": "stated",
    "author_kind": "agent",
    "basis": "statement",
    "conflict_check": "none",
    "alternatives": "",
    "source_refs": "",
}

_TICKET = re.compile(r"[A-Za-z][A-Za-z0-9]*-\d+")


def work_key(ticket: str) -> str:
    """A work item's id: its ticket key in lower case. Empty when ``ticket`` is no ticket key."""
    ticket = str(ticket or "").strip()
    return ticket.lower() if _TICKET.fullmatch(ticket) else ""


def kind_of_id(object_id: str) -> str | None:
    """The kind an id names, from its form. ``None`` for a pre-split id or a non-id."""
    text = str(object_id or "")
    for kind, prefix in PREFIXES.items():
        if text.startswith(prefix):
            return kind
    if text.startswith(LEGACY_PREFIX):
        return None
    return "work" if _TICKET.fullmatch(text) else None


def table(kind: str) -> str:
    return TABLES[kind]


def columns(kind: str) -> tuple[str, ...]:
    return TABLE_COLUMNS[kind]


def select_list(kind: str, alias: str = "") -> str:
    p = f"{alias}." if alias else ""
    return ", ".join(f"{p}{c}" for c in TABLE_COLUMNS[kind])
