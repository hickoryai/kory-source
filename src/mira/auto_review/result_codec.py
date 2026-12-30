"""JSON form of a finished review, kept while its GitHub write is retried.

Only what posting, carried findings, and the gate status read is kept. The
diagnostic ``audit`` trail is dropped. Never pickle: the row is read back
from the database.
"""

from __future__ import annotations

import json
from dataclasses import asdict
from typing import Any

from mira.models import (
    DecisionReviewReceipt,
    DecisionSettlement,
    FileChangeType,
    KeyIssue,
    ReviewComment,
    ReviewResult,
    Severity,
    ThreadDecision,
    WalkthroughConfidenceScore,
    WalkthroughEffort,
    WalkthroughFileEntry,
    WalkthroughResult,
)


def dump_result(result: ReviewResult) -> str:
    data = asdict(result)
    data.pop("audit", None)
    for comment in data["comments"]:
        comment["severity"] = int(comment["severity"])
    walkthrough = data.get("walkthrough")
    if walkthrough is not None:
        for entry in walkthrough["file_changes"]:
            entry["change_type"] = entry["change_type"].value
    return json.dumps(data)


def _walkthrough(data: dict[str, Any] | None) -> WalkthroughResult | None:
    if data is None:
        return None
    effort = data.get("effort")
    score = data.get("confidence_score")
    return WalkthroughResult(
        summary=data.get("summary", ""),
        file_changes=[
            WalkthroughFileEntry(**{**entry, "change_type": FileChangeType(entry["change_type"])})
            for entry in data.get("file_changes", [])
        ],
        effort=WalkthroughEffort(**effort) if effort else None,
        confidence_score=WalkthroughConfidenceScore(**score) if score else None,
        sequence_diagram=data.get("sequence_diagram"),
    )


def load_result(text: str) -> ReviewResult | None:
    """The stored review, or None when there is none or it cannot be read."""
    if not text:
        return None
    try:
        data = json.loads(text)
        if not isinstance(data, dict):
            return None
        decision_review = data.get("decision_review")
        if decision_review:
            # An older release kept an unposted review to repeat its decision
            # check. It is reviewed again, so it posts like any other.
            decision_review.pop("recheck", None)
            if decision_review.pop("only_incomplete", False):
                return None
        return ReviewResult(
            comments=[
                ReviewComment(**{**c, "severity": Severity(int(c["severity"]))})
                for c in data.get("comments", [])
            ],
            key_issues=[KeyIssue(**k) for k in data.get("key_issues", [])],
            summary=data.get("summary", ""),
            pr_summary_block=data.get("pr_summary_block", ""),
            reviewed_files=int(data.get("reviewed_files", 0)),
            skipped_reason=data.get("skipped_reason"),
            token_usage=dict(data.get("token_usage", {})),
            walkthrough=_walkthrough(data.get("walkthrough")),
            thread_decisions=[ThreadDecision(**t) for t in data.get("thread_decisions", [])],
            reviewed_paths=list(data.get("reviewed_paths", [])),
            skipped_paths=list(data.get("skipped_paths", [])),
            total_paths=list(data.get("total_paths", [])),
            actual_models=list(data.get("actual_models", [])),
            decisions_section=data.get("decisions_section", ""),
            required_check_incomplete=data.get("required_check_incomplete", False),
            decision_review=DecisionReviewReceipt(**decision_review) if decision_review else None,
            decision_settlements=[
                DecisionSettlement(**item) for item in data.get("decision_settlements", [])
            ],
        )
    except (ValueError, TypeError, KeyError):
        return None
