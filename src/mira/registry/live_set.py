"""Group registry records by normalized text and retain supersession history."""

from __future__ import annotations

import hashlib
import unicodedata
from collections import defaultdict

from mira.registry.authority import TIER_RANK

_LIVE_STATUS_RANK = {"approved": 0, "proposed": 1, "rejected": 2}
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
_REPRESENTATIVE_FIELDS = (*_MEMBER_FIELDS, "kind", "title", "summary", "body", "basis", "repo")
_HISTORY_FIELDS = (*_MEMBER_FIELDS, "kind", "title", "status_reason")


def _text_hash(record: dict) -> str:
    text = "\n".join(record[field] for field in ("title", "summary", "body"))
    normalized = " ".join(unicodedata.normalize("NFKC", text).casefold().split())
    return hashlib.sha256(normalized.encode()).hexdigest() if normalized else record["id"]


def _representative_rank(record: dict) -> tuple[int, int, float, float, str]:
    return (
        _LIVE_STATUS_RANK[record["status"]],
        TIER_RANK.get(record["authority_tier"], len(TIER_RANK)),
        -record["confidence"],
        -record["decided_at"],
        record["id"],
    )


def group_records(
    records: list[dict],
    supersedes: dict[str, list[dict]],
    superseded_by: dict[str, list[dict]],
) -> tuple[list[dict], list[dict]]:
    def with_links(record: dict, fields: tuple[str, ...]) -> dict:
        record_id = record["id"]
        return {
            **{field: record[field] for field in fields},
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
                "representative": {field: members[0][field] for field in _REPRESENTATIVE_FIELDS},
                "members": [with_links(member, _MEMBER_FIELDS) for member in members],
            }
        )
    return groups, history
