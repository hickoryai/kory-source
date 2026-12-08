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

MAX_PAIRS = 100
MAX_ID_LENGTH = 128
MAX_REASON_LENGTH = 500
VERDICTS = ("none", "narrows", "widens", "reverses")

_PAIR_FIELDS = ("first_id", "first_revision", "second_id", "second_revision")
_RESULT_FIELDS = (*_PAIR_FIELDS, "subject_id", "verdict", "reason", "model", "compared_at")


def comparison_revision(record: dict) -> str:
    # Some legacy or imported records can change without a new lifecycle revision.
    fields = (
        "decision_revision",
        "updated_at",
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
        or not all(0 < len(record_id) <= MAX_ID_LENGTH for record_id in (first_id, second_id))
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


def _visible_revisions(reg: Registry, ids: set[str], access: AccessContext) -> dict[str, str]:
    marks = ", ".join("?" for _ in ids)
    return {
        record["id"]: comparison_revision(record)
        for record in reg._select_visible(access, f"id IN ({marks})", sorted(ids))
        if record["kind"] in CLAIM_KINDS
    }


def get_pair_comparisons(reg: Registry, pairs: Any, access: AccessContext) -> dict:
    access_key = _access_key(access)
    if not isinstance(pairs, list) or len(pairs) > MAX_PAIRS:
        raise RegistryError(f"pairs must be a list of at most {MAX_PAIRS} pairs")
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
        exact_match = " AND ".join(f"{field} = ?" for field in _PAIR_FIELDS)
        lookup = (
            f"SELECT {', '.join(_RESULT_FIELDS)} FROM registry_pair_comparisons "
            f"WHERE access_key = ? AND {exact_match}"
        )
        # Each branch probes the entire primary key. A single OR can scan the reader's cache.
        rows = reg.db.execute(
            " UNION ALL ".join([lookup] * len(keys)),
            [value for pair in keys for value in (access_key, *pair)],
        )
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
    if not isinstance(reason, str) or not 0 < len(reason.strip()) <= MAX_REASON_LENGTH:
        raise RegistryError(f"reason must contain 1 to {MAX_REASON_LENGTH} characters")

    try:
        with reg.db.transaction():
            visible = _visible_revisions(reg, {first_id, second_id}, access)
            if visible.get(first_id) != first_revision or visible.get(second_id) != second_revision:
                return {"saved": False}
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
