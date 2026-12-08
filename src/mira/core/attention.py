"""HUMAN ATTENTION findings are information notes.

A person cannot answer a review comment in a way the reviewer reads back,
so a finding that wants a human decision must not hold up a merge. It is
posted as a note that says it does not block. It is never a Blocker and
never a Key Issue. A finding that asks a person to pick a cap or a limit is
not posted at all.
"""

from __future__ import annotations

import re
from dataclasses import replace

from mira.models import KeyIssue, ReviewComment, Severity

_ATTENTION = re.compile(r"HUMAN ATTENTION", re.IGNORECASE)
_LIMIT_WORDS = re.compile(
    r"\b(?:caps?|capped|capping|limits?|limiting|maximum|max|ceiling|"
    r"truncat\w*|at most|no more than|upper bound)\b",
    re.IGNORECASE,
)


def _texts(comment: ReviewComment) -> tuple[str, ...]:
    return (comment.title or "", comment.body or "", comment.agent_prompt or "")


def needs_attention(comment: ReviewComment) -> bool:
    """True when the finding asks for a human decision."""
    return any(_ATTENTION.search(text) for text in _texts(comment))


def asks_for_a_limit(comment: ReviewComment) -> bool:
    """A human-decision finding that asks a person to choose a cap or limit."""
    return needs_attention(comment) and any(_LIMIT_WORDS.search(text) for text in _texts(comment))


def attention_as_notes(
    comments: list[ReviewComment], key_issues: list[KeyIssue]
) -> tuple[list[ReviewComment], list[KeyIssue]]:
    """Turn HUMAN ATTENTION findings into non-blocking notes.

    The finding drops to the lowest severity and loses its suggestion. A
    finding that asks for a cap or limit is dropped. Key Issues that carry
    HUMAN ATTENTION, or that point at one of these findings, are dropped.
    """
    kept: list[ReviewComment] = []
    places: set[tuple[str, int]] = set()
    for comment in comments:
        if not needs_attention(comment):
            kept.append(comment)
            continue
        places.add((comment.path, comment.line))
        if asks_for_a_limit(comment):
            continue
        kept.append(replace(comment, severity=Severity.NITPICK, suggestion=None))
    issues = [
        issue
        for issue in key_issues
        if not _ATTENTION.search(issue.issue or "") and (issue.path, issue.line) not in places
    ]
    return kept, issues
