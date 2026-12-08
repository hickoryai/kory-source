"""Best-effort reuse of pairwise text comparisons within one reader's access scope."""

from __future__ import annotations

import hashlib
import json
import logging
import re
from typing import TYPE_CHECKING, Any

from mira.registry.access import AccessContext, AccessDenied
from mira.registry.model import CLAIM_KINDS, Actor, RegistryError

if TYPE_CHECKING:
    from mira.registry.service import Registry

logger = logging.getLogger(__name__)

VERDICTS = ("none", "narrows", "widens", "reverses")
# Statement sizes, not request limits: any number of pairs is read in batches that stay
# under every supported driver's bind-parameter limit (999 on older SQLite builds)
# and SQLite's default limit of 500 UNION ALL branches.
_IDS_PER_STATEMENT = 500
_PAIRS_PER_STATEMENT = 150

_PAIR_FIELDS = ("first_id", "first_revision", "second_id", "second_revision")
_RESULT_FIELDS = (*_PAIR_FIELDS, "subject_id", "verdict", "reason", "model", "compared_at")


def comparison_revision(record: dict) -> str:
    # Some legacy or imported records can change without a new lifecycle revision.
    fields = (
        "decision_revision",
        "kind",
        "title",
        "summary",
        "body",
        "status",
        "author_kind",
        "authority_tier",
    )
    return _digest([record[field] for field in fields])


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False).encode()).hexdigest()


def _access_key(access: AccessContext) -> str:
    if not access.has_corpus or access.purpose != "read":
        raise AccessDenied()
    return _digest(access.cache_key)


def _canonical_pair(pair: Any) -> tuple[str, str, str, str]:
    if not isinstance(pair, dict):
        raise RegistryError("each pair must be an object")
    first_id, first_revision, second_id, second_revision = (
        pair.get(field) for field in _PAIR_FIELDS
    )
    if (
        not isinstance(first_id, str)
        or not isinstance(second_id, str)
        or not first_id
        or not second_id
    ):
        raise RegistryError("pair ids must be non-empty registry ids")
    if first_id == second_id:
        raise RegistryError("a comparison needs two different records")
    if (
        not isinstance(first_revision, str)
        or not isinstance(second_revision, str)
        or not all(
            re.fullmatch(r"[a-f0-9]{64}", revision)
            for revision in (first_revision, second_revision)
        )
    ):
        raise RegistryError("pair revisions must be comparison_revision values")
    if first_id > second_id:
        return second_id, second_revision, first_id, first_revision
    return first_id, first_revision, second_id, second_revision


def _batches(items: list, size: int) -> list[list]:
    return [items[start : start + size] for start in range(0, len(items), size)]


def _marks(values: list) -> str:
    return ", ".join("?" for _ in values)


def _visible_revisions(reg: Registry, ids: set[str], access: AccessContext) -> dict[str, str]:
    return {
        record["id"]: comparison_revision(record)
        for batch in _batches(sorted(ids), _IDS_PER_STATEMENT)
        for record in reg._select_visible(access, f"id IN ({_marks(batch)})", batch)
        if record["kind"] in CLAIM_KINDS
    }


def _saved_rows(reg: Registry, access_key: str, keys: list[tuple[str, str, str, str]]) -> list:
    exact_match = " AND ".join(f"{field} = ?" for field in ("access_key", *_PAIR_FIELDS))
    lookup = (
        f"SELECT {', '.join(_RESULT_FIELDS)} FROM registry_pair_comparisons WHERE {exact_match}"
    )
    rows = []
    for batch in _batches(keys, _PAIRS_PER_STATEMENT):
        # Each branch seeks one full primary key, so stale revisions are never read.
        # A single OR can scan the reader's whole cache instead.
        rows += reg.db.execute(
            " UNION ALL ".join([lookup] * len(batch)),
            [value for pair in batch for value in (access_key, *pair)],
        )
    return rows


def get_pair_comparisons(reg: Registry, pairs: Any, access: AccessContext) -> dict:
    access_key = _access_key(access)
    if not isinstance(pairs, list):
        raise RegistryError("pairs must be a list")
    requested = sorted({_canonical_pair(pair) for pair in pairs})
    if not requested:
        return {"items": []}

    ids = {record_id for pair in requested for record_id in pair[::2]}
    with reg.db.transaction(snapshot=True):
        visible = _visible_revisions(reg, ids, access)
        keys = [
            pair
            for pair in requested
            if visible.get(pair[0]) == pair[1] and visible.get(pair[2]) == pair[3]
        ]
        if not keys:
            return {"items": []}
        rows = _saved_rows(reg, access_key, keys)
    return {"items": [dict(zip(_RESULT_FIELDS, row, strict=True)) for row in sorted(rows)]}


def save_pair_comparison(reg: Registry, args: dict, actor: Actor, access: AccessContext) -> dict:
    access_key = _access_key(access)
    if actor.is_human or not actor.model:
        raise AccessDenied()
    first_id, first_revision, second_id, second_revision = _canonical_pair(args)
    subject = args.get("subject_id")
    verdict = args.get("verdict")
    reason = args.get("reason")
    if subject not in (first_id, second_id):
        raise RegistryError("subject_id must be one of the compared records")
    if verdict not in VERDICTS:
        raise RegistryError("unknown comparison verdict")
    if not isinstance(reason, str) or not reason.strip():
        raise RegistryError("reason must be non-empty")

    try:
        with reg.db.transaction():
            visible = _visible_revisions(reg, {first_id, second_id}, access)
            if visible.get(first_id) != first_revision or visible.get(second_id) != second_revision:
                return {"saved": False}
            # A lookup reads only the current revision pair, so older rows for this pair
            # can never be read again. The equality prefix seeks the primary key.
            reg.db.execute(
                "DELETE FROM registry_pair_comparisons "
                "WHERE access_key = ? AND first_id = ? AND second_id = ? "
                "AND (first_revision <> ? OR second_revision <> ?)",
                (access_key, first_id, second_id, first_revision, second_revision),
            )
            reg.db.execute(
                "INSERT INTO registry_pair_comparisons "
                "(access_key, first_id, first_revision, second_id, second_revision, "
                "subject_id, verdict, reason, model, compared_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT (access_key, first_id, first_revision, second_id, second_revision) DO NOTHING",
                (
                    access_key,
                    first_id,
                    first_revision,
                    second_id,
                    second_revision,
                    subject,
                    verdict,
                    reason.strip(),
                    actor.model,
                    reg.clock(),
                ),
            )
    except Exception as exc:
        # The reason and database error can contain private corpus text.
        logger.warning("Pair comparison save failed (%s)", type(exc).__name__)
        return {"saved": False}
    return {"saved": True}
