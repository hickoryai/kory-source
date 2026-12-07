"""Drop description-versus-diff completeness claims from an incremental review.

A follow-up round shows only the changes since the last reviewed version.
A sentence that treats that delta as the whole pull request, and says the
description's work is missing from it, is removed before anything is posted.
A full-diff review does not call this. Callers decide which round it is.
"""

from __future__ import annotations

import logging
import re
from dataclasses import replace

from mira.models import KeyIssue, ReviewComment, WalkthroughResult

# The description side of the claim. "the description" is the pull request
# description in this prompt, which is the only description the model is given.
_DESCRIBED = re.compile(
    r"\b(?:pull request description|pr description|the description|"
    r"described work|described tests|description promises|description promised)\b",
    re.IGNORECASE,
)

# The absence side. A defect that is simply "missing" does not match.
_ABSENT = re.compile(
    r"\b(?:missing from (?:this |the )?diff|never pushed|"
    r"not in (?:this |the )?diff|"
    r"(?:was|were) not pushed|(?:was|were) never pushed|not been pushed|"
    r"(?:does not|doesn't|do not|don't) match (?:this |the )?diff|"
    r"not included in (?:this |the )?diff|"
    r"absent from (?:this |the )?diff)\b",
    re.IGNORECASE,
)

_FENCE = re.compile(r"```.*?```", re.DOTALL)
_SPLIT = re.compile(r"((?<=[.!?])\s+|\n+)")


def _mask_fences(text: str) -> tuple[str, list[str]]:
    fences: list[str] = []

    def _hold(match: re.Match[str]) -> str:
        fences.append(match.group(0))
        return f"\x00FENCE{len(fences) - 1}\x00"

    return _FENCE.sub(_hold, text), fences


def _unmask(text: str, fences: list[str]) -> str:
    def _restore(match: re.Match[str]) -> str:
        return fences[int(match.group(1))]

    return re.sub(r"\x00FENCE(\d+)\x00", _restore, text)


def _is_claim(sentence: str) -> bool:
    return _DESCRIBED.search(sentence) is not None and _ABSENT.search(sentence) is not None


def _tidy(text: str) -> str:
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def strip_description_completeness(text: str | None) -> str:
    """Remove description-versus-diff completeness sentences.

    Leave every other sentence unchanged. ``None`` becomes an empty string.
    Text that has no such sentence is returned unchanged, including its
    spacing.
    """
    if not text:
        return "" if text is None else text
    protected, fences = _mask_fences(text)
    parts = _SPLIT.split(protected)
    kept: list[str] = []
    dropped = False
    index = 0
    while index < len(parts):
        chunk = parts[index]
        separator = parts[index + 1] if index + 1 < len(parts) else ""
        if chunk.strip() and _is_claim(chunk):
            dropped = True
            index += 2
            continue
        kept.append(chunk)
        if separator:
            kept.append(separator)
        index += 2
    if not dropped:
        return text
    return _tidy(_unmask("".join(kept), fences))


def scrub_comment(comment: ReviewComment) -> ReviewComment | None:
    """Return the comment without completeness claims, or None to drop it."""
    title = strip_description_completeness(comment.title)
    body = strip_description_completeness(comment.body)
    prompt = strip_description_completeness(comment.agent_prompt or "")
    suggestion = (
        strip_description_completeness(comment.suggestion)
        if comment.suggestion
        else comment.suggestion
    )
    had_body = bool((comment.body or "").strip())
    had_prose = had_body or bool((comment.agent_prompt or "").strip())
    if had_body and not body.strip():
        return None
    if had_prose and not (body.strip() or prompt.strip()):
        return None
    if not any(part.strip() for part in (title, body, prompt)):
        return None
    if (
        title == comment.title
        and body == comment.body
        and prompt == (comment.agent_prompt or "")
        and (suggestion or "") == (comment.suggestion or "")
    ):
        return comment
    return replace(
        comment,
        title=title,
        body=body,
        agent_prompt=prompt or None,
        suggestion=suggestion or None,
    )


def scrub_key_issue(issue: KeyIssue) -> KeyIssue | None:
    """Return the key issue without a completeness claim, or None to drop it."""
    text = strip_description_completeness(issue.issue)
    if not text.strip():
        return None
    if text == issue.issue:
        return issue
    return replace(issue, issue=text)


def scrub_walkthrough(walkthrough: WalkthroughResult | None) -> WalkthroughResult | None:
    """Remove completeness claims from walkthrough prose. Keep the file list."""
    if walkthrough is None:
        return None
    summary = strip_description_completeness(walkthrough.summary)
    changed = summary != walkthrough.summary
    files = []
    for entry in walkthrough.file_changes:
        description = strip_description_completeness(entry.description)
        if description != entry.description:
            changed = True
            entry = replace(entry, description=description)
        files.append(entry)
    confidence = walkthrough.confidence_score
    if confidence is not None:
        label = strip_description_completeness(confidence.label)
        reason = strip_description_completeness(confidence.reason)
        if label != confidence.label or reason != confidence.reason:
            changed = True
            confidence = replace(confidence, label=label, reason=reason)
    if not changed:
        return walkthrough
    return replace(
        walkthrough,
        summary=summary,
        file_changes=files,
        confidence_score=confidence,
    )


def scrub_delta_findings(
    all_comments: list[ReviewComment], all_key_issues: list[KeyIssue], summaries: list[str]
) -> tuple[list[ReviewComment], list[KeyIssue], list[str]]:
    """Keep only findings that stay within the scope of an incremental diff."""
    kept_comments = []
    dropped_comments = 0
    for comment in all_comments:
        scrubbed = scrub_comment(comment)
        if scrubbed is None:
            dropped_comments += 1
            continue
        kept_comments.append(scrubbed)
    if dropped_comments:
        logging.getLogger(__name__).info(
            "Dropped %d incremental completeness comment(s)",
            dropped_comments,
        )
    all_comments = kept_comments
    kept_issues: list[KeyIssue] = []
    for issue in all_key_issues:
        kept_issue = scrub_key_issue(issue)
        if kept_issue is not None:
            kept_issues.append(kept_issue)
    all_key_issues = kept_issues
    summaries = [
        text
        for text in (strip_description_completeness(part) for part in summaries)
        if text.strip()
    ]

    return all_comments, all_key_issues, summaries
