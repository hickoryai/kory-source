"""What a preview of the scope backfill says of older decisions, in words anyone may read.

The operator's command (``scope_backfill``) and the Decisions page (``scope_review``) both
build it from the same rows, which hold ids and digests. The text is read when the report is
made, and only from decisions that are still shared.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

from mira.registry import wording
from mira.registry.access import is_personal
from mira.registry.conflicts import judge_statement
from mira.registry.model import LIVE_STATUSES
from mira.registry.repository_scope import record_visible
from mira.registry.scope_approval import apply_text, digest, sha

EXAMPLES = 10
# The parts of a report that name decisions.
_LISTS = ("examples", "candidates", "unclear")
# Decisions whose locks a report holds at once while it reads.
_REPORT_CHUNK = 50

CANDIDATE, PRODUCT, NO_OWNER, UNCLEAR = "candidate", "product", "no_known_owner", "unclear"
# One sorted decision.
ROW: dict[str, Callable[[Any], Any]] = {
    "decision_id": str,
    "revision": int,
    "words": str,
    "shown": str,
    "outcome": str,
    "reason": str,
    "owner": str,
    "scope_before": str,
    "confidence": float,
}


def words_digest(obj: dict) -> str:
    """A digest of the text a reader is shown. A new plain summary has no new revision."""
    fields = (*wording.WORDING_FIELDS, "plain_title", "plain_summary")
    return sha([obj[key] or "" for key in fields])


def shown_digest(shown: dict) -> str:
    """A digest of a public copy, as the classifier reads it. Who typed a text decides it too."""
    return sha(judge_statement(shown))


def unchanged(registry: Any, row: dict, obj: dict, shown: dict | None = None) -> bool:
    """Whether a decision is as it was sorted, down to what the classifier read."""
    return (
        obj["status"] in LIVE_STATUSES
        and obj["scope"] == row["scope_before"]
        and int(obj["decision_revision"]) == int(row["revision"])
        and words_digest(obj) == row["words"]
        and shown_digest(shown or wording.public_records(registry.db, [obj])[0]) == row["shown"]
    )


def still_shared(
    registry: Any, rows: list[dict], readable: Callable[[dict], bool] = record_visible
) -> Iterator[tuple[dict, dict | None]]:
    """Each row whose decision is shared, with its public copy, or None if it changed.

    A scope change waits for the locks this holds while it reads, so no text comes from
    a decision that had become Personal by then.
    """
    for at in range(0, len(rows), _REPORT_CHUNK):
        chunk = rows[at : at + _REPORT_CHUNK]
        with registry._object_locks(row["decision_id"] for row in chunk):
            now = registry._get_many(row["decision_id"] for row in chunk)
            found = [
                (row, now[row["decision_id"]])
                for row in chunk
                if row["decision_id"] in now
                and not is_personal(now[row["decision_id"]])
                and readable(now[row["decision_id"]])
            ]
            texts = wording.public_records(registry.db, [obj for _, obj in found])
            pairs = [
                (row, text if unchanged(registry, row, obj, text) else None)
                for (row, obj), text in zip(found, texts, strict=True)
            ]
        yield from pairs


def build(
    registry: Any,
    rows: list[dict],
    owner: str,
    *,
    unanswered: int = 0,
    every: bool = False,
    readable: Callable[[dict], bool] = record_visible,
) -> dict:
    """The report of ``rows``. ``every`` adds the whole list of candidates to it."""
    shared = list(still_shared(registry, rows, readable))
    kept = [(row, text) for row, text in shared if text]
    candidates = sorted(
        (pair for pair in kept if pair[0]["outcome"] == CANDIDATE),
        key=lambda pair: (-pair[0]["confidence"], pair[0]["decision_id"]),
    )
    half = EXAMPLES // 2
    examples = (
        candidates if len(candidates) <= EXAMPLES else [*candidates[:half], *candidates[-half:]]
    )
    bound = [row for row in rows if row["outcome"] == CANDIDATE]
    # Only for exactly what this report counts, so not once one of them changed.
    ready = owner and bound and len(bound) == len(candidates) and not unanswered
    return {
        "for_owner": owner,
        "unanswered": 0 if owner else unanswered,
        "outcomes": dict(Counter(row["outcome"] for row, _ in kept)),
        "reasons": dict(Counter(f"{row['outcome']}/{row['reason']}" for row, _ in kept)),
        "candidates_by_owner": dict(Counter(row["owner"] for row, _ in candidates)),
        "changed_since_preview": len(shared) - len(kept),
        "examples": _shown(examples, summary=True),
        **({"candidates": _shown(candidates, summary=True)} if every else {}),
        "unclear": _shown([p for p in kept if p[0]["outcome"] == UNCLEAR]),
        "approve_with": apply_text(digest(bound)) if ready else None,
    }


@contextmanager
def reading(
    registry: Any,
    rows: list[dict],
    make: Callable[[], list[dict]],
    readable: Callable[[dict], bool] = record_visible,
) -> Iterator[list[dict]]:
    """The reports that ``make`` builds from ``rows``, while every decision they name is as told.

    Give them out inside: the locks of those decisions are held until then, so none of them
    can become Personal before it is out.
    """
    while True:
        reports = make()
        named = {
            item["decision_id"]
            for report in reports
            for key in _LISTS
            for item in report.get(key, ())
        }
        with registry._object_locks(named):
            again = still_shared(
                registry, [row for row in rows if row["decision_id"] in named], readable
            )
            if named == {row["decision_id"] for row, text in again if text}:
                yield reports
                return
        # One of them changed while the others were read.


def _shown(pairs: list[tuple[dict, dict]], *, summary: bool = False) -> list[dict]:
    """Each decision in the words anyone may read."""
    return [
        {
            "decision_id": row["decision_id"],
            "title": text["plain_title"] or text["title"],
            **({"summary": text["plain_summary"] or text["summary"]} if summary else {}),
            "owner": row["owner"],
            "scope": row["scope_before"],
            "reason": row["reason"],
            "confidence": row["confidence"],
        }
        for row, text in pairs
    ]
