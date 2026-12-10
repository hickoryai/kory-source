"""A posted automatic review shows on the dashboard Activity and PR review pages."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from mira.auto_review.activity import changed_lines
from mira.auto_review.poster import post_if_current
from mira.auto_review.runner import execute_request
from mira.auto_review.store import AutoReviewStore
from mira.dashboard.api import get_activity_detail
from mira.dashboard.db import AppDatabase
from mira.dashboard.routers.core import list_activity
from mira.index.store import IndexStore
from mira.models import PRInfo, ReviewComment, ReviewResult, Severity
from mira.review_api.snapshot import FrozenSnapshot, PullMeta
from tests.server_db import BACKENDS, app_database

OWNER = "example-org"
REPO = "widgets"
HEAD = "a" * 40
BASE = "c" * 40
DIFF = "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1,2 @@\n-old\n+new\n+more\n"


@pytest.fixture(params=BACKENDS)
def db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> Iterator[AppDatabase]:
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("MIRA_GITHUB_COMMIT_STATUS", raising=False)
    with app_database(request.param, "") as database:
        monkeypatch.setattr("mira.dashboard.api._app_db", database)
        yield database


def _running(store: AutoReviewStore, role: str = "opinion"):
    row, inserted = store.enqueue(
        platform="github",
        owner=OWNER,
        repo=REPO,
        pr_number=7,
        head_sha=HEAD,
        base_sha=BASE,
        installation_id=42,
        title="Add widgets",
        role=role,
    )
    assert inserted
    job = store.claim_next("worker-a", lease_seconds=60, deadline_seconds=60)
    assert job is not None and job.id == row.id
    return job


def _snapshot() -> FrozenSnapshot:
    meta = PullMeta(
        owner=OWNER,
        repo=REPO,
        number=7,
        title="Add widgets",
        description="",
        state="open",
        head_sha=HEAD,
        head_ref="feature",
        head_repo=f"{OWNER}/{REPO}",
        base_sha=BASE,
        base_ref="main",
        url=f"https://github.com/{OWNER}/{REPO}/pull/7",
        author="octocat",
        changed_files=1,
    )
    return FrozenSnapshot(meta=meta, merge_base_sha=BASE, diff_text=DIFF, changed_paths=["a.py"])


def _comment(severity: Severity, category: str) -> ReviewComment:
    return ReviewComment(
        path="a.py",
        line=1,
        end_line=None,
        severity=severity,
        category=category,
        title=f"{category} finding",
        body="details",
        confidence=0.9,
    )


def _result() -> ReviewResult:
    return ReviewResult(
        summary="reviewed",
        comments=[
            _comment(Severity.BLOCKER, "security"),
            _comment(Severity.WARNING, "bug"),
            _comment(Severity.SUGGESTION, "bug"),
        ],
        reviewed_files=1,
        token_usage={"total_tokens": 1234},
        reviewed_paths=["a.py"],
        skipped_paths=["b.py"],
        total_paths=["a.py", "b.py"],
    )


class _Engine:
    def __init__(self, provider: object | None = None) -> None:
        self.provider = provider
        self.llm = SimpleNamespace(close_conversations=AsyncMock())

    async def review_snapshot(self, _pr_info: PRInfo, _diff: str, **_kwargs) -> ReviewResult:
        return _result()


class _Provider:
    def __init__(self, *, fail: Exception | None = None, landed: int | None = None) -> None:
        self.fail = fail
        self.landed = landed
        self.last_review_id = 0
        self.post_calls = 0

    async def post_review(self, _pr_info: PRInfo, _result: ReviewResult, **_kwargs) -> list[int]:
        self.post_calls += 1
        if self.fail is not None:
            raise self.fail
        self.last_review_id = 77
        return [1]

    async def find_review_with_marker(self, _pr_info: PRInfo, _marker: str) -> int | None:
        return self.landed


async def _execute(store: AutoReviewStore, job, provider: object, *, write: bool = False) -> None:
    async def _capture(_reader: object, _req) -> FrozenSnapshot:
        return _snapshot()

    async def _reader(_owner: str, _repo: str, _installation: int) -> object:
        snapshot = _snapshot()
        return SimpleNamespace(
            get_pull=AsyncMock(return_value=snapshot.meta),
            freeze=AsyncMock(return_value=snapshot),
            incremental=AsyncMock(return_value=snapshot),
            pull_commits=AsyncMock(return_value=[]),
        )

    def _factory(provider_arg: object, _transport: object) -> _Engine:
        if write:
            provider_arg.write_attempts.append("create_review")  # type: ignore[attr-defined]
        return _Engine(provider_arg)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("mira.auto_review.runner.capture", _capture)
        # The runner's own posting path, so the event carries the lines it counts.
        mp.setattr("mira.auto_review.runner._posting_provider", lambda _req: provider)
        await execute_request(store, job, _reader, engine_factory=_factory)


def _events() -> list:
    store = IndexStore.open(OWNER, REPO)
    try:
        return store.list_review_events_for_pr(7)
    finally:
        store.close()


@pytest.mark.parametrize("role", ["opinion", "gate"])
async def test_posted_review_records_one_event_on_activity_and_pr_pages(
    db: AppDatabase, role: str
) -> None:
    store = AutoReviewStore(db)
    job = _running(store, role)
    provider = _Provider()

    await _execute(store, job, provider)

    assert store.get(job.id).state == "posted"
    events = _events()
    assert len(events) == 1
    event = events[0]
    assert event.pr_title == "Add widgets"
    assert event.pr_url == f"https://github.com/{OWNER}/{REPO}/pull/7"
    assert (event.comments_posted, event.blockers, event.warnings, event.suggestions) == (
        3,
        1,
        1,
        1,
    )
    assert event.categories == "bug,security"
    assert event.tokens_used == 1234
    assert event.lines_changed == 3
    assert event.author == "octocat"

    # The repository was never registered or indexed, and still shows.
    assert db.get_repo(OWNER, REPO) is None
    activity = list_activity()
    assert [(e.owner, e.repo, e.pr_number) for e in activity.events] == [(OWNER, REPO, 7)]
    assert f"{OWNER}/{REPO}" in activity.repos

    detail = get_activity_detail(OWNER, REPO, 7)
    assert len(detail.reviews) == 1
    assert [c.severity for c in detail.reviews[0].comments] == [
        "blocker",
        "warning",
        "suggestion",
    ]
    assert detail.reviews[0].reviewed_paths == ["a.py"]

    progress = db.get_pr_review_progress(OWNER, REPO, 7)
    assert progress is not None
    assert progress.reviewed_paths == ["a.py"]
    assert progress.skipped_paths == ["b.py"]

    # Posting the same request again neither writes nor records again.
    again = await post_if_current(
        store, job.id, provider, _snapshot().pr_info(), _result(), HEAD, lines_changed=3
    )
    assert again == 77
    assert provider.post_calls == 1
    assert len(_events()) == 1


async def test_registered_repository_lists_its_events_once(db: AppDatabase) -> None:
    db.register_repo(OWNER, REPO, installation_id=42)
    store = AutoReviewStore(db)
    await _execute(store, _running(store), _Provider())

    activity = list_activity()
    assert len(activity.events) == 1
    assert activity.repos.count(f"{OWNER}/{REPO}") == 1


async def test_adopted_review_records_one_event(db: AppDatabase) -> None:
    store = AutoReviewStore(db)
    job = _running(store)
    provider = _Provider(landed=555)

    await _execute(store, job, provider)

    assert store.get(job.id).posted_review_id == "555"
    assert provider.post_calls == 0
    assert len(_events()) == 1


async def test_skipped_review_records_no_event(db: AppDatabase) -> None:
    store = AutoReviewStore(db)
    job = _running(store)

    await _execute(store, job, _Provider(), write=True)

    assert store.get(job.id).error_code == "write_blocked"
    assert _events() == []
    assert list_activity().events == []
    with pytest.raises(HTTPException):
        get_activity_detail(OWNER, REPO, 7)


async def test_failed_post_records_no_event(db: AppDatabase) -> None:
    from github import GithubException

    store = AutoReviewStore(db)
    job = _running(store)

    await _execute(store, job, _Provider(fail=GithubException(422, {"message": "bad"}, None)))

    row = store.get(job.id)
    assert (row.state, row.error_code) == ("skipped", "post_failed")
    assert _events() == []
    assert list_activity().events == []


def test_changed_lines_skips_file_headers_across_files() -> None:
    second = (
        "diff --git a/b.sql b/b.sql\n--- a/b.sql\n+++ b/b.sql\n@@ -1,2 +1 @@\n"
        "--- an old comment\n keep\n"
    )
    new_file = "diff --git a/c.py b/c.py\nnew file mode 100644\n--- /dev/null\n+++ b/c.py\n@@ -0,0 +1 @@\n+x\n"
    assert changed_lines(DIFF) == 3
    assert changed_lines(DIFF + second + new_file) == 5


def test_progress_counts_only_paths_in_the_latest_diff(db: AppDatabase) -> None:
    """A later review that drops a file leaves nothing outstanding for it."""
    from mira.auto_review.activity import _record_progress
    from mira.dashboard.db import PRReviewProgress

    db.upsert_pr_review_progress(
        PRReviewProgress(
            owner=OWNER,
            repo=REPO,
            pr_number=7,
            total_paths=["a.py", "b.py", "dropped.py"],
            reviewed_paths=["a.py", "dropped.py"],
            skipped_paths=["b.py"],
            chunk_index=1,
        )
    )
    req = SimpleNamespace(id=1, platform="github", owner=OWNER, repo=REPO, pr_number=7)
    result = ReviewResult(
        comments=[],
        summary="",
        reviewed_paths=["b.py"],
        skipped_paths=[],
        total_paths=["a.py", "b.py"],
    )

    _record_progress(req, result)

    progress = db.get_pr_review_progress(OWNER, REPO, 7)
    assert progress is not None
    assert progress.total_paths == ["a.py", "b.py"]
    assert progress.reviewed_paths == ["a.py", "b.py"]
    assert progress.skipped_paths == []
    assert progress.remaining_paths == []
    assert progress.is_complete
    assert progress.chunk_index == 2


def test_stored_progress_with_a_dropped_path_loads_complete(db: AppDatabase) -> None:
    """A row stored before the fix still lists a dropped path and reads complete."""
    from mira.dashboard.db import PRReviewProgress

    db.upsert_pr_review_progress(
        PRReviewProgress(
            owner=OWNER,
            repo=REPO,
            pr_number=7,
            total_paths=["a.py"],
            reviewed_paths=["a.py", "dropped.py"],
            skipped_paths=["gone.py"],
            chunk_index=2,
        )
    )

    progress = db.get_pr_review_progress(OWNER, REPO, 7)
    assert progress is not None
    assert progress.reviewed_paths == ["a.py"]
    assert progress.skipped_paths == []
    assert progress.remaining_paths == []
    assert progress.is_complete
