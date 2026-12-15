"""Group registry records by normalized text and retain supersession history."""

from __future__ import annotations

import hashlib
import unicodedata
from collections import defaultdict

from mira.registry.authority import authority_rank
from mira.registry.pair_comparisons import comparison_revision

_LIVE_STATUS_RANK = {"recorded": 0}
_MEMBER_FIELDS = (
    "id",
    "status",
    "author",
    "author_kind",
    "authority_tier",
    "decided_by",
    "decided_at",
    "confidence",
    "source_url",
)
_REPRESENTATIVE_FIELDS = (
    *_MEMBER_FIELDS,
    "kind",
    "title",
    "summary",
    "body",
    "basis",
    "repo",
    "ticket",
)
_HISTORY_FIELDS = (*_MEMBER_FIELDS, "kind", "title", "status_reason", "ticket")


def _text_hash(record: dict) -> str:
    text = "\n".join(record[field] for field in ("title", "summary", "body"))
    normalized = " ".join(unicodedata.normalize("NFKC", text).casefold().split())
    if not normalized:
        return record["id"]
    return hashlib.sha256(f"{record['kind']}\n{normalized}".encode()).hexdigest()


def _representative_rank(record: dict) -> tuple[int, int, float, float, str]:
    return (
        _LIVE_STATUS_RANK[record["status"]],
        authority_rank(record.get("authority_tier"), record.get("author_kind")),
        -float(record.get("confidence") or 0),
        -float(record.get("decided_at") or 0),
        record["id"],
    )


def group_records(
    records: list[dict],
    supersedes: dict[str, list[dict]],
    superseded_by: dict[str, list[dict]],
) -> tuple[list[dict], list[dict]]:
    def project(record: dict, fields: tuple[str, ...]) -> dict:
        return {
            **{field: record[field] for field in fields},
            "comparison_revision": comparison_revision(record),
        }

    def with_links(record: dict, fields: tuple[str, ...]) -> dict:
        record_id = record["id"]
        return {
            **project(record, fields),
            "supersedes": supersedes.get(record_id, []),
            "superseded_by": superseded_by.get(record_id, []),
        }

    members_by_hash = defaultdict(list)
    history = []
    for record in records:
        if record["status"] in _LIVE_STATUS_RANK:
            members_by_hash[_text_hash(record)].append(record)
        else:
            history.append(with_links(record, _HISTORY_FIELDS))

    groups = []
    for text_hash, members in members_by_hash.items():
        members.sort(key=_representative_rank)
        groups.append(
            {
                "text_hash": text_hash,
                "count": len(members),
                "representative": project(members[0], _REPRESENTATIVE_FIELDS),
                "members": [with_links(member, _MEMBER_FIELDS) for member in members],
            }
        )
    return groups, history
