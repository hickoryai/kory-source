"""Build the ``RenderedReview`` a provider's ``post_review`` transports.

Provider tests post through the shared renderer, the same as production.
"""

from __future__ import annotations

from mira.models import ReviewResult
from mira.providers.formatting import REVIEW_SUMMARY_HEADING
from mira.review_publish import PublishOptions, RenderedReview, render_review


def rendered(
    result: ReviewResult,
    *,
    bot_name: str = "miracodeai",
    commit_sha: str = "",
    heading: str = REVIEW_SUMMARY_HEADING,
    comment_prefix: str = "",
    footer_suffix: str = "",
    require_current_head: bool = False,
    diff_text: str | None = None,
) -> RenderedReview:
    return render_review(
        result,
        diff_text,
        PublishOptions(
            bot_name=bot_name,
            heading=heading,
            comment_prefix=comment_prefix,
            footer_suffix=footer_suffix,
            commit_sha=commit_sha,
            require_current_head=require_current_head,
        ),
    )
