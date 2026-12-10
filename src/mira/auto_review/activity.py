"""Dashboard records for a posted automatic review.

The Activity and PR review pages read ``review_events`` and
``review_comments`` from the repository's index store, and ``review-rest``
reads ``pr_review_progress``. ``ReviewEngine.review_pr`` writes them for the
legacy reviewer; the automatic reviewer writes them here, once per posted
request. ``IndexStore.open`` creates the store when the repository has never
been indexed, so every repository gets its record.
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any

from mira.models import PRInfo, ReviewResult, Severity

logger = logging.getLogger(__name__)


def changed_lines(diff_text: str) -> int:
    """Added plus removed lines inside hunks.

    The ``---``/``+++`` file headers come before a file's first ``@@`` and are
    not counted; a removed line whose text starts with ``-- `` still is.
    """
    count = 0
    in_hunk = False
    for line in diff_text.splitlines():
        if line.startswith("diff --git "):
            in_hunk = False
        elif line.startswith("@@"):
            in_hunk = True
        elif in_hunk and line.startswith(("+", "-")):
            count += 1
    return count


def record_posted_review(
    req: Any,
    pr_info: PRInfo,
    result: ReviewResult,
    *,
    lines_changed: int = 0,
) -> int | None:
    """Write the review event, its comments, and PR progress. Never raises.

    Returns the review event id, or None when it could not be written.
    """
    from mira.index.store import IndexStore

    comments = result.comments
    try:
        store = IndexStore.open(req.owner, req.repo, platform=req.platform)
    except Exception:
        logger.warning("auto review: index store unavailable request=%s", req.id, exc_info=True)
        return None
    try:
        started = float(req.started_at or 0)
        event = store.record_review(
            pr_number=req.pr_number,
            pr_title=pr_info.title or req.title,
            pr_url=pr_info.url,
            comments_posted=len(comments),
            blockers=sum(1 for c in comments if c.severity == Severity.BLOCKER),
            warnings=sum(1 for c in comments if c.severity == Severity.WARNING),
            suggestions=sum(
                1 for c in comments if c.severity in (Severity.SUGGESTION, Severity.NITPICK)
            ),
            files_reviewed=result.reviewed_files,
            lines_changed=lines_changed,
            tokens_used=int(result.token_usage.get("total_tokens", 0)),
            duration_ms=int(max(0.0, time.time() - started) * 1000) if started else 0,
            categories=",".join(sorted({c.category for c in comments if c.category})),
            author=pr_info.author,
            author_avatar_url=pr_info.author_avatar_url,
            reviewed_paths=json.dumps(result.reviewed_paths or []),
        )
        if comments:
            store.add_review_comments(
                event.id,
                req.pr_number,
                pr_info.url,
                [
                    {
                        "path": c.path,
                        "line": c.line,
                        "severity": c.severity.name.lower(),
                        "category": c.category,
                        "title": c.title,
                        "body": c.body,
                        "github_comment_id": 0,
                    }
                    for c in comments
                ],
            )
    except Exception:
        logger.warning("auto review: review event not recorded request=%s", req.id, exc_info=True)
        return None
    finally:
        store.close()
    _record_progress(req, result)
    logger.info("auto review: recorded review event %s request=%s", event.id, req.id)
    return int(event.id)


def _record_progress(req: Any, result: ReviewResult) -> None:
    """Merge this review's paths into the PR's progress, as the legacy reviewer does."""
    try:
        from mira.dashboard.api import _app_db
        from mira.dashboard.db import PRReviewProgress

        prior = _app_db.get_pr_review_progress(
            req.owner, req.repo, req.pr_number, platform=req.platform
        )
        reviewed = (set(prior.reviewed_paths) if prior else set()) | set(result.reviewed_paths)
        skipped = ((set(prior.skipped_paths) if prior else set()) | set(result.skipped_paths)) - (
            reviewed
        )
        _app_db.upsert_pr_review_progress(
            PRReviewProgress(
                owner=req.owner,
                repo=req.repo,
                pr_number=req.pr_number,
                total_paths=result.total_paths or sorted(reviewed | skipped),
                reviewed_paths=sorted(reviewed),
                skipped_paths=sorted(skipped),
                chunk_index=(prior.chunk_index + 1) if prior else 1,
            ).within_total(),
            platform=req.platform,
        )
    except Exception:
        logger.warning("auto review: PR progress not recorded request=%s", req.id, exc_info=True)
