"""Frozen review entry points and model attribution."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

from mira.models import PRInfo, ReviewResult, UnresolvedThread, WalkthroughResult

if TYPE_CHECKING:
    from mira.core.engine import ReviewEngine


async def review_snapshot(
    self: ReviewEngine,
    pr_info: PRInfo,
    diff_text: str,
    *,
    team_conventions: str = "",
    extra_custom_rules: list[dict[str, str]] | None = None,
    previous_result: ReviewResult | None = None,
    full_diff_text: str = "",
    incremental: bool = False,
) -> ReviewResult:
    """Review one frozen diff. Posts nothing and records no review history."""
    self._pr_info = pr_info
    self._repository_review_base = pr_info.base_sha or pr_info.base_branch
    return await self._review_diff_internal(
        diff_text,
        pr_title=pr_info.title,
        pr_description=pr_info.description,
        team_conventions=team_conventions,
        extra_custom_rules=extra_custom_rules,
        previous_result=previous_result,
        full_diff_text=full_diff_text,
        incremental=incremental,
    )


async def _review_diff_internal(
    self: ReviewEngine,
    diff_text: str,
    pr_title: str = "",
    pr_description: str = "",
    existing_comments: list[UnresolvedThread] | None = None,
    on_walkthrough_ready: Callable[[WalkthroughResult | None], Awaitable[None]] | None = None,
    review_round: int = 1,
    resolved_threads: list[dict] | None = None,
    team_conventions: str = "",
    extra_custom_rules: list[dict[str, str]] | None = None,
    previous_result: ReviewResult | None = None,
    full_diff_text: str = "",
    incremental: bool = False,
) -> ReviewResult:
    """Run the review and keep the seat-reported models that produced it."""
    from mira.llm.model_name import stop_model_watch, watch_actual_models

    collected: list[str] = []
    token = watch_actual_models(collected)
    try:
        result = await self._review_diff_pipeline(
            diff_text,
            pr_title=pr_title,
            pr_description=pr_description,
            existing_comments=existing_comments,
            on_walkthrough_ready=on_walkthrough_ready,
            review_round=review_round,
            resolved_threads=resolved_threads,
            team_conventions=team_conventions,
            extra_custom_rules=extra_custom_rules,
            previous_result=previous_result,
            full_diff_text=full_diff_text,
            incremental=incremental,
        )
    finally:
        stop_model_watch(token)
    result.actual_models = list(
        dict.fromkeys((previous_result.actual_models if previous_result else []) + collected)
    )
    return result
