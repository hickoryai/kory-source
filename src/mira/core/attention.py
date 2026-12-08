"""HUMAN ATTENTION findings are information notes.

A person cannot answer a review comment in a way the reviewer reads back,
so a finding that wants a human decision must not hold up a merge. It is
posted as a note that says it does not block. It is never a Blocker and
never a Key Issue. A finding that asks a person to add, choose, set or
introduce a cap or a limit is not posted at all. A finding that only
mentions a limit, such as a db_max_connections setting, stays a note.
"""

from __future__ import annotations

import re
from dataclasses import replace

from mira.models import KeyIssue, ReviewComment, Severity

_ATTENTION = re.compile(r"HUMAN ATTENTION", re.IGNORECASE)
_LIMIT = (
    r"(?:caps?|capped|capping|limits?|limited|limiting|maximums?|max|ceiling|"
    r"truncat\w*|upper bound)"
)
_ASK = (
    r"(?:add|adds|added|adding|choose|chooses|choosing|chose|chosen|set|sets|setting|"
    r"pick|picks|picked|picking|introduce|introduces|introduced|introducing|"
    r"impose|imposes|imposed|imposing)"
)
_ASKS_FOR_LIMIT = (
    re.compile(rf"\b{_ASK}\b.*\b{_LIMIT}\b", re.IGNORECASE),
    re.compile(r"\bbe\s+(?:capped|limited|truncated)\b", re.IGNORECASE),
)
_SENTENCE_END = re.compile(r"(?<=[.!?;])\s+|\n+")


def _texts(comment: ReviewComment) -> tuple[str, ...]:
    return (comment.title or "", comment.body or "", comment.agent_prompt or "")


def needs_attention(comment: ReviewComment) -> bool:
    """True when the finding asks for a human decision."""
    return any(_ATTENTION.search(text) for text in _texts(comment))


def asks_for_a_limit(comment: ReviewComment) -> bool:
    """A human-decision finding that asks a person to add or choose a cap or limit.

    The ask and the limit word must sit in the same sentence. Only mentioning
    a limit is not enough: "remove the unused db_max_connections override" or
    "deliver the event at most once" is a real decision note.
    """
    if not needs_attention(comment):
        return False
    return any(
        pattern.search(sentence)
        for text in _texts(comment)
        for sentence in _SENTENCE_END.split(text)
        for pattern in _ASKS_FOR_LIMIT
    )


def attention_as_notes(
    comments: list[ReviewComment], key_issues: list[KeyIssue]
) -> tuple[list[ReviewComment], list[KeyIssue]]:
    """Turn HUMAN ATTENTION findings into non-blocking notes.

    The finding drops to the lowest severity and loses its suggestion. A
    finding that asks someone to add or choose a cap or limit is dropped. Key Issues that carry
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
