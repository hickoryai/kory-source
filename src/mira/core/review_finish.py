"""The one step that finishes a review result before it is read or posted.

Every review route calls ``finish_review`` after its last change to the
findings, and the publisher (``mira.review_publish``) calls it again while it
renders. It is idempotent, so a second call changes nothing.

Rules it applies, the same for every review:

* The walkthrough confidence never claims more than the findings allow: any
  Blocker holds it at 2 or below, three or more Warnings at 3 or below. The
  score is rated before the findings exist, so it is only ever lowered.
* A finding a person must decide (``decision_required``) is a Blocker with no
  exempt wording, and one with no diff line is moved onto the nearest changed
  line, naming its true place (``mira.registry.required_decisions``).
* A comment that cannot be anchored to a right-side line of the pull request
  diff is never dropped. It is listed as unanchored and the publisher puts it
  in the review body, so a finding cannot vanish and lift the score.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from mira.models import ReviewComment, ReviewResult, Severity, WalkthroughResult

logger = logging.getLogger(__name__)

BLOCKER_CEILING = 2
WARNING_CEILING = 3
WARNINGS_FOR_CEILING = 3


@dataclass(frozen=True)
class FinishedReview:
    """A finished result and how its comments split between inline and body."""

    result: ReviewResult
    inline: tuple[int, ...]
    unanchored: tuple[int, ...]

    @property
    def inline_comments(self) -> list[ReviewComment]:
        return [self.result.comments[i] for i in self.inline]

    @property
    def unanchored_comments(self) -> list[ReviewComment]:
        return [self.result.comments[i] for i in self.unanchored]

    @property
    def confidence(self) -> int:
        """The score the review shows, or 0 when it shows none."""
        walkthrough = self.result.walkthrough
        if walkthrough is None or walkthrough.confidence_score is None:
            return 0
        return int(walkthrough.confidence_score.score)


def clamp_confidence(walkthrough: WalkthroughResult, comments: list[ReviewComment]) -> None:
    """Lower the walkthrough confidence to what the findings allow. Never raises it."""
    cs = walkthrough.confidence_score
    if cs is None:
        return

    blockers = sum(1 for c in comments if c.severity == Severity.BLOCKER)
    warnings = sum(1 for c in comments if c.severity == Severity.WARNING)
    original = cs.score

    if blockers > 0 and cs.score > BLOCKER_CEILING:
        cs.score = BLOCKER_CEILING
        cs.label = "Do not merge"
        cs.reason = (
            f"Found {blockers} blocker{'s' if blockers != 1 else ''} "
            "that must be fixed before merge."
        )
    elif warnings >= WARNINGS_FOR_CEILING and cs.score > WARNING_CEILING:
        cs.score = WARNING_CEILING
        cs.label = "Needs review"
        cs.reason = f"Found {warnings} warnings that need attention before merge."

    if cs.score != original:
        logger.info(
            "Clamped walkthrough confidence from %d to %d (%d blocker(s), %d warning(s))",
            original,
            cs.score,
            blockers,
            warnings,
        )


def finish_review(result: ReviewResult, diff_text: str | None = None) -> FinishedReview:
    """Finish ``result`` in place and split its comments for posting.

    ``diff_text`` is the pull request diff the comments must anchor to. With
    no diff, or one that cannot be read, every comment stays inline.
    """
    from mira.providers.review_anchors import can_anchor, right_side_ranges
    from mira.registry.required_decisions import finish_required

    ranges = right_side_ranges(diff_text) if diff_text is not None else None
    result.comments[:] = finish_required(result.comments, ranges)

    if result.walkthrough is not None:
        clamp_confidence(result.walkthrough, result.comments)

    inline: list[int] = []
    unanchored: list[int] = []
    for index, comment in enumerate(result.comments):
        if ranges is not None and not can_anchor(comment, ranges):
            unanchored.append(index)
        else:
            inline.append(index)
    if unanchored:
        logger.info(
            "%d comment(s) outside the diff go in the review body: %s",
            len(unanchored),
            ", ".join(f"{c.path}:{c.line}" for c in (result.comments[i] for i in unanchored)),
        )
    return FinishedReview(result, tuple(inline), tuple(unanchored))
