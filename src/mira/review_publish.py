"""The one route that renders and publishes a pull request review.

Every review that reaches a pull request goes through ``publish_review``:
the automatic gate and opinion reviews (``auto_review.poster``), and
``ReviewEngine.review_pr`` (the CLI and the platform webhook handlers).
``render_review`` builds the one review body and calls ``finish_review``
itself, so the confidence the body shows is computed from the very findings
it carries. Providers only transport a ``RenderedReview``; none of them
builds a review body. ``tests/test_review_route.py`` fails when a
second route appears.
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from mira.core.review_finish import finish_review
from mira.llm.model_name import append_model_footer
from mira.models import (
    PR_SUMMARY_END,
    PR_SUMMARY_HEADING,
    PR_SUMMARY_START,
    WALKTHROUGH_MARKER,
    OverlapFinding,
    PRInfo,
    ReviewComment,
    ReviewResult,
    build_review_stats,
)
from mira.platforms.repository_work import check_webhook_work
from mira.providers.formatting import REVIEW_SUMMARY_HEADING, format_comment_body, format_key_issues
from mira.providers.review_anchors import unanchored_section
from mira.review_text import any_ci_config, strip_check_status

logger = logging.getLogger(__name__)

# The confidence field exactly as ``WalkthroughResult.to_markdown`` renders it:
# the score and a matching row of filled and empty circles. Text the model
# wrote ("Confidence: 5/5" in a summary or finding) never matches it.
_CONFIDENCE_FIELD = re.compile(
    r"<summary><b>Confidence: ([0-5])/5</b> &nbsp; ([\u25c9]*)([\u25cb]*) &nbsp;"
)


def walkthrough_confidence(body: str) -> int:
    """The score of the one walkthrough confidence field in ``body``, else 0.

    Only the walkthrough section (after ``WALKTHROUGH_MARKER``) is read. A
    body with no marker or more than one (model text can carry a forged one),
    a field whose circles disagree with its score, or more than one field
    cannot be verified and gives 0.
    """
    if body.count(WALKTHROUGH_MARKER) != 1:
        return 0
    at = body.find(WALKTHROUGH_MARKER)
    found = [
        int(m.group(1))
        for m in _CONFIDENCE_FIELD.finditer(body, at)
        if len(m.group(2)) == int(m.group(1)) and len(m.group(2)) + len(m.group(3)) == 5
    ]
    return found[0] if len(found) == 1 else 0


def build_walkthrough_extras(
    pr_info: PRInfo,
    result: ReviewResult,
    existing_issues: int,
    overlaps: list[OverlapFinding],
    *,
    include_blast_radius: bool,
    index_was_empty: bool,
) -> dict:
    """Build the sections the publisher adds to an engine walkthrough."""
    cross_repo_blast: list[dict] | None = None
    if include_blast_radius:
        try:
            from mira.index.review_relationships import review_blast_radius

            cross_repo_blast = review_blast_radius(pr_info) or None
        except Exception:
            pass

    return {
        "review_stats": build_review_stats(result.comments),
        "existing_issues": existing_issues,
        "blast_radius": cross_repo_blast,
        "reviewed_files": result.reviewed_files,
        "total_comments": len(result.comments),
        "skipped_paths": result.skipped_paths or None,
        "total_paths": result.total_paths or None,
        "index_was_empty": index_was_empty,
        "dashboard_url": os.environ.get("MIRA_DASHBOARD_URL", ""),
        "overlaps": overlaps or None,
    }


@dataclass(frozen=True)
class PublishOptions:
    """How one review is labelled and where it lands.

    ``heading`` opens the body: the automatic reviewer's head preamble, or the
    review summary heading. ``commit_sha`` is the reviewed head; every
    provider anchors the review to it, never to whatever commit is latest.
    ``walkthrough_extras`` are extra ``WalkthroughResult.to_markdown`` sections
    (blast radius, overlaps, review stats). ``pr_summary_mode`` is the
    ``review.pr_summary`` setting for the description summary block.
    """

    bot_name: str = "kory-source"
    heading: str = REVIEW_SUMMARY_HEADING
    comment_prefix: str = ""
    footer_suffix: str = ""
    commit_sha: str = ""
    require_current_head: bool = False
    walkthrough_extras: Mapping[str, Any] = field(default_factory=dict)
    pr_summary_mode: str = "disable"


@dataclass(frozen=True)
class RenderedComment:
    """One inline comment: its index in ``ReviewResult.comments`` and its text."""

    index: int
    comment: ReviewComment
    body: str


@dataclass(frozen=True)
class RenderedReview:
    """Everything a provider posts. Providers add nothing to it.

    ``body`` carries the findings that could not be anchored.
    ``body_with_all_findings`` carries every finding, for a provider that
    must fall back to a body-only review on the same commit.
    """

    body: str
    body_with_all_findings: str
    inline: tuple[RenderedComment, ...]
    comment_count: int
    commit_sha: str
    require_current_head: bool
    confidence: int

    @property
    def is_empty(self) -> bool:
        return not self.inline and not self.body.strip()


@dataclass(frozen=True)
class PublishedReview:
    rendered: RenderedReview
    review_id: int
    # Provider comment ids aligned to ``ReviewResult.comments`` (0 = unknown).
    comment_ids: list[int]


def _summary(result: ReviewResult) -> str:
    return strip_check_status(
        result.summary or "",
        keep_file_defects=any_ci_config(c.path for c in result.comments)
        or (
            result.walkthrough is not None
            and any_ci_config(fc.path for fc in result.walkthrough.file_changes)
        ),
    )


def _walkthrough(result: ReviewResult, options: PublishOptions) -> str:
    if result.walkthrough is None:
        return ""
    try:
        return result.walkthrough.to_markdown(
            bot_name=options.bot_name, **dict(options.walkthrough_extras)
        )
    except Exception:
        logger.warning("review walkthrough markdown skipped", exc_info=True)
        return ""


def render_review(
    result: ReviewResult, diff_text: str | None, options: PublishOptions
) -> RenderedReview:
    """Finish ``result`` and render the one review body and its inline comments.

    ``diff_text`` is the pull request diff at the reviewed head. Comments
    outside it go in the body; with no diff every comment stays inline.
    """
    finished = finish_review(result, diff_text)
    parts = [options.heading]
    if result.decisions_section:
        parts.append(result.decisions_section)
    summary = _summary(result)
    if summary:
        parts.append(summary)
    if result.key_issues:
        parts.append(format_key_issues(result.key_issues).strip())
    walkthrough_md = _walkthrough(result, options)
    parts.append(walkthrough_md)
    base = "\n\n".join(part for part in parts if part and part.strip())

    def compose(in_body: list[ReviewComment]) -> str:
        section = unanchored_section(in_body, options.bot_name, options.commit_sha)
        body = "\n\n".join(part for part in (base, section) if part.strip())
        body = append_model_footer(body, result.actual_models)
        if options.footer_suffix:
            body += f"  \n{options.footer_suffix}"
        return body

    inline: list[RenderedComment] = []
    for index in finished.inline:
        comment = result.comments[index]
        text = format_comment_body(comment, bot_name=options.bot_name, head_sha=options.commit_sha)
        if not text.strip():
            continue
        if options.comment_prefix:
            text = f"{options.comment_prefix}\n\n{text}"
        inline.append(RenderedComment(index, comment, text))

    body = compose(finished.unanchored_comments)
    # The clamped score, and only when the walkthrough rendered that field.
    shown = walkthrough_confidence(walkthrough_md)
    confidence = finished.confidence if shown and shown == finished.confidence else 0
    return RenderedReview(
        body=body,
        body_with_all_findings=compose(list(result.comments)),
        inline=tuple(inline),
        comment_count=len(result.comments),
        commit_sha=options.commit_sha,
        require_current_head=options.require_current_head,
        confidence=confidence,
    )


def compose_pr_description(current_body: str, summary_block: str, mode: str) -> str:
    """Build the new PR/MR description body from the summary block and mode.

    append: preserve existing body; insert/replace the marked summary block
            (idempotent across re-reviews — only the block between the markers
            is swapped, author content before/after is kept).
    replace: the summary block becomes the entire body.
    """
    if mode == "replace":
        return summary_block
    # Only treat the markers as a block boundary when START exists and a
    # following END terminates it. A lone START or a lone/orphan END (e.g.
    # END authored before START) falls back to append-at-end, keeping
    # re-reviews idempotent.
    start_pos = current_body.find(PR_SUMMARY_START)
    end_pos = current_body.find(PR_SUMMARY_END, start_pos) if start_pos != -1 else -1
    if end_pos != -1:
        before = current_body[:start_pos]
        after = current_body[end_pos + len(PR_SUMMARY_END) :]
        rebuilt = before.rstrip() + "\n\n" + summary_block
        if after.strip():
            rebuilt += "\n\n" + after.strip()
        return rebuilt.strip()
    if current_body.strip():
        return current_body.rstrip() + "\n\n" + summary_block
    return summary_block


async def _update_description(
    provider: Any, pr_info: PRInfo, result: ReviewResult, mode: str
) -> None:
    if mode == "disable" or not result.pr_summary_block:
        return
    try:
        block = f"{PR_SUMMARY_START}\n{PR_SUMMARY_HEADING}\n\n{result.pr_summary_block}\n{PR_SUMMARY_END}"
        current = await provider.get_pr_description(pr_info)
        check_webhook_work()
        await provider.update_pr_description(pr_info, compose_pr_description(current, block, mode))
    except Exception as exc:
        logger.warning("Failed to update PR description summary: %s", exc)


async def publish_review(
    provider: Any,
    pr_info: PRInfo,
    result: ReviewResult,
    diff_text: str | None,
    options: PublishOptions,
    *,
    rendered: RenderedReview | None = None,
) -> PublishedReview:
    """Render (unless ``rendered`` is given) and post one review.

    The only caller of a provider's ``post_review``. Provider errors propagate
    so the caller decides whether to retry. A description summary block is
    written after the review, and its failure never fails the review.
    """
    if rendered is None:
        rendered = render_review(result, diff_text, options)
    comment_ids: list[int] = [0] * rendered.comment_count
    review_id = 0
    if not rendered.is_empty:
        check_webhook_work()
        comment_ids = list(await provider.post_review(pr_info, rendered) or comment_ids)
        review_id = int(getattr(provider, "last_review_id", 0) or 0)
    await _update_description(provider, pr_info, result, options.pr_summary_mode)
    return PublishedReview(rendered, review_id, comment_ids)
