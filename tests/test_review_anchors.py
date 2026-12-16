"""A current-head review lands even when GitHub cannot anchor a comment."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from github import GithubException

from mira.auto_review.poster import post_if_current
from mira.auto_review.store import (
    RETRYABLE_SKIP_CODES,
    UNANCHORED_POST_FAILED_CODE,
    AutoReviewStore,
)
from mira.exceptions import StaleReviewError, UnanchoredReviewError
from mira.models import ReviewComment, ReviewResult, Severity
from mira.providers.github import GitHubProvider
from mira.providers.review_anchors import (
    UNANCHORED_HEADING,
    can_anchor,
    right_side_ranges,
)
from mira.review_api.snapshot import FrozenSnapshot, PullMeta
from tests.review_render import rendered
from tests.server_db import BACKENDS, app_database

BASE = "0" * 40
HEAD = "1" * 40
NEWER = "2" * 40
# a.py: right-side lines 10-14 in one hunk, 40-41 in another.
DIFF = (
    "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n"
    "@@ -10,4 +10,5 @@\n x\n-y\n+z\n+w\n q\n r\n"
    "@@ -39,1 +40,2 @@\n s\n+t\n"
)
REJECTED = GithubException(
    422, {"message": "Unprocessable Entity", "errors": ["Line could not be resolved"]}
)


def comment(title, line, end=None, severity=Severity.WARNING, path="a.py"):
    return ReviewComment(path, line, end, severity, "bug", title, f"{title} body", 0.95)


def snapshot(head=HEAD):
    return FrozenSnapshot(
        PullMeta(
            "example",
            "project",
            1,
            "change",
            "",
            "open",
            head,
            "feature",
            "example/project",
            BASE,
            "main",
            "https://github.com/example/project/pull/1",
            "author",
            1,
        ),
        BASE,
        DIFF,
        ["a.py"],
    )


def provider_with(pull):
    provider = GitHubProvider("test-token")
    repo = MagicMock()
    repo.get_pull.return_value = pull
    client = MagicMock()
    client.get_repo.return_value = repo
    provider._make_single_post_client = lambda _token: client  # type: ignore[method-assign]
    provider._make_client = MagicMock(side_effect=AssertionError("retrying client"))  # type: ignore[method-assign]
    provider.find_review_with_marker = AsyncMock(return_value=None)  # type: ignore[method-assign]
    provider.post_commit_status = AsyncMock()  # type: ignore[method-assign]
    return provider


def live_pull(head=HEAD):
    pull = MagicMock()
    pull.head.sha = head
    pull.create_review.return_value = MagicMock(id=4321, get_comments=list)
    return pull


async def post(provider, result, *, diff_text=DIFF):
    return await provider.post_review(
        snapshot().pr_info(),
        rendered(
            result,
            bot_name="kory-source",
            commit_sha=HEAD,
            heading="**Kory Source**\n\nReviewed head `x`\nRole: gate\n\nConfidence: 3/5",
            require_current_head=True,
            diff_text=diff_text,
        ),
    )


def test_ranges_cover_right_side_hunk_lines_only():
    ranges = right_side_ranges(DIFF)
    assert ranges == {"a.py": [(10, 14), (40, 41)]}
    assert can_anchor(comment("in", 12), ranges)
    assert can_anchor(comment("multi", 10, 14), ranges)
    assert not can_anchor(comment("gap", 20), ranges)
    assert not can_anchor(comment("spans hunks", 13, 40), ranges)
    assert not can_anchor(comment("other file", 1, path="b.py"), ranges)
    assert not can_anchor(comment("file level", 0), ranges)


async def test_comment_outside_the_diff_moves_into_the_body_before_posting():
    pull = live_pull()
    provider = provider_with(pull)
    blocker = comment("Off the diff", 25, severity=Severity.BLOCKER)
    await post(provider, ReviewResult(comments=[comment("Inline", 12), blocker]))

    pull.create_review.assert_called_once()
    kwargs = pull.create_review.call_args.kwargs
    assert [c["line"] for c in kwargs["comments"]] == [12]
    body = kwargs["body"]
    assert body.startswith("**Kory Source**")
    assert "Role: gate" in body and "Confidence: 3/5" in body
    assert UNANCHORED_HEADING in body
    assert "#### `a.py` line 25" in body
    assert "Blocker" in body
    assert "Off the diff body" in body
    assert body.count("Off the diff body") == 1
    pull.create_review_comment.assert_not_called()
    assert provider.last_review_id == 4321


async def test_rejected_review_posts_again_on_the_same_commit_with_findings_in_the_body():
    pull = live_pull()
    accepted = MagicMock(id=555)
    pull.create_review.side_effect = [REJECTED, accepted]
    provider = provider_with(pull)
    result = ReviewResult(
        comments=[comment("First", 12), comment("Second", 40, 41, severity=Severity.BLOCKER)]
    )

    ids = await post(provider, result)

    assert ids == [0, 0]
    assert provider.last_review_id == 555
    first, second = pull.create_review.call_args_list
    assert len(first.kwargs["comments"]) == 2
    assert second.kwargs["commit"] is first.kwargs["commit"]
    assert second.kwargs["event"] == "COMMENT"
    assert second.kwargs["comments"] == []
    body = second.kwargs["body"]
    assert "Role: gate" in body and "Confidence: 3/5" in body
    assert "#### `a.py` line 12" in body and "#### `a.py` line 40-41" in body
    assert "First body" in body and "Second body" in body
    pull.create_review_comment.assert_not_called()
    # The head was checked before each post.
    assert pull.update.call_count == 2


async def test_second_rejection_is_an_unanchored_failure():
    pull = live_pull()
    pull.create_review.side_effect = [REJECTED, GithubException(422, {"message": "nope"})]
    provider = provider_with(pull)
    with pytest.raises(UnanchoredReviewError):
        await post(provider, ReviewResult(comments=[comment("Inline", 12)]))
    assert pull.create_review.call_count == 2
    pull.create_review_comment.assert_not_called()


async def test_rejected_review_without_inline_comments_is_not_resent():
    pull = live_pull()
    pull.create_review.side_effect = [REJECTED]
    provider = provider_with(pull)
    with pytest.raises(UnanchoredReviewError):
        await post(provider, ReviewResult(summary="ready"))
    assert pull.create_review.call_count == 1


async def test_moved_head_posts_nothing():
    pull = live_pull(head=NEWER)
    provider = provider_with(pull)
    with pytest.raises(StaleReviewError):
        await post(provider, ReviewResult(comments=[comment("Inline", 12)]))
    pull.create_review.assert_not_called()
    pull.create_review_comment.assert_not_called()


async def test_head_moving_after_rejection_posts_nothing_more():
    pull = live_pull()

    def reject_and_push(**_kwargs):
        pull.head.sha = NEWER
        raise REJECTED

    pull.create_review.side_effect = reject_and_push
    provider = provider_with(pull)
    with pytest.raises(StaleReviewError):
        await post(provider, ReviewResult(comments=[comment("Inline", 12)]))
    assert pull.create_review.call_count == 1
    pull.create_review_comment.assert_not_called()


@pytest.fixture(params=BACKENDS)
def store(tmp_path, monkeypatch, request):
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    with app_database(request.param, "", admin_password="test") as db:
        monkeypatch.setattr("mira.dashboard.api._app_db", db)
        yield AutoReviewStore(db)


def running_gate(store):
    row, _ = store.enqueue(
        platform="github",
        owner="example",
        repo="project",
        pr_number=1,
        head_sha=HEAD,
        base_sha=BASE,
        installation_id=1,
        role="gate",
    )
    claimed = store.claim_next("worker", lease_seconds=60, deadline_seconds=60)
    assert claimed is not None and claimed.id == row.id
    return claimed


async def test_moved_blocker_still_fails_the_gate(store, monkeypatch):
    monkeypatch.setenv("MIRA_GITHUB_COMMIT_STATUS", "1")
    job = running_gate(store)
    pull = live_pull()
    pull.create_review.side_effect = [REJECTED, MagicMock(id=777)]
    provider = provider_with(pull)
    result = ReviewResult(comments=[comment("Real defect", 12, severity=Severity.BLOCKER)])

    review_id = await post_if_current(
        store, job.id, provider, snapshot().pr_info(), result, HEAD, diff_text=DIFF
    )

    assert review_id == 777
    assert store.get(job.id).state == "posted"
    body = pull.create_review.call_args_list[1].kwargs["body"]
    assert "Role: gate" in body and "Blocker" in body
    state, description = provider.post_commit_status.call_args.args[2:4]
    assert state == "failure"
    assert description.startswith("1 blocker(s)")


async def test_second_failure_is_retryable_and_revived_by_the_next_event(store):
    assert UNANCHORED_POST_FAILED_CODE in RETRYABLE_SKIP_CODES
    job = running_gate(store)
    pull = live_pull()
    pull.create_review.side_effect = [REJECTED, GithubException(422, {"message": "nope"})]
    provider = provider_with(pull)

    with pytest.raises(UnanchoredReviewError):
        await post_if_current(
            store,
            job.id,
            provider,
            snapshot().pr_info(),
            ReviewResult(comments=[comment("Inline", 12)]),
            HEAD,
            diff_text=DIFF,
        )

    row = store.get(job.id)
    assert (row.state, row.error_code) == ("skipped", UNANCHORED_POST_FAILED_CODE)
    revived, inserted = store.enqueue(
        platform="github",
        owner="example",
        repo="project",
        pr_number=1,
        head_sha=HEAD,
        base_sha=BASE,
        installation_id=1,
        role="gate",
        revive_unposted=True,
    )
    assert inserted and revived.id != job.id and revived.state == "queued"


async def test_server_error_on_the_second_post_is_deferred_not_skipped(store):
    job = running_gate(store)
    pull = live_pull()
    pull.create_review.side_effect = [REJECTED, GithubException(502, {"message": "Bad Gateway"})]
    provider = provider_with(pull)

    from mira.auto_review.poster import ReviewPostDeferred

    with pytest.raises(ReviewPostDeferred):
        await post_if_current(
            store,
            job.id,
            provider,
            snapshot().pr_info(),
            ReviewResult(comments=[comment("Inline", 12)]),
            HEAD,
            diff_text=DIFF,
        )
    assert store.get(job.id).state == "queued"
