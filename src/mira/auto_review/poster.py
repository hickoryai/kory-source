"""The only GitHub write on the secondary-review path.

One ``COMMENT`` review, anchored to the frozen head. The body and every
inline comment carry the secondary-reviewer label and that sha. A second
call for a head that already posted returns the existing review id.
"""

from __future__ import annotations

import logging
from contextvars import ContextVar
from typing import Any

from mira.auto_review.config import REVIEW_EVENT, review_preamble
from mira.auto_review.reviewer_routing import ReviewerRouting
from mira.auto_review.store import AutoReviewStore
from mira.exceptions import StaleReviewError
from mira.models import PRInfo, ReviewResult
from mira.providers.formatting import format_key_issues
from mira.review_text import any_ci_config, strip_check_status

logger = logging.getLogger(__name__)
review_routing_context: ContextVar[ReviewerRouting | None] = ContextVar(
    "auto_review_routing", default=None
)


def _review_body(result: ReviewResult, head_sha: str, role: str) -> str:
    parts = [review_preamble(head_sha, role)]
    if result.decisions_section:
        parts.append(result.decisions_section)
    summary = strip_check_status(
        result.summary or "",
        keep_file_defects=any_ci_config(c.path for c in result.comments)
        or (
            result.walkthrough is not None
            and any_ci_config(fc.path for fc in result.walkthrough.file_changes)
        ),
    )
    if summary:
        parts.append(summary)
    if result.key_issues:
        parts.append(format_key_issues(result.key_issues).strip())
    if result.walkthrough is not None:
        try:
            parts.append(result.walkthrough.to_markdown(bot_name="kory-source"))
        except Exception:
            logger.warning("auto review: walkthrough markdown skipped", exc_info=True)
    return "\n\n".join(part for part in parts if part)


def _routing_footer(routing: dict[str, Any] | None) -> str:
    if routing is None:
        return ""
    detected = ", ".join(routing["detected_companies"]) or "unknown"
    preference = " then ".join(routing["preference"])
    return (
        f"Code families: {detected}  \n"
        f"Requested preference: {preference}  \n"
        f"Fallback: {routing['fallback']}"
    )


async def post_secondary_review(
    provider: object,
    pr_info: PRInfo,
    result: ReviewResult,
    head_sha: str,
    role: str = "opinion",
    routing: dict[str, Any] | None = None,
) -> int:
    """Post the frozen review. The provider must accept ``commit_sha``."""
    if REVIEW_EVENT != "COMMENT":
        raise RuntimeError("secondary review event must stay COMMENT")
    preamble = review_preamble(head_sha, role)
    review_id_list = await provider.post_review(  # type: ignore[attr-defined]
        pr_info,
        result,
        bot_name="kory-source",
        commit_sha=head_sha,
        review_body=_review_body(result, head_sha, role),
        review_footer_suffix=_routing_footer(routing),
        comment_prefix=preamble,
        require_current_head=True,
    )
    _ = review_id_list
    return int(getattr(provider, "last_review_id", 0) or 0)


def actual_models_from_work(store: AutoReviewStore, request_id: str) -> list[str]:
    """Models the seat reported on answers that produced review text.

    ``work.model`` is the requested id and is not used. Close calls, failures,
    and an ``unknown`` report contribute nothing.
    """
    models: list[str] = []
    for work in store.work_for_request(request_id):
        if work.is_close or work.state != "answered" or work.error_code:
            continue
        if not work.text.strip():
            continue
        actual = work.actual_model.strip()
        if not actual or actual.lower() == "unknown":
            continue
        if actual not in models:
            models.append(actual)
    return models


async def post_if_current(
    store: AutoReviewStore,
    request_id: str,
    provider: object,
    pr_info: PRInfo,
    result: ReviewResult,
    head_sha: str,
) -> int | None:
    """Post at most once. Superseded and already-posted heads do not write again."""
    existing = store.get(request_id)
    if existing is None:
        return None
    if existing.state == "posted" and existing.posted_review_id not in {"", "pending"}:
        return int(existing.posted_review_id or 0)
    if not store.begin_post(request_id):
        return None
    result.actual_models = list(
        dict.fromkeys(result.actual_models + actual_models_from_work(store, request_id))
    )
    preference = review_routing_context.get()
    routing = preference.audit(result.actual_models) if preference else None
    try:
        review_id = await post_secondary_review(
            provider, pr_info, result, head_sha, existing.role or "opinion", routing
        )
    except StaleReviewError:
        store.cancel_post(request_id)
        return None
    except Exception as exc:
        store.mark_skipped(request_id, "post_failed", str(exc))
        raise
    store.mark_posted(request_id, review_id, routing)
    return review_id
