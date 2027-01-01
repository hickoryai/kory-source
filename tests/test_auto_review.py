"""Acceptance tests for the switched-off secondary reviewer.

Greptile stays the primary reviewer. This path posts one COMMENT on a frozen
head, and only after the operator sets the flag at enablement.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
import uuid
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import BackgroundTasks, FastAPI
from httpx import ASGITransport, AsyncClient, MockTransport, Request, Response
from scripts.audit_public_image import scan

from mira.auto_review.config import (
    ENV_WORKER_HOST,
    REVIEW_EVENT,
    SECONDARY_LABEL,
    enablement_steps,
    ownership,
    review_preamble,
    set_paused,
    skill_line,
    trial_filter,
    trial_mira_config,
    worker_host,
)
from mira.auto_review.poster import post_if_current
from mira.auto_review.routes import router as auto_review_router
from mira.auto_review.runner import (
    AutoReviewExecutor,
    build_trial_engine,
    execute_request,
    seat_transport,
)
from mira.auto_review.store import (
    INTERRUPT_CAP_CODE,
    RETRYABLE_SKIP_CODES,
    AutoReviewRequest,
    AutoReviewStore,
)
from mira.auto_review.worker import _complete_item, run_worker
from mira.config import load_config
from mira.core.engine import ReviewEngine
from mira.core.noise_filter import filter_noise
from mira.dashboard.auth import SESSION_COOKIE, AuthMiddleware
from mira.dashboard.db import AppDatabase
from mira.llm.kory import RouterTransportError
from mira.models import PRInfo, ReviewComment, ReviewResult, Severity
from mira.platforms.github.auth import GitHubAppAuth
from mira.platforms.github.webhook import dispatch_github_event, handle_pull_request
from mira.platforms.server import create_app
from mira.providers.github import GitHubProvider
from mira.review_api.snapshot import (
    FrozenSnapshot,
    PullMeta,
    ReadOnlySnapshotProvider,
    SnapshotError,
)
from mira.review_publish import RenderedReview
from tests.review_render import rendered
from tests.server_db import BACKENDS, app_database

HEAD = "a" * 40
HEAD_NEXT = "b" * 40
BASE = "c" * 40
ROUTEABLE_ACCOUNT = "grok@" + "ab" * 16
ROUTEABLE_MODEL = f"{ROUTEABLE_ACCOUNT}/grok-4.7"


@pytest.fixture(params=BACKENDS)
def db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> Iterator[AppDatabase]:
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    monkeypatch.delenv("KORY_SOURCE_AUTO_REVIEW", raising=False)
    monkeypatch.delenv("KORY_SOURCE_AUTO_REVIEW_TOKEN", raising=False)
    with app_database(request.param, "") as database:
        monkeypatch.setattr("mira.dashboard.api._app_db", database)
        yield database


def _store(database: AppDatabase) -> AutoReviewStore:
    return AutoReviewStore(database)


def _enable(
    monkeypatch: pytest.MonkeyPatch, database: AppDatabase, installation_id: int = 42
) -> None:
    monkeypatch.setenv("KORY_SOURCE_AUTO_REVIEW", "1")
    database.register_repo("hickoryai", "hickory-ai", installation_id=installation_id)


def _comment(
    title: str, severity: str, confidence: float, *, path: str, line: int
) -> ReviewComment:
    return ReviewComment(
        path=path,
        line=line,
        end_line=None,
        severity=Severity.from_str(severity),
        category="bug",
        title=title,
        body=title,
        confidence=confidence,
    )


def _payload(
    *,
    owner: str = "hickoryai",
    repo: str = "hickory-ai",
    number: int = 7,
    sha: str = HEAD,
    action: str = "opened",
    installation: int = 42,
    draft: bool = False,
    sender: str = "octocat",
    include_head: bool = True,
) -> dict:
    pull: dict = {
        "number": number,
        "title": "trial",
        "body": "",
        "draft": draft,
        "labels": [],
        "user": {"login": sender},
    }
    if include_head:
        pull["head"] = {"sha": sha, "ref": "feature"}
        pull["base"] = {"sha": BASE, "ref": "main"}
    return {
        "action": action,
        "installation": {"id": installation},
        "sender": {"login": sender},
        "pull_request": pull,
        "repository": {
            "owner": {"login": owner},
            "name": repo,
            "full_name": f"{owner}/{repo}",
        },
    }


def _frozen(head: str) -> FrozenSnapshot:
    meta = PullMeta(
        owner="hickoryai",
        repo="hickory-ai",
        number=7,
        title="trial",
        description="",
        state="open",
        head_sha=head,
        head_ref="feature",
        head_repo="hickoryai/hickory-ai",
        base_sha=BASE,
        base_ref="main",
        url="https://github.com/hickoryai/hickory-ai/pull/7",
        author="octocat",
        changed_files=1,
    )
    return FrozenSnapshot(
        meta=meta,
        merge_base_sha=BASE,
        diff_text="diff --git a/a.py b/a.py\n",
        changed_paths=["a.py"],
    )


def _running(store: AutoReviewStore, sha: str = HEAD, number: int = 7, *, role: str = "opinion"):
    row, inserted = store.enqueue(
        platform="github",
        owner="hickoryai",
        repo="hickory-ai",
        pr_number=number,
        head_sha=sha,
        base_sha=BASE,
        installation_id=42,
        title="trial",
        role=role,
    )
    assert inserted
    job = store.claim_next("worker-a", lease_seconds=60, deadline_seconds=60)
    assert job is not None
    assert job.id == row.id
    assert job.state == "running"
    return job


async def _dispatch(database: AppDatabase, payload: dict, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("mira.platforms.github.webhook._get_app_db", lambda: database)
    auth = AsyncMock()
    auth.get_bot_identity = AsyncMock(return_value=None)
    tasks = BackgroundTasks()
    status = await dispatch_github_event("pull_request", payload, auth, "mira-bot", tasks)
    from mira.platforms.repository_work import RepositoryWork

    scheduled = [
        task.args[0]
        if isinstance(getattr(task.func, "__self__", None), RepositoryWork)
        else task.func
        for task in tasks.tasks
    ]
    return status, scheduled


def _api(database: AppDatabase) -> FastAPI:
    app = FastAPI()
    app.add_middleware(AuthMiddleware, db=database)
    app.include_router(auto_review_router)
    return app


def _session(database: AppDatabase, *, admin: bool) -> str:
    user = database.create_user(
        "auto-review-admin" if admin else "auto-review-member",
        "pw",
        is_admin=admin,
    )
    return database.create_session(user.id)


def _drain(store: AutoReviewStore) -> None:
    """Finish whatever claim_next would pick so the next enqueue can be claimed."""
    while True:
        job = store.claim_next("drain", lease_seconds=30, deadline_seconds=30)
        if job is None:
            return
        store.mark_skipped(job.id, "test_drain", "cleared before the next case")


class _Engine:
    def __init__(self, provider: object | None = None, *, write: str | None = None) -> None:
        self.provider = provider
        self.write = write
        self.snapshot_calls = 0
        self.pr_calls = 0
        self.skill_line = None
        self.last_diff = ""
        self.last_incremental = False
        self.actual_models: list[str] = []
        self.llm = SimpleNamespace(close_conversations=AsyncMock())

    async def review_snapshot(self, pr_info: PRInfo, diff_text: str, **kwargs) -> ReviewResult:
        from mira.llm.kory import review_skill_line

        self.skill_line = review_skill_line.get()
        self.last_diff = diff_text
        self.last_incremental = bool(kwargs.get("incremental"))
        self.snapshot_calls += 1
        if self.write and self.provider is not None:
            self.provider.write_attempts.append(self.write)  # type: ignore[attr-defined]
        return ReviewResult(
            summary="reviewed " + pr_info.head_sha, actual_models=self.actual_models
        )

    async def review_pr(self, *_args: object, **_kwargs: object) -> ReviewResult:
        self.pr_calls += 1
        raise AssertionError("review_pr must not run on the secondary path")


class _Poster:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.last_review_id = 0

    async def post_review(self, pr_info: PRInfo, rendered: RenderedReview) -> list[int]:
        self.calls.append(rendered.commit_sha)
        self.last_review_id = 77
        self.rendered = rendered
        self.review_body = rendered.body
        self.require_current_head = rendered.require_current_head
        return [1] * rendered.comment_count


async def _run(
    store: AutoReviewStore,
    job,
    monkeypatch: pytest.MonkeyPatch,
    *,
    write: str | None = None,
    actual_model: str = "",
) -> tuple[_Engine, _Poster]:
    async def _capture(_reader: object, req, **_kwargs) -> FrozenSnapshot:
        return _frozen(req.head_sha)

    monkeypatch.setattr("mira.auto_review.runner.capture", _capture)
    engine = _Engine(write=write)
    if actual_model:
        engine.actual_models.append(actual_model)
    seen: dict[str, object] = {}

    def factory(provider: object, transport: object) -> _Engine:
        seen["provider"] = provider
        seen["transport"] = transport
        engine.provider = provider
        return engine

    poster = _Poster()

    async def _post(store_arg, request_id, pr_info, result, head_sha) -> int:
        return await post_if_current(store_arg, request_id, poster, pr_info, result, head_sha)

    async def _reader(_owner: str, _repo: str, _installation: int) -> object:
        queued = store.get_by_head(job.owner, job.repo, job.pr_number, HEAD_NEXT)
        snapshot = _frozen(HEAD_NEXT if queued and queued.state == "queued" else job.head_sha)
        return SimpleNamespace(
            get_pull=AsyncMock(return_value=snapshot.meta),
            freeze=AsyncMock(return_value=snapshot),
            incremental=AsyncMock(return_value=snapshot),
            pull_commits=AsyncMock(return_value=[]),
        )

    await execute_request(store, job, _reader, engine_factory=factory, poster=_post)
    engine.seen = seen  # type: ignore[attr-defined]
    return engine, poster


def test_enablement_steps_need_no_code_reconstruction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(ENV_WORKER_HOST, raising=False)
    text = "\n".join(enablement_steps())
    assert worker_host() == "the workstation with the logged-in router account pool"
    assert worker_host() in text
    assert "workstation-hostname" not in scan(text.encode())
    monkeypatch.setenv(ENV_WORKER_HOST, "seat.example")
    named = "\n".join(enablement_steps())
    assert worker_host() == "seat.example"
    assert "seat.example" in named
    assert "workstation-hostname" not in scan(named.encode())
    assert "0.11.0" in text
    assert "KORY_SOURCE_AUTO_REVIEW" in text
    assert "KORY_SOURCE_AUTO_REVIEW_REPOS" not in text
    assert "installed on" in text
    assert "KORY_SOURCE_AUTO_REVIEW_ACCOUNT" not in text
    assert "grok-4.7" not in text
    assert "stays auto" in text
    assert "hickory" not in text.lower()
    assert "No code reconstruction" in text
    assert "branch-protection" in text
    assert "paused" in text.lower()
    assert REVIEW_EVENT == "COMMENT"
    assert SECONDARY_LABEL == "Kory Source (secondary reviewer)"
    preamble = review_preamble(HEAD)
    assert preamble.startswith(f"**{SECONDARY_LABEL}**")
    assert HEAD in preamble
    assert "Role: opinion" in preamble
    assert "Role: gate" in review_preamble(HEAD, "gate")
    assert skill_line("opinion") == "[router: skill=review-pr]"
    assert skill_line("gate") == "[router: skill=review-pr]"


def test_flag_off_keeps_today_reviewer(db: AppDatabase, monkeypatch: pytest.MonkeyPatch) -> None:
    assert ownership(db, "hickoryai", "hickory-ai", 42) is None


async def test_flag_off_webhook_still_schedules_legacy_handler(
    db: AppDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = _payload(include_head=False)
    status, scheduled = await _dispatch(db, payload, monkeypatch)
    assert status == "processing"
    assert handle_pull_request in scheduled
    assert _store(db).get_by_head("hickoryai", "hickory-ai", 7, HEAD) is None


def test_ownership_gates(db: AppDatabase, monkeypatch: pytest.MonkeyPatch) -> None:
    _enable(monkeypatch, db)
    assert ownership(db, "hickoryai", "hickory-ai", 42) == "enqueue"
    assert ownership(db, "acme", "widgets", 7) == "enqueue"
    set_paused(db, True)
    assert ownership(db, "acme", "widgets", 7) == "ignore"
    set_paused(db, False)
    assert ownership(db, "acme", "widgets", 7) == "enqueue"
    monkeypatch.delenv("KORY_SOURCE_AUTO_REVIEW_ACCOUNT", raising=False)
    assert ownership(db, "acme", "widgets", 7) == "enqueue"


async def test_webhook_enqueues_both_roles_and_skips_legacy_handler(
    db: AppDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable(monkeypatch, db)
    status, scheduled = await _dispatch(db, _payload(draft=True), monkeypatch)
    assert status == "processing"
    assert handle_pull_request not in scheduled
    rows = _store(db).list_for_head("hickoryai", "hickory-ai", 7, HEAD)
    assert {(row.role, row.skill, row.state, row.base_sha) for row in rows} == {
        ("opinion", "review-opinion", "queued", BASE),
        ("gate", "review-gate", "queued", BASE),
    }

    again, scheduled_again = await _dispatch(
        db, _payload(action="ready_for_review", draft=True), monkeypatch
    )
    assert again == "processing"
    assert handle_pull_request not in scheduled_again
    again_rows = _store(db).list_for_head("hickoryai", "hickory-ai", 7, HEAD)
    assert {row.id for row in again_rows} == {row.id for row in rows}


async def test_later_webhook_queues_gate_and_grok_opinion(
    db: AppDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable(monkeypatch, db)
    store = _store(db)
    posted, _ = store.enqueue(
        platform="github",
        owner="hickoryai",
        repo="hickory-ai",
        pr_number=7,
        head_sha=HEAD,
        base_sha=BASE,
        installation_id=42,
    )
    job = store.claim_next("worker", lease_seconds=30, deadline_seconds=30)
    assert job is not None
    assert store.begin_post(job.id)
    assert store.mark_posted(job.id, 4)
    status, scheduled = await _dispatch(db, _payload(sha=HEAD_NEXT), monkeypatch)
    assert status == "processing"
    assert handle_pull_request not in scheduled
    rows = store.list_for_head("hickoryai", "hickory-ai", 7, HEAD_NEXT)
    assert {(row.role, row.skill) for row in rows} == {
        ("gate", "review-gate"),
        ("opinion", "review-grok"),
    }
    assert store.get(posted.id).state == "posted"


async def test_posted_role_of_this_head_still_enqueues_a_first_head_opinion(
    db: AppDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable(monkeypatch, db)
    store = _store(db)
    gate, _ = store.enqueue(
        platform="github",
        owner="hickoryai",
        repo="hickory-ai",
        pr_number=7,
        head_sha=HEAD,
        base_sha=BASE,
        installation_id=42,
        role="gate",
        skill="review-gate",
    )
    job = store.claim_next("worker", lease_seconds=30, deadline_seconds=30)
    assert job is not None and job.id == gate.id
    assert store.begin_post(job.id)
    assert store.mark_posted(job.id, 4)
    status, scheduled = await _dispatch(db, _payload(sha=HEAD), monkeypatch)
    assert status == "processing"
    assert handle_pull_request not in scheduled
    rows = store.list_for_head("hickoryai", "hickory-ai", 7, HEAD)
    assert {(row.role, row.skill, row.state) for row in rows} == {
        ("gate", "review-gate", "posted"),
        ("opinion", "review-opinion", "queued"),
    }


def test_supersede_and_claim_stay_inside_one_role(db: AppDatabase) -> None:
    store = _store(db)
    opinion, _ = store.enqueue(
        platform="github",
        owner="hickoryai",
        repo="hickory-ai",
        pr_number=7,
        head_sha=HEAD,
        base_sha=BASE,
        installation_id=42,
        role="opinion",
        skill="review-opinion",
    )
    gate, _ = store.enqueue(
        platform="github",
        owner="hickoryai",
        repo="hickory-ai",
        pr_number=7,
        head_sha=HEAD,
        base_sha=BASE,
        installation_id=42,
        role="gate",
        skill="review-gate",
    )
    moved, _ = store.enqueue(
        platform="github",
        owner="hickoryai",
        repo="hickory-ai",
        pr_number=7,
        head_sha=HEAD_NEXT,
        base_sha=BASE,
        installation_id=42,
        role="opinion",
        skill="review-grok",
    )
    assert store.get(opinion.id).state == "superseded"
    assert store.get(gate.id).state == "queued"
    assert moved.skill == "review-grok"
    first = store.claim_next("worker-a", lease_seconds=30, deadline_seconds=30)
    second = store.claim_next("worker-b", lease_seconds=30, deadline_seconds=30)
    assert first is not None and second is not None
    assert {first.role, second.role} == {"opinion", "gate"}
    assert store.begin_post(first.id) is True


@pytest.mark.usefixtures("clean_decision_review")
async def test_later_head_reviews_the_delta_and_uses_stored_reviewer_company(
    db: AppDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _store(db)
    first = _running(store)
    full = _frozen(HEAD)

    async def _capture(_reader: object, req, **_kwargs) -> FrozenSnapshot:
        return _frozen(req.head_sha)

    monkeypatch.setattr("mira.auto_review.runner.capture", _capture)
    incremental = AsyncMock(side_effect=AssertionError("first head has no prior review"))
    reader = SimpleNamespace(
        get_pull=AsyncMock(return_value=full.meta),
        freeze=AsyncMock(return_value=full),
        incremental=incremental,
        pull_commits=AsyncMock(return_value=[]),
    )
    engine = _Engine()
    engine.actual_models = ["claude/claude-opus-5-5"]
    poster = _Poster()

    async def _post(store_arg, request_id, pr_info, result, head_sha) -> int:
        return await post_if_current(store_arg, request_id, poster, pr_info, result, head_sha)

    await execute_request(
        store,
        first,
        AsyncMock(return_value=reader),
        engine_factory=lambda *_a, **_k: engine,
        poster=_post,
    )
    assert engine.last_diff == full.diff_text
    assert engine.last_incremental is False
    assert engine.skill_line == "[router: skill=review-pr, prefer=grok|opus|sol]"
    incremental.assert_not_called()

    later, _ = store.enqueue(
        platform="github",
        owner="hickoryai",
        repo="hickory-ai",
        pr_number=7,
        head_sha=HEAD_NEXT,
        base_sha=BASE,
        installation_id=42,
        role="gate",
        skill="review-gate",
    )
    claimed = store.claim_next("worker-b", lease_seconds=30, deadline_seconds=30)
    assert claimed is not None and claimed.id == later.id
    delta = _frozen(HEAD_NEXT)
    delta_text = "diff --git a/a.py b/a.py\n+new\n"
    from dataclasses import replace

    delta = replace(delta, diff_text=delta_text)
    seen: list[str] = []

    async def _incremental(_meta, previous: str, *, paths) -> FrozenSnapshot:
        seen.append(previous)
        return delta

    later_reader = SimpleNamespace(
        get_pull=AsyncMock(return_value=delta.meta),
        freeze=AsyncMock(return_value=delta),
        incremental=_incremental,
        pull_commits=AsyncMock(return_value=[{"author": {"type": "Bot", "login": "codex[bot]"}}]),
        posted_review_body=AsyncMock(),
    )
    later_engine = _Engine()
    await execute_request(
        store,
        claimed,
        AsyncMock(return_value=later_reader),
        engine_factory=lambda *_a, **_k: later_engine,
        poster=_post,
    )
    assert seen == [HEAD]
    assert later_engine.last_diff == delta_text
    assert later_engine.last_incremental is True
    assert later_engine.skill_line == "[router: skill=review-pr, prefer=sol|opus|grok]"
    later_reader.posted_review_body.assert_not_awaited()
    assert poster.calls == [HEAD, HEAD_NEXT]


async def test_gate_reviews_prior_delta_after_opinion_posts_same_head(
    db: AppDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _store(db)
    earlier, _ = store.enqueue(
        platform="github",
        owner="hickoryai",
        repo="hickory-ai",
        pr_number=7,
        head_sha=HEAD,
        base_sha=BASE,
        installation_id=42,
        role="gate",
        skill="review-gate",
    )
    posted = store.claim_next("worker-a", lease_seconds=30, deadline_seconds=30)
    assert posted is not None and posted.id == earlier.id
    assert store.begin_post(posted.id)
    assert store.mark_posted(posted.id, 4)

    opinion, _ = store.enqueue(
        platform="github",
        owner="hickoryai",
        repo="hickory-ai",
        pr_number=7,
        head_sha=HEAD_NEXT,
        base_sha=BASE,
        installation_id=42,
        role="opinion",
        skill="review-opinion",
    )
    full_text = "diff --git a/a.py b/a.py\n+full pull request\n"
    delta_text = "diff --git a/a.py b/a.py\n+from a to b\n"

    async def _capture(_reader: object, req, **_kwargs) -> FrozenSnapshot:
        return replace(_frozen(req.head_sha), diff_text=full_text)

    monkeypatch.setattr("mira.auto_review.runner.capture", _capture)
    seen: list[str] = []

    async def _incremental(meta, previous: str, *, paths) -> FrozenSnapshot:
        seen.append(previous)
        return replace(_frozen(meta.head_sha), diff_text=delta_text)

    reader = SimpleNamespace(
        get_pull=AsyncMock(return_value=_frozen(HEAD_NEXT).meta),
        freeze=AsyncMock(return_value=_frozen(HEAD_NEXT)),
        incremental=_incremental,
    )
    poster = _Poster()

    async def _post(store_arg, request_id, pr_info, result, head_sha) -> int:
        return await post_if_current(store_arg, request_id, poster, pr_info, result, head_sha)

    opinion_job = store.claim_next("worker-b", lease_seconds=30, deadline_seconds=30)
    assert opinion_job is not None and opinion_job.id == opinion.id
    await execute_request(
        store,
        opinion_job,
        AsyncMock(return_value=reader),
        engine_factory=lambda *_a, **_k: _Engine(),
        poster=_post,
    )
    assert store.get(opinion.id).state == "posted"

    gate, _ = store.enqueue(
        platform="github",
        owner="hickoryai",
        repo="hickory-ai",
        pr_number=7,
        head_sha=HEAD_NEXT,
        base_sha=BASE,
        installation_id=42,
        role="gate",
        skill="review-gate",
    )
    seen.clear()
    gate_engine = _Engine()
    gate_job = store.claim_next("worker-c", lease_seconds=30, deadline_seconds=30)
    assert gate_job is not None and gate_job.id == gate.id
    await execute_request(
        store,
        gate_job,
        AsyncMock(return_value=reader),
        engine_factory=lambda *_a, **_k: gate_engine,
        poster=_post,
    )
    assert seen == [HEAD]
    assert gate_engine.last_diff == delta_text


async def test_later_head_drops_delta_paths_outside_the_pull_request(
    db: AppDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _store(db)
    earlier, _ = store.enqueue(
        platform="github",
        owner="hickoryai",
        repo="hickory-ai",
        pr_number=7,
        head_sha=HEAD,
        base_sha=BASE,
        installation_id=42,
        role="opinion",
        skill="review-opinion",
    )
    posted = store.claim_next("worker-a", lease_seconds=30, deadline_seconds=30)
    assert posted is not None and posted.id == earlier.id
    assert store.begin_post(posted.id)
    assert store.mark_posted(posted.id, 4)

    gate, _ = store.enqueue(
        platform="github",
        owner="hickoryai",
        repo="hickory-ai",
        pr_number=7,
        head_sha=HEAD_NEXT,
        base_sha=BASE,
        installation_id=42,
        role="gate",
        skill="review-gate",
    )
    mixed = (
        "diff --git a/a.py b/a.py\n"
        "--- a/a.py\n"
        "+++ b/a.py\n"
        "+pr line\n"
        "diff --git a/main.py b/main.py\n"
        "--- a/main.py\n"
        "+++ b/main.py\n"
        "+main line\n"
    )

    async def _capture(_reader: object, req, **_kwargs) -> FrozenSnapshot:
        return _frozen(req.head_sha)

    monkeypatch.setattr("mira.auto_review.runner.capture", _capture)

    async def _incremental(meta, _previous: str, *, paths) -> FrozenSnapshot:
        return replace(_frozen(meta.head_sha), diff_text=mixed)

    reader = SimpleNamespace(
        get_pull=AsyncMock(return_value=_frozen(HEAD_NEXT).meta),
        freeze=AsyncMock(return_value=_frozen(HEAD_NEXT)),
        incremental=_incremental,
    )
    engine = _Engine()
    poster = _Poster()

    async def _post(store_arg, request_id, pr_info, result, head_sha) -> int:
        return await post_if_current(store_arg, request_id, poster, pr_info, result, head_sha)

    job = store.claim_next("worker-b", lease_seconds=30, deadline_seconds=30)
    assert job is not None and job.id == gate.id
    await execute_request(
        store,
        job,
        AsyncMock(return_value=reader),
        engine_factory=lambda *_a, **_k: engine,
        poster=_post,
    )
    assert "diff --git a/a.py b/a.py" in engine.last_diff
    assert "+pr line" in engine.last_diff
    assert "main.py" not in engine.last_diff
    assert "+main line" not in engine.last_diff


async def test_flag_on_enqueues_every_installed_repo(
    db: AppDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable(monkeypatch, db)
    for owner, repo in (("hickoryai", "hickory-ai"), ("acme", "widgets")):
        status, scheduled = await _dispatch(db, _payload(owner=owner, repo=repo), monkeypatch)
        assert status == "processing"
        assert handle_pull_request not in scheduled
        row = _store(db).get_by_head(owner, repo, 7, HEAD)
        assert row is not None
        assert row.state == "queued"


async def test_pause_stops_enqueue_without_a_code_change(
    db: AppDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable(monkeypatch, db)
    set_paused(db, True)
    status, scheduled = await _dispatch(db, _payload(), monkeypatch)
    assert status == "ignored"
    assert handle_pull_request not in scheduled
    assert _store(db).get_by_head("hickoryai", "hickory-ai", 7, HEAD) is None


async def test_bot_delivery_is_ignored(db: AppDatabase, monkeypatch: pytest.MonkeyPatch) -> None:
    _enable(monkeypatch, db)
    payload = _payload(sender="mira-bot[bot]")
    status, scheduled = await _dispatch(db, payload, monkeypatch)
    assert status == "ignored"
    assert handle_pull_request not in scheduled
    assert _store(db).get_by_head("hickoryai", "hickory-ai", 7, HEAD) is None


def test_duplicate_delivery_and_supersede_keep_posted_heads(db: AppDatabase) -> None:
    store = _store(db)
    first, inserted = store.enqueue(
        platform="github",
        owner="hickoryai",
        repo="hickory-ai",
        pr_number=7,
        head_sha=HEAD,
        base_sha=BASE,
        installation_id=42,
    )
    again, second = store.enqueue(
        platform="github",
        owner="hickoryai",
        repo="hickory-ai",
        pr_number=7,
        head_sha=HEAD,
        base_sha=BASE,
        installation_id=42,
    )
    assert inserted and not second
    assert first.id == again.id

    job = store.claim_next("worker-a", lease_seconds=60, deadline_seconds=30)
    assert job is not None
    assert store.begin_post(job.id)
    assert store.mark_posted(job.id, 11)

    newer, new_insert = store.enqueue(
        platform="github",
        owner="hickoryai",
        repo="hickory-ai",
        pr_number=7,
        head_sha=HEAD_NEXT,
        base_sha=BASE,
        installation_id=42,
    )
    assert new_insert
    assert newer.state == "queued"
    posted = store.get(job.id)
    assert posted is not None
    assert posted.state == "posted"
    assert posted.posted_review_id == "11"
    assert posted.head_sha == HEAD
    _drain(store)

    running_old = _running(store, sha="d" * 40, number=8)
    queued, queued_insert = store.enqueue(
        platform="github",
        owner="hickoryai",
        repo="hickory-ai",
        pr_number=8,
        head_sha="e" * 40,
        base_sha=BASE,
        installation_id=42,
    )
    assert queued_insert
    assert store.get(running_old.id).state == "running"
    assert queued.state == "queued"
    replaced, replaced_insert = store.enqueue(
        platform="github",
        owner="hickoryai",
        repo="hickory-ai",
        pr_number=8,
        head_sha="f" * 40,
        base_sha=BASE,
        installation_id=42,
    )
    assert replaced_insert
    assert store.get(running_old.id).state == "running"
    assert store.get(queued.id).state == "superseded"
    assert replaced.state == "queued"


def test_lapsed_lease_is_requeued_unless_superseded(db: AppDatabase) -> None:
    store = _store(db)
    store.enqueue(
        platform="github",
        owner="example",
        repo="project",
        pr_number=3,
        head_sha=HEAD,
        base_sha=BASE,
        installation_id=42,
    )
    job = store.claim_next("worker-a", lease_seconds=-1, deadline_seconds=30)
    assert job is not None
    # One second past expiry is still inside a rollout's grace.
    assert store.interrupt_expired(now=job.lease_expires_at + 1, grace_seconds=60) == 0
    assert store.get(job.id).state == "running"
    assert store.interrupt_expired(now=job.lease_expires_at + 61, grace_seconds=60) == 1
    restored = store.get(job.id)
    assert restored is not None
    assert restored.state == "queued"
    assert restored.lease_owner == ""
    assert restored.started_at == 0
    assert restored.finished_at == 0
    again = store.claim_next("worker-b", lease_seconds=30, deadline_seconds=30)
    assert again is not None and again.id == job.id

    assert store.begin_post(again.id)
    assert not store.requeue_unposted(again.id)
    assert store.interrupt_expired(now=time.time() + 3600) == 1
    posting = store.get(again.id)
    assert posting is not None
    assert posting.state == "queued"
    assert posting.posted_review_id == ""
    assert posting.verify_pending_post

    waiting, _ = store.enqueue(
        platform="github",
        owner="hickoryai",
        repo="hickory-ai",
        pr_number=8,
        head_sha="d" * 40,
        base_sha=BASE,
        installation_id=42,
    )
    store.enqueue(
        platform="github",
        owner="hickoryai",
        repo="hickory-ai",
        pr_number=8,
        head_sha="e" * 40,
        base_sha=BASE,
        installation_id=42,
    )
    assert store.get(waiting.id).state == "superseded"
    assert store.requeue_unposted(waiting.id) is False
    assert store.get(waiting.id).state == "superseded"
    assert store.interrupt_expired(now=time.time() + 3600) == 0


def test_existing_table_gains_role_skill_and_head_role_key(db: AppDatabase) -> None:
    if db._backend != "sqlite":
        pytest.skip("rebuilds a legacy SQLite table; server schemas have the key from the start")
    _store(db)
    conn = db._sqlite_conn
    assert conn is not None
    conn.execute("DROP TABLE auto_review_requests")
    conn.execute(
        "CREATE TABLE auto_review_requests ("
        "id TEXT PRIMARY KEY, platform TEXT NOT NULL, owner TEXT NOT NULL, "
        "repo TEXT NOT NULL, pr_number INTEGER NOT NULL, head_sha TEXT NOT NULL, "
        "base_sha TEXT NOT NULL DEFAULT '', title TEXT NOT NULL DEFAULT '', "
        "installation_id INTEGER NOT NULL DEFAULT 0, state TEXT NOT NULL, "
        "posted_review_id TEXT NOT NULL DEFAULT '', error_code TEXT NOT NULL DEFAULT '', "
        "error_message TEXT NOT NULL DEFAULT '', lease_owner TEXT NOT NULL DEFAULT '', "
        "lease_expires_at DOUBLE PRECISION NOT NULL DEFAULT 0, "
        "created_at DOUBLE PRECISION NOT NULL, updated_at DOUBLE PRECISION NOT NULL, "
        "started_at DOUBLE PRECISION NOT NULL DEFAULT 0, "
        "finished_at DOUBLE PRECISION NOT NULL DEFAULT 0, "
        "UNIQUE (platform, owner, repo, pr_number, head_sha))"
    )
    conn.commit()
    store = _store(db)
    store.enqueue(
        platform="github",
        owner="example",
        repo="project",
        pr_number=3,
        head_sha=HEAD,
        base_sha=BASE,
        installation_id=42,
    )
    job = store.claim_next("worker-a", lease_seconds=30, deadline_seconds=30)
    assert job is not None
    assert job.interrupt_count == 0
    assert job.role == "opinion"
    assert job.skill == ""
    gate, inserted = store.enqueue(
        platform="github",
        owner="example",
        repo="project",
        pr_number=3,
        head_sha=HEAD,
        base_sha=BASE,
        installation_id=42,
        role="gate",
        skill="review-gate",
    )
    assert inserted
    assert gate.id != job.id
    assert gate.role == "gate"


def test_third_interruption_skips_the_head(db: AppDatabase) -> None:
    store = _store(db)
    store.enqueue(
        platform="github",
        owner="example",
        repo="project",
        pr_number=3,
        head_sha=HEAD,
        base_sha=BASE,
        installation_id=42,
    )
    job = store.claim_next("worker-a", lease_seconds=30, deadline_seconds=30)
    assert job is not None
    assert store.requeue_unposted(job.id) is True
    once = store.get(job.id)
    assert once is not None
    assert once.state == "queued"
    assert once.interrupt_count == 1
    assert once.error_code == ""

    job = store.claim_next("worker-b", lease_seconds=30, deadline_seconds=30)
    assert job is not None
    assert store.interrupt_expired(now=job.lease_expires_at + 61, grace_seconds=60) == 1
    twice = store.get(job.id)
    assert twice is not None
    assert twice.state == "queued"
    assert twice.interrupt_count == 2

    job = store.claim_next("worker-c", lease_seconds=30, deadline_seconds=30)
    assert job is not None
    # The third interruption still waits out the rollout grace.
    assert store.interrupt_expired(now=job.lease_expires_at + 1, grace_seconds=60) == 0
    assert store.get(job.id).state == "running"
    assert store.get(job.id).interrupt_count == 2
    assert store.requeue_unposted(job.id) is False
    skipped = store.get(job.id)
    assert skipped is not None
    assert skipped.state == "skipped"
    assert skipped.error_code == "interrupted_retry_cap"
    assert skipped.interrupt_count == 3
    assert "3 interrupted attempts" in skipped.error_message
    assert store.claim_next("worker-d", lease_seconds=30, deadline_seconds=30) is None

    # A lapsed posting lease takes the same cap.
    store.enqueue(
        platform="github",
        owner="example",
        repo="project",
        pr_number=4,
        head_sha=HEAD_NEXT,
        base_sha=BASE,
        installation_id=42,
    )
    other = store.claim_next("worker-e", lease_seconds=-1, deadline_seconds=30)
    assert other is not None
    assert store.interrupt_expired(now=other.lease_expires_at + 1, grace_seconds=0) == 1
    other = store.claim_next("worker-f", lease_seconds=-1, deadline_seconds=30)
    assert other is not None
    assert store.interrupt_expired(now=other.lease_expires_at + 1, grace_seconds=0) == 1
    other = store.claim_next("worker-g", lease_seconds=-1, deadline_seconds=30)
    assert other is not None
    assert store.get(other.id).interrupt_count == 2
    assert store.begin_post(other.id)
    assert store.interrupt_expired(now=time.time() + 3600) == 0
    posting = store.get(other.id)
    assert posting is not None
    assert posting.state == "skipped"
    assert posting.posted_review_id == ""
    assert posting.interrupt_count == 3
    assert posting.error_code == "interrupted_retry_cap"

    waiting, _ = store.enqueue(
        platform="github",
        owner="hickoryai",
        repo="hickory-ai",
        pr_number=8,
        head_sha="d" * 40,
        base_sha=BASE,
        installation_id=42,
    )
    store.enqueue(
        platform="github",
        owner="hickoryai",
        repo="hickory-ai",
        pr_number=8,
        head_sha="e" * 40,
        base_sha=BASE,
        installation_id=42,
    )
    assert store.get(waiting.id).state == "superseded"
    assert store.requeue_unposted(waiting.id) is False
    assert store.get(waiting.id).state == "superseded"


def test_claim_takes_the_newest_head_and_keeps_the_backlog(db: AppDatabase) -> None:
    store = _store(db)
    oldest, _ = store.enqueue(
        platform="github",
        owner="example",
        repo="project",
        pr_number=1,
        head_sha="a" * 40,
        base_sha=BASE,
        installation_id=1,
    )
    middle, _ = store.enqueue(
        platform="github",
        owner="example",
        repo="project",
        pr_number=2,
        head_sha="b" * 40,
        base_sha=BASE,
        installation_id=1,
    )
    newest, _ = store.enqueue(
        platform="github",
        owner="example",
        repo="project",
        pr_number=3,
        head_sha="c" * 40,
        base_sha=BASE,
        installation_id=1,
    )
    claimed = store.claim_next("worker-a", lease_seconds=30, deadline_seconds=30)
    assert claimed is not None
    assert claimed.id == newest.id
    assert store.get(oldest.id).state == "queued"
    assert store.get(middle.id).state == "queued"
    store.mark_skipped(claimed.id, "test_done", "finished the fresh head")
    nxt = store.claim_next("worker-a", lease_seconds=30, deadline_seconds=30)
    assert nxt is not None and nxt.id == middle.id
    assert store.get(oldest.id).state == "queued"


def test_newer_head_can_be_claimed_while_older_head_runs(db: AppDatabase) -> None:
    store = _store(db)
    running = _running(store, sha="a" * 40, number=7)
    first_wait, _ = store.enqueue(
        platform="github",
        owner="hickoryai",
        repo="hickory-ai",
        pr_number=7,
        head_sha="b" * 40,
        base_sha=BASE,
        installation_id=42,
    )
    second_wait, _ = store.enqueue(
        platform="github",
        owner="hickoryai",
        repo="hickory-ai",
        pr_number=7,
        head_sha="c" * 40,
        base_sha=BASE,
        installation_id=42,
    )
    other, _ = store.enqueue(
        platform="github",
        owner="hickoryai",
        repo="hickory-ai",
        pr_number=9,
        head_sha="d" * 40,
        base_sha=BASE,
        installation_id=42,
    )
    assert store.get(running.id).state == "running"
    assert store.get(running.id).head_sha == "a" * 40
    assert store.get(first_wait.id).state == "superseded"
    assert second_wait.state == "queued"

    claimed = store.claim_next("worker-b", lease_seconds=30, deadline_seconds=30)
    assert claimed is not None
    assert claimed.id == other.id
    nxt = store.claim_next("worker-c", lease_seconds=30, deadline_seconds=30)
    assert nxt is not None
    assert nxt.id == second_wait.id
    assert store.get(running.id).state == "running"

    store.supersede_predecessors(nxt)
    old = store.get(running.id)
    assert (old.state, old.error_code, old.error_message) == (
        "superseded",
        "newer_head",
        nxt.head_sha,
    )
    assert store.get(other.id).state == "running"
    assert store.get(first_wait.id).state == "superseded"


@pytest.mark.parametrize("reader", ["explicit request", "posting reservation", "post recovery"])
def test_newer_head_leaves_older_result_available(db: AppDatabase, reader: str) -> None:
    store = _store(db)
    old = _running(store)
    if reader == "explicit request":
        joined, _ = store.request_review(
            owner=old.owner,
            repo=old.repo,
            pr_number=old.pr_number,
            head_sha=old.head_sha,
            base_sha=old.base_sha,
            installation_id=old.installation_id,
            title="change",
            delivery_key="test-reader",
            role=old.role,
            skill=old.skill,
        )
        assert joined.id == old.id
    elif reader == "posting reservation":
        assert store.begin_post(old.id)
    else:
        with store._cursor() as cur:
            cur.execute(
                "UPDATE auto_review_requests SET verify_pending_post = 1 WHERE id = ?", (old.id,)
            )
    store.enqueue(
        platform=old.platform,
        owner=old.owner,
        repo=old.repo,
        pr_number=old.pr_number,
        head_sha=HEAD_NEXT,
        base_sha=old.base_sha,
        installation_id=old.installation_id,
        role=old.role,
    )
    new = _claim(store)
    assert new.head_sha == HEAD_NEXT
    store.supersede_predecessors(new)
    assert store.get(old.id).state == "running"


def test_trial_config_stays_unpinned_without_an_account(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("KORY_SOURCE_AUTO_REVIEW_ACCOUNT", raising=False)
    config = trial_mira_config()
    assert config.llm.model == "auto"
    assert config.llm.review_model == "auto"
    assert config.llm.indexing_model == "auto"
    assert config.llm.security_model == "auto"
    compiled = "\n".join(path.read_text() for path in Path("src/mira/auto_review").rglob("*.py"))
    assert "59aa6fc18f3f4b929dd9d59a6f3bfc11" not in compiled
    with pytest.raises(ValueError, match="unknown review role"):
        skill_line("other")


def test_trial_filter_is_fixed_and_ignores_dashboard_overrides(
    db: AppDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    db.set_global_review_overrides(
        {"filter": {"confidence_threshold": 0.1, "max_comments": 50, "min_severity": "nitpick"}}
    )
    loaded = load_config()
    assert loaded.filter.max_comments == 50
    trial = trial_mira_config()
    assert trial.filter.confidence_threshold == 0.7
    assert trial.filter.max_comments == 5
    assert trial.filter.min_severity == "suggestion"
    assert trial.llm.model == "auto"
    assert trial.llm.kory_conversations is True
    assert trial.llm.kory_timeout_seconds == 1800
    assert trial.review.agentic_tools is True
    assert trial.review.auto_resolve_conversations is False
    assert trial.review.pr_summary == "disable"
    assert trial.review.overlap.enabled is False

    kept = filter_noise(
        [
            _comment("nit", "nitpick", 0.99, path="a.py", line=1),
            _comment("low", "suggestion", 0.65, path="a.py", line=2),
            _comment("borderline", "suggestion", 0.75, path="a.py", line=3),
        ],
        trial_filter(),
        review_round=1,
    )
    assert {item.title for item in kept} == {"borderline"}
    later = filter_noise(
        [_comment("borderline", "suggestion", 0.75, path="a.py", line=3)],
        trial_filter(),
        review_round=2,
    )
    assert later == []

    many = [_comment("blocker", "blocker", 0.9, path="a.py", line=1)]
    many.append(_comment("warning", "warning", 0.9, path="a.py", line=2))
    many.extend(
        _comment(f"suggestion {index}", "suggestion", 0.95, path=f"f{index}.py", line=3)
        for index in range(6)
    )
    capped = filter_noise(many, trial_filter(), review_round=1)
    assert [item.title for item in capped if item.severity >= Severity.WARNING] == [
        "blocker",
        "warning",
    ]
    assert len([item for item in capped if item.severity == Severity.SUGGESTION]) == 5


def test_build_trial_engine_does_not_load_dashboard_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _boom(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("load_config called")

    monkeypatch.setattr("mira.config.load_config", _boom)
    engine = build_trial_engine(provider=MagicMock(), transport=AsyncMock())
    assert isinstance(engine, ReviewEngine)
    assert engine.dry_run is True
    assert engine.registry_context is False
    assert engine.bot_name == "kory-source"
    assert engine.config.review.agentic_tools is True
    assert engine.config.llm.kory_conversations is True
    assert engine.config.llm.kory_timeout_seconds == 1800
    assert engine.config.llm.model == "auto"
    assert engine.llm.config.kory_conversations is True
    assert engine.llm is engine.indexing_llm
    assert engine.llm is engine.security_llm


async def test_registry_context_skips_registry_hooks(
    db: AppDatabase,
    monkeypatch: pytest.MonkeyPatch,
    sample_diff_text: str,
    sample_llm_response_text: str,
) -> None:
    calls = {"apply": 0, "finish": 0, "wrap": 0}

    async def _apply(*_args: object, **_kwargs: object) -> None:
        calls["apply"] += 1

    async def _finish(_engine: object, comments: list) -> list:
        calls["finish"] += 1
        return comments

    def _wrap(executor: object, _pr_info: object) -> object:
        calls["wrap"] += 1
        return executor

    async def _loop(_llm: object, _messages: object, _executor: object) -> str:
        return sample_llm_response_text

    async def _context(*_args: object, **_kwargs: object) -> str:
        return ""

    monkeypatch.setattr("mira.core.engine.apply_registry", _apply)
    monkeypatch.setattr("mira.core.engine.finish_registry", _finish)
    monkeypatch.setattr("mira.registry.prompt.with_registry_tool", _wrap)
    monkeypatch.setattr("mira.core.engine.agentic_review_loop", _loop)
    monkeypatch.setattr("mira.registry.review_context.render_code_context", _context)

    config = trial_mira_config()
    config.review.security_pass = False
    config.review.osv_scan = False
    config.review.secrets_scan = False
    config.review.self_critique = False
    config.review.walkthrough = False
    llm = MagicMock()
    llm.review = AsyncMock(return_value=sample_llm_response_text)
    llm.walkthrough = AsyncMock(return_value="{}")
    llm.count_tokens = MagicMock(return_value=10)
    llm.usage = {}
    provider = AsyncMock()
    provider.get_repo_tree = AsyncMock(return_value=["src/utils.py"])
    provider.get_file_content = AsyncMock(return_value="x = 1\n")
    pr_info = PRInfo(
        title="Trial",
        description="",
        base_branch="main",
        head_branch=HEAD,
        url="https://github.com/hickoryai/hickory-ai/pull/1",
        number=1,
        owner="hickoryai",
        repo="hickory-ai",
        head_sha=HEAD,
    )

    off = ReviewEngine(
        config=config,
        llm=llm,
        provider=provider,
        bot_name="kory-source",
        dry_run=True,
        registry_context=False,
    )
    await off.review_snapshot(pr_info, sample_diff_text)
    assert calls == {"apply": 0, "finish": 0, "wrap": 0}

    on = ReviewEngine(
        config=config,
        llm=llm,
        provider=provider,
        bot_name="kory-source",
        dry_run=True,
        registry_context=True,
    )
    await on.review_snapshot(pr_info, sample_diff_text)
    assert calls["apply"] >= 1
    assert calls["finish"] >= 1
    assert calls["wrap"] >= 1


@pytest.mark.parametrize(
    ("model", "company", "fallback"),
    [
        ("codex@seat/gpt-6.1-sol", "codex", "preferred_unavailable"),
        ("moonshot/kimi", "", "served_other_family"),
    ],
)
async def test_execute_records_served_fallback(
    db: AppDatabase, monkeypatch: pytest.MonkeyPatch, model: str, company: str, fallback: str
) -> None:
    store = _store(db)
    job = _running(store)
    _, poster = await _run(store, job, monkeypatch, actual_model=model)
    posted = store.get(job.id)
    assert posted is not None
    assert posted.state == "posted"
    audit = json.loads(posted.reviewer_routing_json)
    assert audit["served_model"] == model
    assert audit["served_company"] == company
    assert audit["fallback"] == fallback
    assert poster.review_body.splitlines()[-3:] == [
        "Code families: unknown  ",
        "Requested preference: grok then opus then sol  ",
        f"Fallback: {fallback}",
    ]


async def test_execute_posts_frozen_sha_once(
    db: AppDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _store(db)
    job = _running(store)
    engine, poster = await _run(store, job, monkeypatch)
    assert engine.snapshot_calls == 1
    assert engine.pr_calls == 0
    assert isinstance(engine.seen["provider"], ReadOnlySnapshotProvider)  # type: ignore[attr-defined]
    assert engine.seen["provider"].write_attempts == []  # type: ignore[attr-defined]
    assert poster.calls == [HEAD]
    assert poster.require_current_head is True
    assert HEAD in poster.review_body
    assert "Role: opinion" in poster.review_body
    assert poster.review_body.startswith(f"**{SECONDARY_LABEL}**")
    assert engine.skill_line == "[router: skill=review-pr, prefer=grok|opus|sol]"
    from mira.llm.kory import review_skill_line

    assert review_skill_line.get() is None
    posted = store.get(job.id)
    assert posted is not None
    assert posted.state == "posted"
    assert posted.posted_review_id == "77"

    again = await post_if_current(
        store,
        job.id,
        poster,
        _frozen(HEAD).pr_info(),
        ReviewResult(summary="again"),
        HEAD,
    )
    assert again == 77
    assert poster.calls == [HEAD]


@pytest.mark.parametrize(
    "outcome",
    ["posted", "empty", "exhausted", "new_head", "agentic", "agentic_exhausted", "unknown"],
)
@pytest.mark.usefixtures("clean_decision_review")
async def test_invalid_gate_review_recovers_on_the_same_head(
    db: AppDatabase, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    from mira.core.passes import agentic_review_loop
    from mira.llm.kory import KoryProvider

    store = _store(db)
    job = _running(store, role="gate")
    snapshot = _frozen(HEAD)
    monkeypatch.setenv("MIRA_KORY_ALLOW_UNTRACED", "1")
    monkeypatch.setattr(
        "mira.auto_review.runner.capture",
        AsyncMock(side_effect=lambda _reader, request, **_kwargs: _frozen(request.head_sha)),
    )
    reader = SimpleNamespace(
        get_pull=AsyncMock(return_value=snapshot.meta),
        freeze=AsyncMock(return_value=_frozen(HEAD_NEXT)),
        incremental=AsyncMock(side_effect=SnapshotError("diff_unavailable", "no delta")),
        pull_commits=AsyncMock(return_value=[]),
    )
    agentic = outcome.startswith("agentic")
    exhausted = outcome.endswith("exhausted")
    initial = "I will review the diff."
    if outcome == "empty":
        initial = ""
    elif agentic:
        initial = json.dumps(
            {"tool": "submit_review", "arguments": {"comments": None, "summary": "Incomplete."}}
        )
    # Each route line is asked twice: the first reply, then one resubmission.
    script = [
        ("unknown" if outcome == "unknown" else "claude/opus", initial),
        (
            "codex/sol",
            '{"comments": [], "summary": "Reviewed."}'
            if not exhausted
            else '{"comments": [{"path": "a.py"}], "summary": "Incomplete."}',
        ),
        (
            "grok/grok",
            "I will read the files."
            if exhausted
            else '{"comments": [], "summary": "Reviewed the new head."}',
        ),
    ]
    replies = iter(
        [reply for reply in script for _ in range(2)] if exhausted else [script[0], *script]
    )
    prompts: list[str] = []

    async def complete(request: dict) -> dict:
        body = request["body"]
        if body.get("close"):
            return {"state": "closed"}
        prompts.append(body["prompt"])
        if len(prompts) == 3:
            enqueued, inserted = store.enqueue(
                platform=job.platform,
                owner=job.owner,
                repo=job.repo,
                pr_number=job.pr_number,
                head_sha=job.head_sha,
                base_sha=job.base_sha,
                installation_id=job.installation_id,
                role=job.role,
                revive_unposted=True,
            )
            assert enqueued.id == job.id
            assert not inserted
            if outcome == "new_head":
                reader.get_pull.return_value = _frozen(HEAD_NEXT).meta
        model, reply = next(replies)
        answer = {"actual_model": model, "text": reply}
        if conversation := body.get("conversation_id"):
            answer["conversation"] = {"id": conversation, "opened": True}
        return answer

    class Engine(_Engine):
        async def review_snapshot(self, pr_info, diff_text, **kwargs):
            messages = [{"role": "user", "content": pr_info.head_sha}]
            if agentic:
                assert await agentic_review_loop(self.llm, messages, object())
            else:
                await self.llm.review(messages)
            return await super().review_snapshot(pr_info, diff_text, **kwargs)

    def factory(provider, transport):
        engine = Engine(provider)
        engine.llm = KoryProvider(trial_mira_config().llm, transport=complete, relay=False)
        return engine

    github = _Poster()

    async def poster(store_arg, request_id, pr_info, result, head_sha):
        return await post_if_current(store_arg, request_id, github, pr_info, result, head_sha)

    await execute_request(
        store, job, AsyncMock(return_value=reader), engine_factory=factory, poster=poster
    )

    assert "prefer=opus|sol|grok" in prompts[0]
    assert "prefer=opus|sol|grok" in prompts[1]
    assert "Your previous reply was rejected" in prompts[1]
    assert "prefer=sol|grok" in prompts[2]
    assert "Your previous reply was rejected" not in prompts[2]
    if outcome != "unknown":
        assert "exclude=claude*" in prompts[2]
    else:
        assert "exclude=" not in prompts[2]
    assert all(HEAD in prompt for prompt in prompts[:3])
    row = store.get(job.id)
    assert row is not None
    if outcome in {"posted", "empty", "agentic", "unknown"}:
        assert len(prompts) == 3
        assert github.calls == [HEAD]
        assert row.state == "posted"
    elif exhausted:
        assert len(prompts) == 6
        assert "prefer=grok" in prompts[4]
        assert github.calls == []
        assert (row.state, row.error_code) == ("queued", "review_output_invalid")
        assert row.output_retry_count == 1
        # The retry is due at once.
        again = store.claim_next("again", lease_seconds=60, deadline_seconds=60)
        assert again is not None and again.id == job.id
    else:
        assert len(prompts) == 4
        assert HEAD_NEXT in prompts[3]
        assert "exclude=" not in prompts[3]
        assert github.calls == [HEAD_NEXT]
        assert row.state == "superseded"


async def test_execute_advances_running_head_and_skips_paused_or_writes(
    db: AppDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _store(db)
    job = _running(store, sha=HEAD, number=9)
    newer, _ = store.enqueue(
        platform="github",
        owner="hickoryai",
        repo="hickory-ai",
        pr_number=9,
        head_sha=HEAD_NEXT,
        base_sha=BASE,
        installation_id=42,
    )
    engine, poster = await _run(store, job, monkeypatch)
    assert engine.snapshot_calls == 2
    assert poster.calls == [HEAD_NEXT]
    assert store.get(job.id).state == "superseded"
    assert store.get(newer.id).state == "posted"
    _drain(store)

    current = _running(store, sha=HEAD, number=10)
    set_paused(db, True)
    engine, poster = await _run(store, current, monkeypatch)
    assert engine.snapshot_calls == 1
    assert poster.calls == []
    skipped = store.get(current.id)
    assert skipped is not None
    assert skipped.state == "skipped"
    assert skipped.error_code == "paused"
    set_paused(db, False)

    blocked = _running(store, sha=HEAD_NEXT, number=11)
    engine, poster = await _run(store, blocked, monkeypatch, write="post_comment")
    assert poster.calls == []
    assert store.get(blocked.id).state == "skipped"
    assert store.get(blocked.id).error_code == "write_blocked"


async def test_an_oversized_seat_call_is_refused_without_waiting(
    db: AppDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("mira.auto_review.store.MAX_SEAT_BODY_BYTES", 1_000)
    store = _store(db)
    job = _running(store)
    call = seat_transport(store, job.id)({"body": {"prompt": "x" * 2_000, "timeout_seconds": 1800}})
    with pytest.raises(RouterTransportError) as caught:
        await asyncio.wait_for(call, timeout=3)
    assert caught.value.kind == "prompt_too_large"


async def test_seat_transport_round_trip(db: AppDatabase) -> None:
    store = _store(db)
    job = _running(store)
    transport = seat_transport(store, job.id)

    async def _answer() -> None:
        for _ in range(40):
            work = store.next_pending()
            if work is not None:
                assert work.prompt == "review this"
                assert work.stage == "review"
                assert work.model == ROUTEABLE_MODEL
                assert work.timeout_seconds == 1800
                assert store.answer_work(
                    work.id,
                    text='{"comments": []}',
                    actual_model=ROUTEABLE_MODEL,
                    conversation={"id": "conv-1", "opened": True},
                )
                return
            await asyncio.sleep(0.05)
        raise AssertionError("seat work was not parked")

    task = asyncio.create_task(
        transport(
            {
                "body": {
                    "prompt": "review this",
                    "model": ROUTEABLE_MODEL,
                    "timeout_seconds": 1800,
                }
            }
        )
    )
    await _answer()
    payload = await asyncio.wait_for(task, timeout=3)
    assert payload["text"] == '{"comments": []}'
    assert payload["actual_model"] == ROUTEABLE_MODEL
    assert payload["conversation"] == {"id": "conv-1", "opened": True}


async def test_review_close_is_delivered_after_the_review_ends(db: AppDatabase) -> None:
    store = _store(db)
    job = _running(store)
    turn_id = store.create_work(
        job.id, prompt="review", model=ROUTEABLE_MODEL, timeout_seconds=30, conversation_id="conv"
    )
    turn = store.claim_work("worker")
    assert turn is not None and turn.id == turn_id
    assert store.answer_work(turn.id, text="done", worker="worker", claim_id=turn.claim_id)

    transport = seat_transport(store, job.id, job.run_id)
    body = {"conversation_id": "conv", "close": True}
    assert await asyncio.wait_for(transport({"body": body}), 1) == {
        "state": "queued",
        "conversation_id": "conv",
    }
    assert store.begin_post(job.id)
    assert store.mark_posted(job.id, 123)

    assert store.claim_work("other-worker") is None
    close = store.claim_work("worker")
    assert close is not None and close.is_close
    assert not store.answer_work(close.id, worker="other-worker", claim_id=close.claim_id)
    assert store.answer_work(close.id, state="closed", worker="worker", claim_id=close.claim_id)
    assert store.claim_work("worker") is None


async def test_review_retry_does_not_receive_the_earlier_runs_close(db: AppDatabase) -> None:
    store = _store(db)
    job = _running(store)
    transport = seat_transport(store, job.id, job.run_id)
    await asyncio.wait_for(transport({"body": {"conversation_id": "conv", "close": True}}), 1)
    assert store.requeue_unposted(job.id)
    assert store.claim_work("worker") is None
    restarted = store.claim_next("next-run", lease_seconds=60, deadline_seconds=300)
    assert restarted is not None and restarted.id == job.id
    assert store.claim_work("worker") is None


def test_worker_routes_reuse_the_initialized_store(db: AppDatabase, monkeypatch) -> None:
    from mira.auto_review import routes

    monkeypatch.setattr(routes, "_db", lambda: db)
    store = routes._store()
    assert store._db is db
    assert routes._store() is store


@pytest.mark.parametrize(
    ("relay_state", "exception", "error", "reason"),
    [
        ("router_failed", None, "workstation_outage", "http_502:router_failed"),
        ({"message": "synthetic private detail"}, None, "workstation_outage", "http_502"),
        ("", httpx.ConnectError, "workstation_outage", "transport_connect"),
        ("", httpx.RemoteProtocolError, "workstation_outage", "transport_protocol"),
        ("", httpx.ReadError, "workstation_outage", "transport_error"),
        ("", httpx.ReadTimeout, "timeout", "transport_timeout"),
    ],
)
async def test_work_failure_reason_reaches_store_and_runner(
    db, monkeypatch, caplog, relay_state, exception, error, reason
):
    store = _store(db)
    job = _running(store, role="gate")
    monkeypatch.setenv("KORY_SOURCE_AUTO_REVIEW_TOKEN", "seat-secret")
    monkeypatch.setattr("mira.auto_review.runner.WORK_POLL_SECONDS", 0.01)
    caplog.set_level("INFO", logger="mira.auto_review.runner")
    private = "synthetic private detail"
    headers = {"Authorization": "Bearer seat-secret", "X-Kory-Source-Worker": "seat-a"}

    async def complete(body, timeout):
        if exception:
            raise exception(private)
        return 502, {"state": relay_state, "detail": private, "error": private, "message": private}

    async def receive_failure():
        with pytest.raises(RouterTransportError) as caught:
            await seat_transport(store, job.id)({"body": {"prompt": "review this"}})
        assert caught.value.kind == error

    async def check_answer(request):
        if request.method == "POST":
            assert json.loads(request.content) == {
                "error": error,
                "actual_model": "unknown",
                "failure_reason": reason,
            }

    async with AsyncClient(
        transport=ASGITransport(app=_api(db)),
        base_url="http://test",
        event_hooks={"request": [check_answer]},
    ) as client:
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(receive_failure())
            for _ in range(100):
                response = await client.get("/api/auto-review/work", headers=headers)
                if response.status_code != 204:
                    break
                await asyncio.sleep(0.01)
            assert response.status_code == 200
            item = response.json()
            assert await _complete_item(client, "http://test", complete, item, "seat-a") == error

        work = store.get_work(item["work_id"])
        assert (work.state, work.error_code, work.failure_reason) == ("failed", error, reason)
        assert f"request={job.id} work={work.id} error={error} reason={reason}" in caplog.text
        assert private not in repr(work)
        assert private not in caplog.text


async def test_work_failure_reason_ignores_hostile_legacy_and_stale_answers(db, monkeypatch):
    store = _store(db)
    job = _running(store, role="gate")
    monkeypatch.setenv("KORY_SOURCE_AUTO_REVIEW_TOKEN", "seat-secret")
    owner = {"Authorization": "Bearer seat-secret", "X-Kory-Source-Worker": "seat-a"}
    wrong = {**owner, "X-Kory-Source-Worker": "seat-b"}
    failure = {"error": "workstation_outage", "detail": "synthetic private detail"}

    async with AsyncClient(transport=ASGITransport(app=_api(db)), base_url="http://test") as client:
        for extra in (
            {},
            {"failure_reason": {"state": "timeout"}},
            {"failure_reason": "http_502:router_failed\nsynthetic private detail"},
            {"failure_reason": "http_502:unknown"},
        ):
            work_id = store.create_work(job.id, prompt="review this", model="", timeout_seconds=30)
            assert store.claim_work("seat-a").id == work_id
            path = f"/api/auto-review/work/{work_id}"
            valid = {**failure, "failure_reason": "http_503:workstation_outage"}
            assert (await client.post(path, headers=wrong, json=valid)).status_code == 409
            assert store.get_work(work_id).failure_reason == ""
            assert (
                await client.post(path, headers=owner, json={**failure, **extra})
            ).status_code == 200
            assert (await client.post(path, headers=owner, json=valid)).status_code == 409
            assert store.get_work(work_id).failure_reason == ""

        retry = store.create_work(job.id, prompt="review this", model="", timeout_seconds=30)
        assert store.claim_work("seat-b").id == retry
        response = await client.post(
            f"/api/auto-review/work/{retry}",
            headers=wrong,
            json={"text": "review result", "actual_model": "model", "failure_reason": "http_502"},
        )
        assert response.status_code == 200
        assert store.get_work(retry).failure_reason == ""


def test_work_failure_reason_adds_column_to_existing_database(db):
    if db._backend != "sqlite":
        pytest.skip("recreates the previous SQLite work schema")
    store = _store(db)
    work_id = store.create_work("", prompt="review this", model="", timeout_seconds=30)
    assert store.answer_work(work_id, error_code="workstation_outage")
    with store._cursor() as cur:
        cur.execute("ALTER TABLE auto_review_work DROP COLUMN failure_reason")

    work = _store(db).get_work(work_id)
    assert (work.state, work.error_code, work.failure_reason) == (
        "failed",
        "workstation_outage",
        "",
    )


async def _abandoned_standalone_call(store: AutoReviewStore, prompt: str, timeout: int) -> str:
    """A standalone call whose caller stopped waiting, as a timed-out write judge does."""
    transport = seat_transport(store)
    body = {"prompt": prompt, "model": ROUTEABLE_MODEL, "timeout_seconds": timeout}
    # Abandon a parked call, independent of how quickly a worker thread starts.
    # Cancellation during the insert itself is covered in test_review_api.
    task = asyncio.create_task(transport({"body": body}))
    try:
        async with asyncio.timeout(5):
            while await asyncio.to_thread(store.next_pending) is None:
                if task.done():
                    await task
                    pytest.fail("seat call returned before a worker answered")
                await asyncio.sleep(0.01)
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(task, timeout=0)
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    work = store.next_pending()
    assert work is not None and work.prompt == prompt
    return work.id


async def test_late_standalone_answer_is_kept_and_reused(
    db: AppDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    """HAI-15659: a worker answering after the write judge left is stored, not refused."""
    import mira.auto_review.store as store_module

    store = _store(db)
    work_id = await _abandoned_standalone_call(store, "judge these", timeout=45)
    assert store.get_work(work_id).state == "pending"
    assert store.answer_work(work_id, text='{"relation": "none"}', actual_model=ROUTEABLE_MODEL)

    # Inside the grace window a live caller might still read it.
    assert store.take_late_answer("judge these", ROUTEABLE_MODEL) is None
    monkeypatch.setattr(store_module, "LATE_ANSWER_GRACE_SECONDS", -60.0)
    assert store.take_late_answer("other prompt", ROUTEABLE_MODEL) is None
    assert store.take_late_answer("judge these", "other/model") is None

    body = {"prompt": "judge these", "model": ROUTEABLE_MODEL, "timeout_seconds": 45}
    payload = await asyncio.wait_for(seat_transport(store)({"body": body}), timeout=1)
    assert payload == {"text": '{"relation": "none"}', "actual_model": ROUTEABLE_MODEL}
    # Reused once, then gone, and no new call was queued for a worker.
    assert store.get_work(work_id) is None
    assert store.next_pending() is None


async def test_standalone_answer_after_its_deadline_is_still_refused(db: AppDatabase) -> None:
    store = _store(db)
    work_id = await _abandoned_standalone_call(store, "judge these", timeout=45)
    with store._cursor() as cur:
        cur.execute(
            "UPDATE auto_review_work SET deadline_at = ? WHERE id = ?", (time.time() - 1, work_id)
        )
    assert not store.answer_work(work_id, text="late", actual_model=ROUTEABLE_MODEL)


async def test_queue_cleanup_keeps_late_answers_for_the_recheck(db: AppDatabase) -> None:
    store = _store(db)
    answered = store.create_work("", prompt="a", model=ROUTEABLE_MODEL, timeout_seconds=1)
    assert store.answer_work(answered, text="kept", actual_model=ROUTEABLE_MODEL)
    abandoned = store.create_work("", prompt="b", model=ROUTEABLE_MODEL, timeout_seconds=1)
    with store._cursor() as cur:
        cur.execute(
            "UPDATE auto_review_work SET deadline_at = ? WHERE id IN (?, ?)",
            (time.time() - 600, answered, abandoned),
        )
    store.create_work("", prompt="c", model=ROUTEABLE_MODEL, timeout_seconds=1)
    assert store.get_work(answered) is not None
    assert store.get_work(abandoned) is None


@pytest.fixture
def store_clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The work store's wall clock, set by the test."""
    import mira.auto_review.store as store_module

    now = [time.time()]
    monkeypatch.setattr(store_module, "time", SimpleNamespace(time=lambda: now[0]))
    return now


def test_standalone_completion_window_starts_at_claim(
    db: AppDatabase, store_clock: list[float]
) -> None:
    """HAI-15659: a judgment that waited in the queue still gets its full turn."""
    store = _store(db)
    start = store_clock[0]
    work_id = store.create_work("", prompt="judge", model=ROUTEABLE_MODEL, timeout_seconds=60)

    store_clock[0] = start + 50
    claimed = store.claim_work("worker-a")
    assert claimed is not None and claimed.id == work_id
    assert store.get_work(work_id).deadline_at == start + 110

    # 65 s after the call was queued: refused before, accepted now.
    store_clock[0] = start + 65
    assert not store.answer_work(work_id, text="other", worker="worker-b")
    assert store.answer_work(work_id, text='{"relation": "none"}', worker="worker-a")
    assert not store.answer_work(work_id, text="again", worker="worker-a")
    assert store.get_work(work_id).text == '{"relation": "none"}'


def test_standalone_call_unclaimed_past_admission_is_never_run(
    db: AppDatabase, store_clock: list[float]
) -> None:
    store = _store(db)
    start = store_clock[0]
    work_id = store.create_work("", prompt="judge", model=ROUTEABLE_MODEL, timeout_seconds=60)
    store_clock[0] = start + 61
    assert store.claim_work("worker-a") is None
    assert not store.answer_work(work_id, text="late", worker="worker-a")
    assert store.get_work(work_id).deadline_at == start + 60


def test_standalone_takeover_is_bounded_and_refuses_the_replaced_worker(
    db: AppDatabase, store_clock: list[float]
) -> None:
    store = _store(db)
    start = store_clock[0]
    early = store.create_work("", prompt="early", model=ROUTEABLE_MODEL, timeout_seconds=60)
    store_clock[0] = start + 1
    late = store.create_work("", prompt="late", model=ROUTEABLE_MODEL, timeout_seconds=60)

    # A takeover inside the admission window restarts the completion window.
    store_clock[0] = start + 5
    assert store.claim_work("worker-a").id == early
    store_clock[0] = start + 40
    assert store.claim_work("worker-b").id == early
    assert store.get_work(early).deadline_at == start + 100
    assert not store.answer_work(early, text="replaced", worker="worker-a")
    assert store.answer_work(early, text="taken over", worker="worker-b")

    # One after it keeps the deadline it had, so no call outlives twice its timeout.
    store_clock[0] = start + 55
    assert store.claim_work("worker-a").id == late
    store_clock[0] = start + 90
    assert store.claim_work("worker-b").id == late
    assert store.get_work(late).deadline_at == start + 115
    assert not store.answer_work(late, text="replaced", worker="worker-a")
    store_clock[0] = start + 116
    assert not store.answer_work(late, text="expired", worker="worker-b")
    assert store.get_work(late).state == "pending"


async def test_post_review_pins_commit_and_comment_event() -> None:
    provider = GitHubProvider.__new__(GitHubProvider)

    async def _token() -> str:
        return "token"

    provider._token_supplier = _token
    pr_info = PRInfo(
        title="Trial",
        description="",
        base_branch="main",
        head_branch="feature",
        url="https://github.com/hickoryai/hickory-ai/pull/7",
        number=7,
        owner="hickoryai",
        repo="hickory-ai",
        head_sha=HEAD_NEXT,
    )
    result = ReviewResult(
        comments=[
            _comment("one", "warning", 0.9, path="a.py", line=1),
            _comment("two", "suggestion", 0.8, path="a.py", line=4),
        ],
        summary="frozen summary",
    )
    frozen = MagicMock()
    frozen.sha = HEAD
    review = MagicMock()
    review.id = 4242
    pull = MagicMock()
    pull.create_review.return_value = review
    repo = MagicMock()
    repo.get_commit.return_value = frozen
    repo.get_pull.return_value = pull
    github = MagicMock()
    github.get_repo.return_value = repo
    prefix = review_preamble(HEAD)
    review = rendered(
        result, bot_name="kory-source", commit_sha=HEAD, heading=prefix, comment_prefix=prefix
    )
    body = review.body
    assert body.startswith(prefix)

    with patch("mira.providers.github.Github", return_value=github):
        await provider.post_review(pr_info, review)

    repo.get_commit.assert_called_once_with(HEAD)
    pull.get_commits.assert_not_called()
    kwargs = pull.create_review.call_args.kwargs
    assert kwargs["event"] == "COMMENT"
    assert kwargs["commit"] is frozen
    assert kwargs["body"] == body
    assert "Mira Review Summary" not in kwargs["body"]
    assert len(kwargs["comments"]) == 2
    for comment in kwargs["comments"]:
        assert comment["body"].startswith(f"**{SECONDARY_LABEL}**")
        assert HEAD in comment["body"]
    assert provider.last_review_id == 4242

    latest = MagicMock()
    pull.get_commits.return_value = [latest]
    with patch("mira.providers.github.Github", return_value=github):
        await provider.post_review(pr_info, rendered(result))
    pull.get_commits.assert_called_once()
    assert pull.create_review.call_args.kwargs["commit"] is latest
    assert pull.create_review.call_args.kwargs["event"] == "COMMENT"


async def test_admin_can_replay_one_confirmed_legacy_gate(
    db: AppDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable(monkeypatch, db)
    store = _store(db)
    older = _running(store, sha=HEAD_NEXT, role="gate")
    assert store.requeue_unposted(older.id)
    gate = _running(store, role="gate")
    assert store.mark_skipped(gate.id, "review_failed", "review_failed")
    # Simulate an older request left on the queue by pre-fix recovery.
    with store._cursor() as cur:
        cur.execute("UPDATE auto_review_requests SET state = 'queued' WHERE id = ?", (older.id,))
    reader = AsyncMock()
    reader.get_pull.return_value = _frozen(HEAD_NEXT).meta
    executor = SimpleNamespace(
        store=store, reader_factory=AsyncMock(return_value=reader), wake=MagicMock()
    )
    monkeypatch.setattr("mira.auto_review.runner._executor", executor)

    body = {"request_id": gate.id, "head_sha": HEAD, "confirmed_failure": "invalid_model_output"}
    path = "/api/auto-review/replay-legacy-gate"
    admin = _session(db, admin=True)
    member = _session(db, admin=False)
    async with AsyncClient(transport=ASGITransport(app=_api(db)), base_url="http://test") as client:
        client.cookies.set(SESSION_COOKIE, member)
        assert (await client.post(path, json=body)).status_code == 403
        client.cookies.set(SESSION_COOKIE, admin)
        assert (
            await client.post(path, json={**body, "confirmed_failure": "unknown"})
        ).status_code == 422
        assert (await client.post(path, json=body)).status_code == 409
        assert store.get(gate.id).state == "skipped"

        reader.get_pull.return_value = _frozen(HEAD).meta
        set_paused(db, True)
        unavailable = await client.post(path, json=body)
        assert unavailable.status_code == 503
        assert unavailable.json()["error"]["code"] == "auto_review_paused"
        assert store.get(gate.id).state == "skipped"
        set_paused(db, False)
        response = await client.post(path, json=body)
        assert response.status_code == 202
        replacement = store.get(response.json()["request_id"])
        assert (replacement.head_sha, replacement.role, replacement.state) == (
            HEAD,
            "gate",
            "queued",
        )
        assert (await client.post(path, json=body)).status_code == 409
        assert store.get(older.id).state == "superseded"
        executor.wake.assert_called_once()


@pytest.mark.parametrize(
    ("role", "code", "posted_id", "newer"),
    [
        ("gate", "internal_error", None, False),
        ("opinion", "review_failed", None, False),
        ("gate", "review_failed", 123, False),
        ("gate", "review_failed", None, True),
    ],
)
def test_targeted_gate_replay_leaves_other_requests_untouched(
    db: AppDatabase, role: str, code: str, posted_id: int | None, newer: bool
) -> None:
    store = _store(db)
    request = _running(store, role=role)
    if posted_id:
        assert store.begin_post(request.id)
        assert store.mark_posted(request.id, posted_id)
    else:
        assert store.mark_skipped(request.id, code, code)
    fields = {
        "platform": request.platform,
        "owner": request.owner,
        "repo": request.repo,
        "pr_number": request.pr_number,
        "base_sha": request.base_sha,
        "installation_id": request.installation_id,
        "role": role,
    }
    if newer:
        next_request, inserted = store.enqueue(**fields, head_sha=HEAD_NEXT)
        assert inserted
    row, revived = store.enqueue(
        **fields, head_sha=HEAD, revive_unposted=True, legacy_gate_request_id=request.id
    )
    assert not revived
    assert (row.id, row.state) == (request.id, "posted" if posted_id else "skipped")
    if newer:
        assert store.get(next_request.id).state == "queued"


async def test_admin_switch_and_worker_routes(
    db: AppDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _api(db)
    transport = ASGITransport(app=app)
    admin = _session(db, admin=True)
    member = _session(db, admin=False)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        anonymous = await client.get("/api/auto-review/switch")
        assert anonymous.status_code == 401
        denied = await client.get(
            "/api/auto-review/switch",
            cookies={SESSION_COOKIE: member},
        )
        assert denied.status_code == 403
        monkeypatch.delenv(ENV_WORKER_HOST, raising=False)
        opened = await client.get("/api/auto-review/switch", cookies={SESSION_COOKIE: admin})
        assert opened.status_code == 200
        assert opened.json()["paused"] is False
        assert (
            opened.json()["worker_host"] == "the workstation with the logged-in router account pool"
        )
        monkeypatch.setenv(ENV_WORKER_HOST, "seat.example")
        named = await client.get("/api/auto-review/switch", cookies={SESSION_COOKIE: admin})
        assert named.status_code == 200
        assert named.json()["worker_host"] == "seat.example"
        assert opened.json()["review_event"] == "COMMENT"
        paused = await client.post(
            "/api/auto-review/switch",
            cookies={SESSION_COOKIE: admin},
            json={"paused": True},
        )
        assert paused.status_code == 200
        assert paused.json()["paused"] is True
        assert db.get_setting("auto_review_paused") == "1"

        worker = await client.get("/api/auto-review/work")
        assert worker.status_code == 401
        wrong = await client.get(
            "/api/auto-review/work",
            headers={"Authorization": "Bearer wrong-token"},
        )
        assert wrong.status_code == 401
        monkeypatch.setenv("KORY_SOURCE_AUTO_REVIEW_TOKEN", "seat-secret")
        empty = await client.get(
            "/api/auto-review/work",
            headers={"Authorization": "Bearer seat-secret"},
        )
        assert empty.status_code == 204
        switch_with_worker = await client.get(
            "/api/auto-review/switch",
            headers={"Authorization": "Bearer seat-secret"},
        )
        assert switch_with_worker.status_code == 401

        store = _store(db)
        job = _running(store, number=15)
        work_id = store.create_work(
            job.id,
            prompt="review this",
            model=ROUTEABLE_MODEL,
            timeout_seconds=1800,
        )
        polled = await client.get(
            "/api/auto-review/work",
            headers={"Authorization": "Bearer seat-secret"},
        )
        assert polled.status_code == 200
        body = polled.json()
        assert body["work_id"] == work_id
        assert body["body"]["prompt"] == "review this"
        answered = await client.post(
            f"/api/auto-review/work/{work_id}",
            headers={"Authorization": "Bearer seat-secret"},
            json={
                "text": '{"comments": []}',
                "actual_model": ROUTEABLE_MODEL,
                "conversation": {"id": "conv-9", "opened": True},
            },
        )
        assert answered.status_code == 200
        stored = store.get_work(work_id)
        assert stored is not None
        assert stored.state == "answered"
        assert json.loads(stored.conversation_json)["id"] == "conv-9"


async def test_worker_stays_stopped_until_the_flag_is_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("KORY_SOURCE_AUTO_REVIEW", raising=False)
    assert await run_worker() == 0
    monkeypatch.setenv("KORY_SOURCE_AUTO_REVIEW", "1")
    monkeypatch.delenv("KORY_SOURCE_URL", raising=False)
    monkeypatch.delenv("KORY_SOURCE_AUTO_REVIEW_TOKEN", raising=False)
    assert await run_worker() == 2


async def test_auto_review_routes_are_mounted() -> None:
    app = create_app(
        app_auth=GitHubAppAuth(app_id="12345", private_key="fake-key"),
        webhook_secret="test-secret",
        bot_name="mira-bot",
    )
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/api/auto-review/switch")
    assert response.status_code == 401


async def test_executor_starts_every_queued_review_and_cancels_all_on_stop(
    db: AppDatabase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _store(db)
    for number in range(30):
        store.enqueue(
            platform="github",
            owner="example",
            repo="project",
            pr_number=number,
            head_sha=HEAD,
            base_sha=BASE,
            installation_id=1,
        )
    started: list[str] = []
    cancelled: list[str] = []
    full = asyncio.Event()

    async def execute(store, job, reader_factory, **_kwargs):
        started.append(job.id)
        if len(started) == 30:
            full.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.append(job.id)

    # An old cap setting is ignored. Reviews have no concurrency cap.
    monkeypatch.setenv("KORY_SOURCE_AUTO_REVIEW_CONCURRENCY", "3")
    monkeypatch.setattr("mira.auto_review.runner.execute_request", execute)
    executor = AutoReviewExecutor(store, AsyncMock())
    await executor.start()
    try:
        await asyncio.wait_for(full.wait(), 2)
        assert len(executor._tasks) == 30
        assert store.claim_next("other", lease_seconds=30, deadline_seconds=30) is None
    finally:
        await executor.stop()
    assert len(started) == 30
    assert set(cancelled) == set(started)
    assert all(store.get(job).state == "queued" for job in started)
    assert all(store.get(job).error_code == "" for job in started)
    assert all(store.get(job).posted_review_id == "" for job in started)


async def test_worker_picks_up_a_call_queued_halfway_through_the_idle_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("KORY_SOURCE_AUTO_REVIEW", "1")
    monkeypatch.setenv("KORY_SOURCE_URL", "https://source.test")
    monkeypatch.setenv("KORY_SOURCE_AUTO_REVIEW_TOKEN", "seat-secret")
    empty = asyncio.Event()
    ready = asyncio.Event()
    started = asyncio.Event()

    async def handle(request: Request) -> Response:
        if request.url.path == "/api/auto-review/work":
            if not ready.is_set():
                empty.set()
                return Response(204)
            if started.is_set():
                return Response(204)
            return Response(
                200,
                json={"work_id": "call", "request_id": "review", "body": {"prompt": "review"}},
            )
        if request.url.path == "/api/agent/llm-complete":
            started.set()
            return Response(200, json={"text": "done", "actual_model": ROUTEABLE_MODEL})
        return Response(200, json={})

    async with AsyncClient(transport=MockTransport(handle)) as client:
        worker = asyncio.create_task(run_worker(client=client))
        try:
            await asyncio.wait_for(empty.wait(), 2)
            # An arrival halfway through the one-second wait has half of the
            # pickup target left for the next poll and delivery.
            await asyncio.sleep(0.5)
            ready.set()
            await asyncio.wait_for(started.wait(), 1)
        finally:
            worker.cancel()
            with pytest.raises(asyncio.CancelledError):
                await worker


async def test_worker_runs_every_call_at_once_without_duplicate_dispatch(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO", logger="mira.auto_review.worker")
    monkeypatch.setenv("KORY_SOURCE_AUTO_REVIEW", "1")
    monkeypatch.setenv("KORY_SOURCE_URL", "https://source.test")
    monkeypatch.setenv("KORY_SOURCE_AUTO_REVIEW_TOKEN", "test-secret")
    # An old cap setting is ignored. Calls below the machine's limit all run.
    monkeypatch.setenv("KORY_SOURCE_AUTO_REVIEW_CALL_CONCURRENCY", "2")
    monkeypatch.setenv("KORY_SOURCE_WORKER_REVIEW_LIMIT", "30")
    monkeypatch.setattr("mira.auto_review.worker.POLL_SECONDS", 0.01)
    pending = [f"call-{number}" for number in range(30)]
    calls = []
    running = set()
    answers = []
    all_running = asyncio.Event()
    release = asyncio.Event()

    async def handle(request: Request) -> Response:
        if request.url.path == "/api/auto-review/work":
            assert request.method == "POST"
            exclude = json.loads(request.content)["exclude"]
            assert running <= set(exclude)
            item = next((key for key in pending if key not in exclude), None)
            if item is None:
                return Response(204)
            return Response(
                200,
                json={
                    "work_id": item,
                    "request_id": "review",
                    "stage": "decisions",
                    "body": {"prompt": item},
                    "timeout_seconds": 30,
                },
            )
        if request.url.path == "/api/agent/llm-complete":
            key = json.loads(request.content)["prompt"]
            calls.append(key)
            running.add(key)
            if len(running) == len(pending):
                all_running.set()
            try:
                await release.wait()
                return Response(200, json={"text": "review", "actual_model": ROUTEABLE_MODEL})
            finally:
                running.remove(key)
        answers.append(request.url.path.rsplit("/", 1)[-1])
        return Response(200, json={})

    async with AsyncClient(transport=MockTransport(handle)) as client:
        worker = asyncio.create_task(run_worker(client=client))
        try:
            await asyncio.wait_for(all_running.wait(), 2)
            assert sorted(calls) == sorted(pending)
            assert answers == []
        finally:
            worker.cancel()
            with pytest.raises(asyncio.CancelledError):
                await worker
        assert not running
        assert not client.is_closed
    turns = [
        record.getMessage() for record in caplog.records if "auto review AI turn" in record.message
    ]
    assert len(turns) == len(pending)
    assert all("stage=decisions duration_seconds=" in turn for turn in turns)


def _worker_env(monkeypatch: pytest.MonkeyPatch, poll_timeout: float) -> None:
    monkeypatch.setenv("KORY_SOURCE_AUTO_REVIEW", "1")
    monkeypatch.setenv("KORY_SOURCE_URL", "https://source.test")
    monkeypatch.setenv("KORY_SOURCE_AUTO_REVIEW_TOKEN", "test-secret")
    monkeypatch.setattr("mira.auto_review.worker.POLL_SECONDS", 0.01)
    monkeypatch.setattr("mira.auto_review.worker.POLL_TIMEOUT", poll_timeout, raising=False)


async def _stop(worker: asyncio.Task) -> None:
    worker.cancel()
    with pytest.raises(asyncio.CancelledError):
        await worker


async def test_worker_cancels_a_superseded_call_and_can_take_the_replacement(db, monkeypatch):
    store = _store(db)
    old = _running(store, role="opinion")
    old_work = store.create_work(old.id, prompt="old call", model="", timeout_seconds=30)
    _worker_env(monkeypatch, 1.0)
    started = asyncio.Event()
    cancelled = asyncio.Event()
    new_finished = asyncio.Event()

    async def complete(body, _timeout):
        if body["prompt"] == "old call":
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        new_finished.set()
        return 200, {"text": "review", "actual_model": ROUTEABLE_MODEL}

    async with AsyncClient(transport=ASGITransport(app=_api(db))) as client:
        worker = asyncio.create_task(run_worker(client=client, complete=complete, worker="seat-a"))
        try:
            async with asyncio.timeout(5):
                await started.wait()
                store.enqueue(
                    platform=old.platform,
                    owner=old.owner,
                    repo=old.repo,
                    pr_number=old.pr_number,
                    head_sha=HEAD_NEXT,
                    base_sha=old.base_sha,
                    installation_id=old.installation_id,
                    role=old.role,
                )
                new = _claim(store)
                store.supersede_predecessors(new)
                store.create_work(new.id, prompt="new call", model="", timeout_seconds=30)
                await new_finished.wait()
                await cancelled.wait()
                assert not store.answer_work(old_work, worker="seat-a", text="obsolete")
        finally:
            await _stop(worker)


async def test_worker_gets_a_call_back_after_its_answer_is_lost(db, monkeypatch):
    store = _store(db)
    job = _running(store, role="gate")
    work_id = store.create_work(job.id, prompt="review this", model="", timeout_seconds=30)
    _worker_env(monkeypatch, 1.0)
    service = ASGITransport(app=_api(db))
    lost = asyncio.Event()
    offers, relayed = [], []
    finish = asyncio.Event()

    async def handle(request: Request) -> Response:
        response = await service.handle_async_request(request)
        await response.aread()
        if request.url.path == "/api/auto-review/work" and response.status_code == 200:
            offers.append(json.loads(response.content)["work_id"])
            if not lost.is_set():
                lost.set()
                await asyncio.Event().wait()
        return Response(response.status_code, content=response.content)

    async def complete(body, timeout):
        relayed.append(body["prompt"])
        await finish.wait()
        return 200, {"text": "review", "actual_model": ROUTEABLE_MODEL}

    other = {"Authorization": "Bearer test-secret", "X-Kory-Source-Worker": "seat-b"}

    async def other_poll() -> int:
        async with AsyncClient(transport=service, base_url="https://source.test") as seat_b:
            path = "/api/auto-review/work"
            return (await seat_b.post(path, headers=other, json={})).status_code

    async def until(done) -> None:
        async with asyncio.timeout(10):
            while not done():
                await asyncio.sleep(0.01)

    async with AsyncClient(transport=MockTransport(handle)) as client:
        worker = asyncio.create_task(run_worker(client=client, complete=complete, worker="seat-a"))
        try:
            await asyncio.wait_for(lost.wait(), 10)
            assert relayed == []
            assert await other_poll() == 204
            await until(lambda: relayed)
            assert await other_poll() == 204
            finish.set()
            await until(lambda: store.get_work(work_id).state == "answered")
        finally:
            await _stop(worker)
    assert offers == [work_id, work_id]
    assert len(relayed) == 1
    assert store.get_work(work_id).text == "review"


async def test_running_call_outlives_an_unanswered_poll(monkeypatch, caplog):
    _worker_env(monkeypatch, 0.05)
    monkeypatch.setenv("KORY_SOURCE_WORKER_REVIEW_LIMIT", "2")
    excluded, answers = [], []
    asked_again, answered = asyncio.Event(), asyncio.Event()

    async def handle(request: Request) -> Response:
        if request.url.path == "/api/auto-review/work":
            excluded.append(json.loads(request.content)["exclude"])
            if len(excluded) == 1:
                item = {"work_id": "call", "request_id": "review", "timeout_seconds": 30}
                return Response(200, json={**item, "body": {"prompt": "private prompt"}})
            if len(excluded) == 2:
                await asyncio.Event().wait()
            asked_again.set()
            return Response(204)
        if request.url.path == "/api/agent/llm-complete":
            await asked_again.wait()
            return Response(200, json={"text": "review", "actual_model": ROUTEABLE_MODEL})
        answers.append(json.loads(request.content))
        answered.set()
        return Response(200, json={})

    async with AsyncClient(transport=MockTransport(handle)) as client:
        worker = asyncio.create_task(run_worker(client=client))
        try:
            await asyncio.wait_for(answered.wait(), 5)
        finally:
            await _stop(worker)
    assert excluded[:3] == [[], ["call"], ["call"]]
    assert [answer["text"] for answer in answers] == ["review"]
    [record] = [r for r in caplog.records if "poll unanswered" in r.getMessage()]
    seconds, active, in_a_row = record.args
    assert seconds >= 0.04 and (active, in_a_row) == (1, 1)
    assert record.exc_info is None
    for private in ("test-secret", "source.test", "private prompt"):
        assert private not in record.getMessage()


async def test_only_two_unanswered_polls_in_a_row_are_short(monkeypatch):
    _worker_env(monkeypatch, 0.05)
    monkeypatch.setattr("mira.auto_review.worker.CALL_TIMEOUT", 0.2)
    # An error reply leaves the count alone. A successful answer resets it.
    replies = [None, None, None, 500, None, 204, None, None, None]
    limits = []
    done = asyncio.Event()
    timeout = asyncio.timeout

    def record(delay):
        limits.append(delay)
        return timeout(delay)

    async def handle(request: Request) -> Response:
        if not replies:
            done.set()
        status = replies.pop(0) if replies else None
        if status is None:
            await asyncio.Event().wait()
        return Response(status)

    monkeypatch.setattr(asyncio, "timeout", record)
    async with AsyncClient(transport=MockTransport(handle)) as client:
        worker = asyncio.create_task(run_worker(client=client))
        try:
            await asyncio.wait_for(done.wait(), 10)
        finally:
            await _stop(worker)
    short, long = 0.05, 0.2
    assert limits[:9] == [short, short, long, long, long, long, short, short, long]


async def test_poll_excludes_in_flight_work_without_mutating_it(
    db: AppDatabase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable(monkeypatch, db)
    monkeypatch.setenv("KORY_SOURCE_AUTO_REVIEW_TOKEN", "seat-secret")
    store = _store(db)
    job = _running(store)
    in_flight = [
        store.create_work(job.id, prompt=f"busy {n}", model=ROUTEABLE_MODEL, timeout_seconds=30)
        for n in range(25)
    ]
    last = store.create_work(job.id, prompt="next", model=ROUTEABLE_MODEL, timeout_seconds=30)
    async with AsyncClient(transport=ASGITransport(app=_api(db)), base_url="http://test") as client:
        headers = {"Authorization": "Bearer seat-secret"}
        response = await client.post(
            "/api/auto-review/work", headers=headers, json={"exclude": in_flight}
        )
        assert response.status_code == 200
        assert response.json()["work_id"] == last
        assert response.json()["queue_wait_seconds"] >= 0
        response = await client.post(
            "/api/auto-review/work", headers=headers, json={"exclude": [*in_flight, last]}
        )
        assert response.status_code == 204
        # The query form still serves a worker that predates the body form.
        response = await client.get(
            "/api/auto-review/work",
            headers=headers,
            params=[("exclude", work_id) for work_id in in_flight],
        )
        assert response.status_code == 200
        assert response.json()["work_id"] == last
        response = await client.post(
            "/api/auto-review/work", headers=headers, json={"exclude": "not-a-list"}
        )
        assert response.status_code == 422
    assert all(store.get_work(work_id).state == "pending" for work_id in [*in_flight, last])


@pytest.mark.parametrize("claim", [True, False])
async def test_poll_claim_and_renewal_leave_the_loop(db, monkeypatch, claim):
    _enable(monkeypatch, db)
    monkeypatch.setenv("KORY_SOURCE_AUTO_REVIEW_TOKEN", "seat-secret")
    loop_thread = threading.get_ident()
    claims = []

    def claim_work(self, worker, exclude, *, claim=True, **_pool):
        claims.append((threading.get_ident(), worker, exclude, claim))

    monkeypatch.setattr(AutoReviewStore, "claim_work", claim_work)
    async with AsyncClient(transport=ASGITransport(app=_api(db)), base_url="http://test") as client:
        response = await client.post(
            "/api/auto-review/work",
            headers={"Authorization": "Bearer seat-secret", "X-Kory-Source-Worker": "seat-1"},
            json={"exclude": ["call-1"], "claim": claim},
        )
    assert response.status_code == 204
    [(thread, worker, exclude, claiming)] = claims
    assert thread != loop_thread
    assert (worker, exclude, claiming) == ("seat-1", ("call-1",), claim)


# --- Transient GitHub posting failures -------------------------------------


def _server_error(status: int = 500) -> Exception:
    from github import GithubException

    from mira.exceptions import ProviderError

    try:
        raise GithubException(status, {"message": "Server Error"}, None)
    except GithubException as exc:
        try:
            raise ProviderError(f"Failed to post review: {exc}") from exc
        except ProviderError as wrapped:
            return wrapped


class _FlakyProvider:
    """Fails the first ``failures`` posts; ``landed`` reviews appear on listing."""

    def __init__(self, failures: list[Exception], *, landed_after_failure: bool = False) -> None:
        self.failures = list(failures)
        self.landed_after_failure = landed_after_failure
        self.landed: int | None = None
        self.post_calls = 0
        self.find_calls: list[str] = []
        self.statuses: list[str] = []
        self.last_review_id = 0

    async def post_review(self, pr_info: PRInfo, rendered: RenderedReview) -> list[int]:
        self.post_calls += 1
        if self.failures:
            exc = self.failures.pop(0)
            if self.landed_after_failure:
                self.landed = 555
            raise exc
        self.last_review_id = 77
        return [1]

    async def find_review_with_marker(self, pr_info: PRInfo, marker: str) -> int | None:
        self.find_calls.append(marker)
        return self.landed

    async def post_commit_status(self, _pr, _sha, state, _description, _context, _url) -> None:
        self.statuses.append(state)


async def _execute(
    store: AutoReviewStore, job, monkeypatch: pytest.MonkeyPatch, provider: object
) -> _Engine:
    async def _capture(_reader: object, req, **_kwargs) -> FrozenSnapshot:
        return _frozen(req.head_sha)

    monkeypatch.setattr("mira.auto_review.runner.capture", _capture)
    engine = _Engine()

    async def _post(store_arg, request_id, pr_info, result, head_sha) -> int | None:
        return await post_if_current(store_arg, request_id, provider, pr_info, result, head_sha)

    async def _reader(_owner: str, _repo: str, _installation: int) -> object:
        snapshot = _frozen(job.head_sha)
        return SimpleNamespace(
            get_pull=AsyncMock(return_value=snapshot.meta),
            freeze=AsyncMock(return_value=snapshot),
            incremental=AsyncMock(return_value=snapshot),
            pull_commits=AsyncMock(return_value=[]),
        )

    await execute_request(store, job, _reader, engine_factory=lambda *_: engine, poster=_post)
    return engine


def _gate_running(store: AutoReviewStore):
    row, inserted = store.enqueue(
        platform="github",
        owner="hickoryai",
        repo="hickory-ai",
        pr_number=7,
        head_sha=HEAD,
        base_sha=BASE,
        installation_id=42,
        role="gate",
        skill="review-gate",
    )
    assert inserted
    job = store.claim_next("worker-a", lease_seconds=60, deadline_seconds=60)
    assert job is not None and job.id == row.id
    return job


def _backoff_over(store: AutoReviewStore, request_id: str) -> None:
    with store._cursor() as cur:
        cur.execute("UPDATE auto_review_requests SET retry_at = 1 WHERE id = ?", (request_id,))


async def test_server_error_on_post_requeues_and_later_attempt_posts_once(
    db: AppDatabase, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    store = _store(db)
    job = _running(store)
    provider = _FlakyProvider([_server_error(500)])

    first = await _execute(store, job, monkeypatch, provider)

    row = store.get(job.id)
    assert first.snapshot_calls == 1
    assert row.state == "queued"
    assert row.posted_review_id == ""  # the reservation is released
    assert row.error_code == "post_transient"
    assert row.post_attempts == 1
    assert row.retry_at > time.time()
    assert row.retry_result_json
    assert "auto review post deferred" in caplog.text
    assert job.id in caplog.text
    # Not claimable during the backoff.
    assert store.claim_next("worker-b", lease_seconds=60, deadline_seconds=60) is None

    _backoff_over(store, job.id)
    again = store.claim_next("worker-b", lease_seconds=60, deadline_seconds=60)
    assert again is not None and again.id == job.id
    second = await _execute(store, again, monkeypatch, provider)

    row = store.get(job.id)
    assert second.snapshot_calls == 0  # the finished review was kept
    assert row.state == "posted"
    assert row.posted_review_id == "77"
    assert row.retry_result_json == ""
    assert provider.post_calls == 2  # one failed write, one review
    assert provider.find_calls == [review_preamble(HEAD, "opinion")] * 3


@pytest.mark.usefixtures("clean_decision_review")
async def test_server_error_after_review_landed_adopts_it(
    db: AppDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MIRA_GITHUB_COMMIT_STATUS", "1")
    store = _store(db)
    job = _gate_running(store)
    provider = _FlakyProvider([_server_error(502)], landed_after_failure=True)

    await _execute(store, job, monkeypatch, provider)

    row = store.get(job.id)
    assert row.state == "posted"
    assert row.posted_review_id == "555"
    assert provider.post_calls == 1
    assert provider.statuses == ["success"]
    assert provider.find_calls[-1] == review_preamble(HEAD, "gate")


async def test_an_unchecked_review_posts_as_the_main_review_and_passes_its_status(
    db: AppDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MIRA_GITHUB_COMMIT_STATUS", "1")
    monkeypatch.setattr("mira.registry.review_decisions.get_registry", lambda **kwargs: None)
    store = _store(db)
    job = _gate_running(store)
    provider = _FlakyProvider([])

    await _execute(store, job, monkeypatch, provider)
    row = store.get(job.id)
    assert (row.state, row.required_check_incomplete, row.seat_retry_count) == ("posted", 0, 0)
    assert provider.post_calls == 1
    assert provider.statuses == ["success"]


async def test_retry_adopts_review_that_appeared_after_the_failure(
    db: AppDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _store(db)
    job = _running(store)
    provider = _FlakyProvider([_server_error(500)])
    await _execute(store, job, monkeypatch, provider)
    assert store.get(job.id).state == "queued"

    provider.landed = 999  # GitHub's listing caught up
    _backoff_over(store, job.id)
    again = store.claim_next("worker-b", lease_seconds=60, deadline_seconds=60)
    await _execute(store, again, monkeypatch, provider)

    row = store.get(job.id)
    assert row.state == "posted"
    assert row.posted_review_id == "999"
    assert provider.post_calls == 1


async def test_client_error_on_post_still_fails(
    db: AppDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _store(db)
    job = _running(store)
    provider = _FlakyProvider([_server_error(404)])

    await _execute(store, job, monkeypatch, provider)

    row = store.get(job.id)
    assert row.state == "skipped"
    assert row.error_code == "post_failed"
    assert provider.post_calls == 1


async def test_transient_failures_stop_after_the_retry_window(
    db: AppDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mira.auto_review.poster import POST_RETRY_WINDOW_SECONDS

    store = _store(db)
    job = _running(store)
    with store._cursor() as cur:
        cur.execute(
            "UPDATE auto_review_requests SET post_attempts = 12, post_retry_since = ? WHERE id = ?",
            (time.time() - POST_RETRY_WINDOW_SECONDS - 1, job.id),
        )
    provider = _FlakyProvider([_server_error(503)])

    await _execute(store, job, monkeypatch, provider)

    row = store.get(job.id)
    assert row.state == "skipped"
    assert row.error_code == "post_transient_failed"
    assert "13 attempts" in row.error_message
    assert row.posted_review_id == ""


def test_transient_post_errors_are_classified_from_the_chain() -> None:
    import requests
    from github import GithubException, RateLimitExceededException

    from mira.auto_review.poster import is_transient_post_error
    from mira.exceptions import ProviderError, StaleReviewError

    def wrapped(cause: BaseException) -> ProviderError:
        try:
            raise cause
        except BaseException as exc:
            try:
                raise ProviderError(f"Failed to post review: {exc}") from exc
            except ProviderError as outer:
                return outer

    assert is_transient_post_error(_server_error(500))
    assert is_transient_post_error(_server_error(429))
    assert is_transient_post_error(
        wrapped(requests.exceptions.RetryError("too many 500 error responses"))
    )
    assert is_transient_post_error(
        ProviderError(
            "Failed to post review: (Caused by ResponseError('too many 502 error responses'))"
        )
    )
    assert is_transient_post_error(wrapped(requests.exceptions.ConnectionError("reset")))
    assert is_transient_post_error(wrapped(TimeoutError()))
    assert is_transient_post_error(
        wrapped(RateLimitExceededException(403, {"message": "secondary rate limit"}, None))
    )
    assert is_transient_post_error(
        wrapped(GithubException(403, {"message": "You have exceeded a secondary rate limit"}, None))
    )
    assert not is_transient_post_error(
        wrapped(GithubException(403, {"message": "Forbidden"}, None))
    )
    assert not is_transient_post_error(_server_error(422))
    assert not is_transient_post_error(StaleReviewError("moved"))
    assert not is_transient_post_error(ProviderError("PR has no commits"))


def test_stored_review_result_round_trips() -> None:
    from mira.auto_review.result_codec import dump_result, load_result
    from mira.models import (
        FileChangeType,
        KeyIssue,
        WalkthroughConfidenceScore,
        WalkthroughEffort,
        WalkthroughFileEntry,
        WalkthroughResult,
    )

    result = ReviewResult(
        comments=[_comment("one", "blocker", 0.9, path="a.py", line=3)],
        key_issues=[KeyIssue(issue="x", path="a.py", line=3)],
        summary="s",
        walkthrough=WalkthroughResult(
            summary="w",
            file_changes=[WalkthroughFileEntry("a.py", FileChangeType.MODIFIED, "d")],
            effort=WalkthroughEffort(1, "low", 5),
            confidence_score=WalkthroughConfidenceScore(5, "high", "fine"),
        ),
        actual_models=["m"],
        decisions_section="decisions",
        required_check_incomplete=True,
        audit=[{"dropped": 1}],
    )
    loaded = load_result(dump_result(result))
    assert loaded == replace(result, audit=[])
    assert loaded.comments[0].severity is Severity.BLOCKER
    assert load_result("") is None
    assert load_result("{not json") is None


async def test_ready_for_review_after_failed_request_enqueues_again(
    db: AppDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable(monkeypatch, db)
    store = _store(db)
    job = _running(store)
    assert store.begin_post(job.id)
    assert store.mark_skipped(job.id, "post_transient_failed", "boom")

    status, _ = await _dispatch(db, _payload(action="ready_for_review"), monkeypatch)

    assert status == "processing"
    fresh = store.get_by_head("hickoryai", "hickory-ai", 7, HEAD, role="opinion")
    assert fresh is not None
    assert fresh.id != job.id
    assert fresh.state == "queued"
    assert (fresh.error_code, fresh.posted_review_id, fresh.interrupt_count) == ("", "", 0)
    assert store.get(job.id) is None


async def test_posted_queued_and_running_heads_stay_deduplicated(
    db: AppDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable(monkeypatch, db)
    store = _store(db)
    job = _running(store)
    assert store.begin_post(job.id)
    assert store.mark_posted(job.id, 4)

    for action in ("ready_for_review", "reopened", "synchronize"):
        await _dispatch(db, _payload(action=action), monkeypatch)
    posted = store.get(job.id)
    assert (posted.state, posted.posted_review_id) == ("posted", "4")

    rows = {row.role: row for row in store.list_for_head("hickoryai", "hickory-ai", 7, HEAD)}
    gate = rows["gate"]
    assert gate.state == "queued"
    await _dispatch(db, _payload(action="ready_for_review"), monkeypatch)
    assert store.get(gate.id).state == "queued"
    running = store.claim_next("worker-a", lease_seconds=60, deadline_seconds=60)
    assert running is not None and running.id == gate.id
    await _dispatch(db, _payload(action="ready_for_review"), monkeypatch)
    assert store.get(gate.id).state == "running"
    assert len(store.list_for_head("hickoryai", "hickory-ai", 7, HEAD)) == 2


async def test_current_head_post_sends_create_review_exactly_once() -> None:
    from github import GithubException

    from mira.auto_review.poster import is_transient_post_error
    from mira.exceptions import ProviderError
    from mira.providers.github import _single_post_retry

    provider = GitHubProvider("token")
    pull = MagicMock()
    pull.head.sha = HEAD
    pull.create_review.side_effect = GithubException(500, {"message": "Server Error"}, None)
    repo = MagicMock()
    repo.get_pull.return_value = pull
    client = MagicMock()
    client.get_repo.return_value = repo
    provider._make_single_post_client = lambda _token: client  # type: ignore[method-assign]
    provider._make_client = MagicMock(side_effect=AssertionError("retrying client"))  # type: ignore[method-assign]
    pr_info = _frozen(HEAD).pr_info()

    with pytest.raises(ProviderError) as raised:
        await provider.post_review(
            pr_info,
            rendered(ReviewResult(), commit_sha=HEAD, heading="ready", require_current_head=True),
        )

    assert pull.create_review.call_count == 1
    assert is_transient_post_error(raised.value)
    # The transport resends reads but never the POST.
    policy = _single_post_retry()
    assert policy.is_retry("GET", 502)
    assert not policy.is_retry("POST", 500)
    assert not policy.is_retry("POST", 403)


def _rated(score: int) -> ReviewResult:
    from mira.models import WalkthroughConfidenceScore, WalkthroughResult

    return ReviewResult(
        summary="rated",
        walkthrough=WalkthroughResult(
            summary="w", confidence_score=WalkthroughConfidenceScore(score, "label", "reason")
        ),
    )


async def _post_rated(store: AutoReviewStore, score: int) -> str:
    job = _running(store)
    review_id = await post_if_current(
        store, job.id, _FlakyProvider([]), _frozen(HEAD).pr_info(), _rated(score), HEAD
    )
    assert review_id == 77
    row = store.get(job.id)
    assert (row.state, row.posted_confidence) == ("posted", score)
    return job.id


@pytest.mark.parametrize("action", ["ready_for_review", "reopened", "opened"])
async def test_posted_five_of_five_head_is_final_on_non_push_events(
    db: AppDatabase, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    _enable(monkeypatch, db)
    store = _store(db)
    await _post_rated(store, 5)

    await _dispatch(db, _payload(action=action), monkeypatch)

    rows = store.list_for_head("hickoryai", "hickory-ai", 7, HEAD)
    assert [(row.role, row.state) for row in rows] == [("opinion", "posted")]
    assert store.claim_next("worker-b", lease_seconds=60, deadline_seconds=60) is None


async def test_push_after_five_of_five_is_reviewed(
    db: AppDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable(monkeypatch, db)
    store = _store(db)
    await _post_rated(store, 5)

    await _dispatch(db, _payload(action="synchronize", sha=HEAD_NEXT), monkeypatch)

    rows = store.list_for_head("hickoryai", "hickory-ai", 7, HEAD_NEXT)
    assert {(row.role, row.state) for row in rows} == {("gate", "queued"), ("opinion", "queued")}


async def test_posted_four_of_five_head_still_queues_its_gate(
    db: AppDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable(monkeypatch, db)
    store = _store(db)
    await _post_rated(store, 4)

    await _dispatch(db, _payload(action="ready_for_review"), monkeypatch)

    rows = {row.role: row.state for row in store.list_for_head("hickoryai", "hickory-ai", 7, HEAD)}
    assert rows == {"opinion": "posted", "gate": "queued"}


def _wait_for_retry(store: AutoReviewStore, role: str = "gate") -> AutoReviewRequest:
    """A review of HEAD whose first attempt failed and is back in the queue."""
    job = _running(store, role=role)
    store.retry_seat_failure(job, "provider failed")
    with store._cursor() as cur:
        cur.execute("UPDATE auto_review_requests SET retry_at = 0 WHERE id = ?", (job.id,))
    row = store.get(job.id)
    assert row is not None and row.state == "queued"
    return row


def _post_score(store: AutoReviewStore, score: int, *, role: str = "opinion") -> None:
    store.enqueue(
        platform="github",
        owner="hickoryai",
        repo="hickory-ai",
        pr_number=7,
        head_sha=HEAD,
        base_sha=BASE,
        installation_id=42,
        role=role,
    )
    row = store.get_by_head("hickoryai", "hickory-ai", 7, HEAD, role=role)
    with store._cursor() as cur:
        cur.execute("UPDATE auto_review_requests SET state = 'running' WHERE id = ?", (row.id,))
    assert store.begin_post(row.id)
    assert store.mark_posted(row.id, 900 + score, confidence=score)


def _ask_for_review(store: AutoReviewStore, role: str = "gate") -> AutoReviewRequest:
    row, _ = store.request_review(
        owner="hickoryai",
        repo="hickory-ai",
        pr_number=7,
        head_sha=HEAD,
        base_sha=BASE,
        installation_id=42,
        title="trial",
        delivery_key=uuid.uuid4().hex,
        role=role,
        skill="",
    )
    return row


def _claim(store: AutoReviewStore, **options: bool) -> AutoReviewRequest | None:
    return store.claim_next("worker-b", lease_seconds=60, deadline_seconds=60, **options)


def test_waiting_review_is_skipped_once_its_head_has_a_five_of_five(db: AppDatabase) -> None:
    """The gate failed and went back to the queue, then the opinion posted 5/5."""
    store = _store(db)
    gate = _wait_for_retry(store)
    _post_score(store, 5)
    other, _ = store.enqueue(
        platform="github",
        owner="hickoryai",
        repo="hickory-ai",
        pr_number=8,
        head_sha=HEAD,
        base_sha=BASE,
        installation_id=42,
    )
    # The other pull request is older, so the skipped review is considered first.
    with store._cursor() as cur:
        cur.execute("UPDATE auto_review_requests SET created_at = 1 WHERE id = ?", (other.id,))

    claimed = _claim(store)

    assert claimed is not None and claimed.id == other.id
    skipped = store.get(gate.id)
    assert (skipped.state, skipped.error_code) == ("skipped", "final_review_posted")
    assert skipped.finished_at > 0
    key = ("github", "hickoryai", "hickory-ai", 7)
    assert store.queue_activity([key])[key].status == "Completed"
    # A later pull request event does not bring it back.
    row, revived = _revive_gate(store)
    assert (row.id, revived) == (gate.id, False)


def _revive_gate(store: AutoReviewStore) -> tuple[AutoReviewRequest, bool]:
    return store.enqueue(
        platform="github",
        owner="hickoryai",
        repo="hickory-ai",
        pr_number=7,
        head_sha=HEAD,
        base_sha=BASE,
        installation_id=42,
        role="gate",
        revive_unposted=True,
    )


@pytest.mark.parametrize("score", [0, 2, 4])
def test_waiting_review_runs_when_a_posted_review_is_not_five(db: AppDatabase, score: int) -> None:
    store = _store(db)
    _post_score(store, score)
    _ask_for_review(store, "opinion")
    _post_score(store, 5)
    gate = _wait_for_retry(store)

    claimed = _claim(store)

    assert claimed is not None and claimed.id == gate.id


def test_requested_review_runs_after_a_five_of_five(db: AppDatabase) -> None:
    store = _store(db)
    _post_score(store, 5)
    requested = _ask_for_review(store)

    claimed = _claim(store)

    assert claimed is not None and claimed.id == requested.id


def test_waiting_review_someone_asked_for_runs_after_a_five_of_five(db: AppDatabase) -> None:
    """A request joins the automatic review already in the queue."""
    store = _store(db)
    gate = _wait_for_retry(store)
    assert _ask_for_review(store).id == gate.id
    _post_score(store, 5)

    claimed = _claim(store)

    assert claimed is not None and claimed.id == gate.id


def test_gate_replayed_by_an_administrator_runs_after_a_five_of_five(db: AppDatabase) -> None:
    store = _store(db)
    failed = _running(store, role="gate")
    assert store.mark_skipped(failed.id, "review_failed", "invalid output")
    _post_score(store, 5)
    replayed, inserted = store.enqueue(
        platform="github",
        owner="hickoryai",
        repo="hickory-ai",
        pr_number=7,
        head_sha=HEAD,
        base_sha=BASE,
        installation_id=42,
        role="gate",
        revive_unposted=True,
        legacy_gate_request_id=failed.id,
    )
    assert inserted

    claimed = _claim(store)

    assert claimed is not None and claimed.id == replayed.id


@pytest.mark.parametrize("column, value", [("retry_result_json", "{}"), ("verify_pending_post", 1)])
def test_finished_review_still_posts_after_a_five_of_five(
    db: AppDatabase, column: str, value: object
) -> None:
    """Its findings, or a review GitHub may already hold, must not be dropped."""
    store = _store(db)
    gate = _wait_for_retry(store)
    with store._cursor() as cur:
        cur.execute(f"UPDATE auto_review_requests SET {column} = ? WHERE id = ?", (value, gate.id))
    _post_score(store, 5)

    claimed = _claim(store)

    assert claimed is not None and claimed.id == gate.id


def test_commit_status_keeps_the_gate_but_not_the_opinion(db: AppDatabase) -> None:
    store = _store(db)
    gate = _wait_for_retry(store)
    _post_score(store, 5)
    claimed = _claim(store, keep_gate=True)
    assert claimed is not None and claimed.id == gate.id

    assert store.begin_post(gate.id)
    assert store.mark_posted(gate.id, 950, confidence=5)
    with store._cursor() as cur:
        cur.execute("UPDATE auto_review_requests SET state = 'queued' WHERE role = 'opinion'")
    assert _claim(store, keep_gate=True) is None
    row = store.get_by_head("hickoryai", "hickory-ai", 7, HEAD, role="opinion")
    assert row.state == "skipped"


@pytest.mark.parametrize("enabled", [True, False])
async def test_executor_keeps_the_gate_only_for_the_commit_status(
    db: AppDatabase, monkeypatch: pytest.MonkeyPatch, enabled: bool
) -> None:
    monkeypatch.setenv("MIRA_GITHUB_COMMIT_STATUS", "1" if enabled else "0")
    executor = AutoReviewExecutor(_store(db), MagicMock())
    seen: list[bool] = []

    def claim(*_: object, keep_gate: bool, **__: object) -> None:
        seen.append(keep_gate)
        executor._stopping = True

    monkeypatch.setattr(executor.store, "claim_next", claim)
    executor.wake()
    await asyncio.wait_for(executor._loop(), timeout=10)
    assert seen == [enabled]


def test_late_delivery_for_skipped_older_head_does_not_supersede_newer_head(
    db: AppDatabase,
) -> None:
    store = _store(db)
    old = _running(store)
    assert store.mark_skipped(old.id, "provider_error", "boom")
    newer, inserted = store.enqueue(
        platform="github",
        owner="hickoryai",
        repo="hickory-ai",
        pr_number=7,
        head_sha=HEAD_NEXT,
        base_sha=BASE,
        installation_id=42,
    )
    assert inserted

    row, revived = store.enqueue(
        platform="github",
        owner="hickoryai",
        repo="hickory-ai",
        pr_number=7,
        head_sha=HEAD,
        base_sha=BASE,
        installation_id=42,
        revive_unposted=True,
    )

    assert not revived
    assert (row.id, row.state) == (old.id, "skipped")
    assert store.get(newer.id).state == "queued"


def _revive(store: AutoReviewStore, sha: str = HEAD, previous: str = "", event_at: float = 0.0):
    return store.enqueue(
        platform="github",
        owner="hickoryai",
        repo="hickory-ai",
        pr_number=7,
        head_sha=sha,
        base_sha=BASE,
        installation_id=42,
        revive_unposted=True,
        previous_head_sha=previous,
        event_at=event_at,
    )


def _iso(epoch: float) -> str:
    from datetime import UTC, datetime

    return datetime.fromtimestamp(epoch, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.mark.parametrize("three_heads", [False, True], ids=["two-heads", "three-heads"])
def test_return_to_a_running_head_fences_older_supersession(
    db: AppDatabase, three_heads: bool
) -> None:
    store = _store(db)
    old = _running(store)
    new = _running(store, sha=HEAD_NEXT)
    latest = _running(store, sha="d" * 40) if three_heads else new
    returned_at = time.time() + 1

    # Both replacements read GitHub while they were current, before the force push.
    restored, inserted = _revive(store, previous=latest.head_sha, event_at=returned_at)
    assert not inserted
    assert restored.id == old.id
    store.supersede_predecessors(latest)
    assert store.get(old.id) == old
    store.supersede_predecessors(new)
    assert store.get(old.id) == old

    # A later push off the restored SHA clears the fence.
    _revive(store, sha=HEAD_NEXT, previous=HEAD, event_at=returned_at + 1)
    store.supersede_predecessors(new)
    assert store.get(old.id).state == "superseded"


@pytest.mark.parametrize("code", sorted(RETRYABLE_SKIP_CODES))
def test_retryable_skip_is_revived(db: AppDatabase, code: str) -> None:
    store = _store(db)
    job = _running(store)
    assert store.mark_skipped(job.id, code, "transient")

    row, revived = _revive(store)

    assert revived
    assert row.id != job.id
    assert (row.state, row.error_code) == ("queued", "")


@pytest.mark.parametrize(
    "code",
    [
        "write_blocked",
        "diff_unavailable",
        "diff_incomplete",
        "repo_not_installed",
        "post_failed",
        "post_reservation_unknown",
        "review_failed",
        "internal_error",
        INTERRUPT_CAP_CODE,
    ],
)
def test_deterministic_skip_is_not_revived(db: AppDatabase, code: str) -> None:
    assert code not in RETRYABLE_SKIP_CODES
    store = _store(db)
    job = _running(store)
    assert store.mark_skipped(job.id, code, "deterministic")

    row, revived = _revive(store)

    assert not revived
    assert (row.id, row.state, row.error_code) == (job.id, "skipped", code)


@pytest.mark.parametrize("state", ["skipped", "superseded"])
def test_force_push_back_to_unposted_older_head_revives_it(db: AppDatabase, state: str) -> None:
    store = _store(db)
    old = _running(store)
    if state == "skipped":
        assert store.mark_skipped(old.id, "provider_error", "seat exhausted")
    else:
        store.supersede_running(old, HEAD_NEXT)
    newer, inserted = store.enqueue(
        platform="github",
        owner="hickoryai",
        repo="hickory-ai",
        pr_number=7,
        head_sha=HEAD_NEXT,
        base_sha=BASE,
        installation_id=42,
    )
    assert inserted

    later = time.time() + 60
    # Moved from some other head: a late delivery, so the newer head stays.
    row, revived = _revive(store, previous=BASE, event_at=later)
    assert not revived
    assert row.id == old.id

    # From the newest head but with no push time or an older one: guard stays closed.
    for event_at in (0.0, newer.created_at - 60):
        row, revived = _revive(store, previous=HEAD_NEXT, event_at=event_at)
        assert not revived
        assert row.state == state

    # Moved from the newest head after it was recorded: a force-push back.
    row, revived = _revive(store, previous=HEAD_NEXT, event_at=later)
    assert revived
    assert row.state == "queued"
    assert store.get(newer.id).state == "superseded"


def test_redelivered_push_does_not_revive_the_head_it_left(db: AppDatabase) -> None:
    store = _store(db)
    a = _running(store)
    assert store.mark_skipped(a.id, "provider_error", "seat exhausted")
    pushed_b = time.time()
    b = _running(store, sha=HEAD_NEXT)
    assert store.mark_skipped(b.id, "provider_error", "seat exhausted")

    # Force-push from B back to A.
    row_a, revived = _revive(store, sha=HEAD, previous=HEAD_NEXT, event_at=time.time() + 60)
    assert revived

    # The earlier A -> B push is redelivered with its original time.
    row_b, revived = _revive(store, sha=HEAD_NEXT, previous=HEAD, event_at=pushed_b)
    assert not revived
    assert row_b.state == "skipped"
    assert store.get(row_a.id).state == "queued"

    # A real push from A to B afterwards still queues B.
    row_b, revived = _revive(store, sha=HEAD_NEXT, previous=HEAD, event_at=time.time() + 120)
    assert revived
    assert row_b.state == "queued"
    assert store.get(row_a.id).state == "superseded"


async def test_synchronize_back_to_skipped_head_queues_it_again(
    db: AppDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable(monkeypatch, db)
    store = _store(db)
    old = _running(store)
    assert store.mark_skipped(old.id, "github_unavailable", "GitHub returned 502")
    await _dispatch(db, _payload(action="synchronize", sha=HEAD_NEXT), monkeypatch)
    later = _iso(time.time() + 60)
    late = _payload(action="synchronize")
    late["before"] = BASE
    late["pull_request"]["updated_at"] = later
    await _dispatch(db, late, monkeypatch)
    assert store.get(old.id).state == "skipped"

    undated = _payload(action="synchronize")
    undated["before"] = HEAD_NEXT
    await _dispatch(db, undated, monkeypatch)
    assert store.get(old.id).state == "skipped"

    back = _payload(action="synchronize")
    back["before"] = HEAD_NEXT
    back["pull_request"]["updated_at"] = later
    status, _ = await _dispatch(db, back, monkeypatch)

    assert status == "processing"
    fresh = store.get_by_head("hickoryai", "hickory-ai", 7, HEAD, role="opinion")
    assert fresh is not None and fresh.id != old.id
    assert fresh.state == "queued"
    newer = {
        row.role: row.state for row in store.list_for_head("hickoryai", "hickory-ai", 7, HEAD_NEXT)
    }
    assert set(newer.values()) == {"superseded"}


def test_provider_outage_classification() -> None:
    from mira.auto_review.runner import _provider_outage
    from mira.exceptions import LLMError, NonRetriableLLMError
    from mira.llm.kory import RouterTransportError

    assert _provider_outage(NonRetriableLLMError("kory_timeout", seconds=60))
    assert _provider_outage(RouterTransportError("busy", kind="seat_exhausted"))
    assert _provider_outage(TimeoutError())
    try:
        try:
            raise RouterTransportError("down", kind="workstation_outage")
        except RouterTransportError as inner:
            raise RuntimeError("engine failed") from inner
    except RuntimeError as wrapped:
        assert _provider_outage(wrapped)
    try:
        try:
            raise TimeoutError
        except TimeoutError:
            raise ValueError("bug") from None
    except ValueError as suppressed:
        assert not _provider_outage(suppressed)
    try:
        try:
            raise TimeoutError
        except TimeoutError:
            raise RuntimeError("cleanup failed")  # noqa: B904
    except RuntimeError as implicit:
        assert _provider_outage(implicit)
    assert not _provider_outage(
        NonRetriableLLMError("kory_model_mismatch", requested="a", actual="b")
    )
    assert not _provider_outage(LLMError("kory_tracing_unavailable", detail="no collector"))
    assert not _provider_outage(RouterTransportError("wrong", kind="model_mismatch"))
    assert not _provider_outage(ValueError("bug"))
    assert not _provider_outage(RouterTransportError("unauthorized"))
    assert not _provider_outage(RouterTransportError("bad request", kind="router_failed"))
    assert not _provider_outage(NonRetriableLLMError("kory_failed", detail="401"))
    try:
        try:
            raise RouterTransportError("busy", kind="seat_exhausted")
        except RouterTransportError:
            raise NonRetriableLLMError(  # noqa: B904
                "kory_model_mismatch", requested="a", actual="b"
            )
    except NonRetriableLLMError as final:
        assert not _provider_outage(final)


def test_provider_outage_follows_catch_all_explicit_cause() -> None:
    from mira.auto_review.runner import _provider_outage
    from mira.exceptions import LLMError
    from mira.llm.kory import RouterTransportError

    def raised(outer: BaseException, inner: BaseException, how: str) -> BaseException:
        try:
            try:
                raise inner
            except BaseException as caught:
                if how == "cause":
                    raise outer from caught
                if how == "none":
                    raise outer from None
                raise outer  # noqa: B904
        except BaseException as final:
            return final

    outage = RouterTransportError("busy", kind="seat_exhausted")
    catch_alls = (
        lambda: LLMError("kory_failed", detail="unknown state"),
        lambda: RouterTransportError("failed", kind="router_failed"),
        lambda: RouterTransportError("failed", kind="kory_failed"),
    )
    for catch_all in catch_alls:
        assert _provider_outage(raised(catch_all(), outage, "cause"))
        assert _provider_outage(raised(catch_all(), TimeoutError(), "cause"))
        # ``from None`` suppresses the outage; implicit context is not a cause.
        assert not _provider_outage(raised(catch_all(), outage, "none"))
        assert not _provider_outage(raised(catch_all(), outage, "implicit"))
        # A deterministic explicit cause stays deterministic.
        mismatch = RouterTransportError("wrong", kind="model_mismatch")
        assert not _provider_outage(raised(catch_all(), mismatch, "cause"))
        assert not _provider_outage(catch_all())
    # Nested catch-alls still reach the outage at the bottom.
    middle = raised(RouterTransportError("mid", kind="router_failed"), outage, "cause")
    assert _provider_outage(raised(LLMError("kory_failed", detail="outer"), middle, "cause"))


@pytest.fixture
def requested_reviews(db, monkeypatch):
    from mira.auto_review import runner
    from mira.registry import access, mcp

    monkeypatch.setenv("KORY_SOURCE_AUTO_REVIEW", "1")
    db.register_repo("example", "project", installation_id=42)
    reader = SimpleNamespace(get_pull=AsyncMock(return_value=_frozen(HEAD).meta))
    executor = runner.AutoReviewExecutor(_store(db), AsyncMock(return_value=reader))
    monkeypatch.setattr(runner, "_executor", executor)
    monkeypatch.setattr("mira.registry.get_registry", lambda: object())
    monkeypatch.setattr(
        mcp,
        "context_for_actor",
        lambda _: access.AccessContext("member", "read", frozenset({"team"})),
    )
    policy = SimpleNamespace(
        corpus_id="team", admits_repository=lambda repo: repo == "example/project"
    )
    monkeypatch.setattr(access, "current_policy", lambda: policy)
    return executor, reader


async def _request_tool(**args):
    from mira.registry import mcp
    from mira.registry.model import Actor

    message = {
        "jsonrpc": "2.0",
        "id": 8,
        "method": "tools/call",
        "params": {
            "name": "request_review",
            "arguments": {"repo": "example/project", "pr_number": 7, **args},
        },
    }
    reply = await mcp.handle_message(message, Actor("agent", "member"))
    return reply["result"]


@pytest.mark.usefixtures("clean_decision_review")
async def test_explicit_review_concurrency_after_final_and_redelivery(
    requested_reviews, monkeypatch
):
    executor, _ = requested_reviews
    store = executor.store
    fields = {
        "platform": "github",
        "owner": "example",
        "repo": "project",
        "pr_number": 7,
        "head_sha": HEAD,
        "base_sha": BASE,
        "installation_id": 42,
        "role": "gate",
    }
    old, _ = store.enqueue(**fields)
    store.claim_next("test", lease_seconds=60, deadline_seconds=60)
    assert store.begin_post(old.id)
    assert store.mark_posted(old.id, 987, confidence=5)
    replies = await asyncio.gather(*(_request_tool(idempotency_key=str(i)) for i in range(4)))
    results = [r["structuredContent"] for r in replies]
    assert sum(r["created"] for r in results) == 1
    job = store.claim_next("test", lease_seconds=60, deadline_seconds=60)
    assert {r["request_id"] for r in results} == {job.id}
    assert job.id != old.id
    assert store.get(old.id).posted_review_id == "987"
    assert not store.enqueue(**fields, unless_final=True)[1]
    provider = _FlakyProvider([])
    posted = []

    async def publish(info, rendered):
        posted.append(rendered)
        provider.last_review_id = 988
        return []

    provider.post_review = publish
    await _execute(store, job, monkeypatch, provider)
    assert store.get(job.id).posted_review_id == "988", store.get(job.id).error_message
    assert job.id in provider.find_calls[0]
    assert provider.find_calls[0] in posted[0].body
    assert provider.find_calls[0] in posted[0].body_with_all_findings
    later = (await _request_tool())["structuredContent"]
    assert later["created"] and later["request_id"] != job.id
    duplicate = (await _request_tool(idempotency_key="0"))["structuredContent"]
    assert not duplicate["created"] and duplicate["request_id"] == job.id
    assert duplicate["status"] == "posted"


def test_previous_queue_writer_still_deduplicates_after_a_rerun(db):
    store = _store(db)
    old = _running(store)
    assert store.begin_post(old.id)
    assert store.mark_posted(old.id, 741, confidence=3)
    current, created = store.request_review(
        owner=old.owner,
        repo=old.repo,
        pr_number=old.pr_number,
        head_sha=old.head_sha,
        base_sha=old.base_sha,
        installation_id=old.installation_id,
        title=old.title,
        delivery_key="rerun",
        role=old.role,
        skill=old.skill,
    )
    assert created
    # The previous revision's INSERT still runs while a new revision starts.
    with store._cursor() as cur:
        cur.execute(
            "INSERT INTO auto_review_requests "
            "(id, platform, owner, repo, pr_number, head_sha, role, state, created_at, updated_at) "
            "VALUES ('old-writer', ?, ?, ?, ?, ?, ?, 'queued', 1, 1) "
            "ON CONFLICT (platform, owner, repo, pr_number, head_sha, role) DO NOTHING",
            (old.platform, old.owner, old.repo, old.pr_number, old.head_sha, old.role),
        )
        assert cur.rowcount == 0
    assert store.get("old-writer") is None
    assert store.get(current.id).state == "queued"
    assert store.get(old.id).posted_review_id == "741"


@pytest.mark.parametrize("command", ["review", "re-review"])
async def test_github_command_and_mcp_share_current_review(requested_reviews, monkeypatch, command):
    from mira.platforms.github import webhook

    executor, reader = requested_reviews
    provider = AsyncMock()
    monkeypatch.setattr(webhook, "create_provider", lambda *_: provider)
    allowed = AsyncMock(return_value=False)
    monkeypatch.setattr(webhook, "is_command_allowed", allowed)
    auth = AsyncMock()
    auth.get_bot_identity.return_value = "kory-source[bot]"
    payload = {
        "repository": {"owner": {"login": "example"}, "name": "project"},
        "installation": {"id": 42},
        "issue": {"number": 7, "pull_request": {}},
        "comment": {
            "id": 123,
            "body": "@kory-source " + command,
            "user": {"login": "member", "id": 3},
        },
    }
    await webhook.handle_comment(payload, auth, "kory-source")
    reader.get_pull.assert_not_called()
    allowed.return_value = True
    await webhook.handle_comment(payload, auth, "kory-source")
    provider.acknowledge_review.assert_awaited_once_with("example", "project", 7, 123)
    joined = (await _request_tool())["structuredContent"]
    assert not joined["created"]
    store = executor.store
    job = store.claim_next("test", lease_seconds=60, deadline_seconds=60)
    assert job.id == joined["request_id"]
    store.mark_skipped(job.id, "review_failed", "invalid output")
    await webhook.handle_comment(payload, auth, "kory-source")
    assert store.claim_next("test", lease_seconds=60, deadline_seconds=60) is None
    replacement = (await _request_tool())["structuredContent"]
    assert replacement["created"] and replacement["request_id"] != job.id
    assert store.get(job.id).state == "skipped"
    reader.get_pull.return_value = replace(_frozen(HEAD).meta, state="closed")
    payload["comment"]["id"] += 1
    await webhook.handle_comment(payload, auth, "kory-source")
    provider.post_comment.assert_awaited_once()


async def test_explicit_review_refusals(requested_reviews, monkeypatch):
    from mira.auto_review.config import set_paused
    from mira.registry import access, mcp

    executor, reader = requested_reviews
    assert (await _request_tool(repo="other/project"))["isError"]
    set_paused(executor.store._db, True)
    assert (await _request_tool())["isError"]
    reader.get_pull.assert_not_called()
    set_paused(executor.store._db, False)
    assert (await _request_tool(expected_head_sha=HEAD_NEXT))["isError"]
    reader.get_pull.return_value = replace(_frozen(HEAD).meta, state="closed")
    assert (await _request_tool())["isError"]
    monkeypatch.setattr(mcp, "context_for_actor", lambda _: access.DENIED)
    assert (await _request_tool())["isError"]
    assert executor.store.claim_next("test", lease_seconds=60, deadline_seconds=60) is None


async def test_request_rejects_moved_head_and_installation(requested_reviews):
    from mira.auto_review.requests import RequestError, request_review
    from mira.auto_review.runner import capture

    executor, reader = requested_reviews
    with pytest.raises(RequestError, match="installation"):
        await request_review("example/project", 7, delivery="comment", installation_id=999)
    reader.get_pull.assert_not_called()
    await request_review("example/project", 7, delivery="comment", installation_id=42)
    job = executor.store.claim_next("test", lease_seconds=60, deadline_seconds=60)
    reader.get_pull.return_value = _frozen(HEAD_NEXT).meta
    with pytest.raises(SnapshotError, match="head changed"):
        await capture(reader, job)


def test_disposition_platform_key_preserves_legacy_github_rows(db):
    from mira.auto_review.store import _DISPOSITION_KEY, _DISPOSITION_SCHEMA

    legacy = _DISPOSITION_SCHEMA.replace("    platform TEXT NOT NULL DEFAULT 'github',\n", "")
    legacy = legacy.replace(_DISPOSITION_KEY, _DISPOSITION_KEY.removeprefix("platform, "))
    connection = db._sqlite_conn if db._backend == "sqlite" else db._pg_cursor()
    with connection as cur:
        cur.execute(legacy)
        cur.execute(
            "INSERT INTO auto_review_dispositions "
            "(id, owner, repo, pr_number, head_sha, role, finding_key, status, created_at, updated_at) "
            "VALUES ('old', 'example', 'project', 7, 'abc', 'gate', 'find', 'open', 1, 1)"
        )
    if db._backend != "sqlite":
        db._pg_commit()
    store = _store(db)
    fields = {"owner": "example", "repo": "project", "pr_number": 7}
    assert [row.id for row in store.dispositions_for_pull(**fields)] == ["old"]
    assert store.record_disposition(
        **fields,
        platform="gitlab",
        head_sha="abc",
        base_sha="base",
        role="gate",
        finding_key="find",
        status="open",
    )
    [other] = store.dispositions_for_pull(**fields, platform="gitlab")
    assert other.id != "old"
    assert [row.id for row in _store(db).dispositions_for_pull(**fields)] == ["old"]


def test_previous_head_role_schema_retains_posted_review(db, monkeypatch):
    from mira.auto_review.store import SCHEMA

    if db._backend != "sqlite":
        pytest.skip("SQLite table rebuild")
    legacy = SCHEMA.replace(", head_sha, role)\n);", ", head_sha)\n);", 1)
    db._sqlite_conn.executescript(legacy)
    db._sqlite_conn.execute(
        "INSERT INTO auto_review_requests (id, platform, owner, repo, pr_number, head_sha, role,"
        "state, posted_review_id, created_at, updated_at) VALUES "
        "('old', 'github', 'example', 'project', 7, ?, 'gate', 'posted', '42', 1, 1)",
        (HEAD,),
    )
    db._sqlite_conn.commit()

    def interrupt_rebuild(self, cur):
        cur.execute("ALTER TABLE auto_review_requests RENAME TO auto_review_requests_old")
        raise RuntimeError("interrupted migration")

    with monkeypatch.context() as patcher:
        patcher.setattr(AutoReviewStore, "_rebuild_sqlite_requests", interrupt_rebuild)
        with pytest.raises(RuntimeError, match="interrupted migration"):
            _store(db)
    assert db._sqlite_conn.execute("SELECT id FROM auto_review_requests").fetchone()[0] == "old"
    store = _store(db)
    row, created = store.request_review(
        owner="example",
        repo="project",
        pr_number=7,
        head_sha=HEAD,
        base_sha=BASE,
        installation_id=42,
        title="example",
        delivery_key="first",
        role="gate",
        skill="review-gate",
    )
    assert created and row.id != "old"
    assert _store(db).get("old").posted_review_id == "42"
    assert len(store.list_for_head("example", "project", 7, HEAD)) == 2


def test_intermediate_queue_schema_moves_archived_rows_to_history(db, monkeypatch):
    from mira.auto_review import store as store_module

    legacy = store_module.SCHEMA.replace(
        "    UNIQUE (platform, owner, repo, pr_number, head_sha, role)",
        "    archive_id TEXT NOT NULL DEFAULT '',\n"
        "    UNIQUE (platform, owner, repo, pr_number, head_sha, role, archive_id)",
        1,
    )
    with monkeypatch.context() as patcher:
        patcher.setattr(store_module, "SCHEMA", legacy)
        patcher.setattr(AutoReviewStore, "_ensure_head_role_unique", lambda *_: None)
        store = _store(db)
    with store._cursor() as cur:
        for request_id, archive_id, review_id in (("current", "", "43"), ("old", "old", "42")):
            cur.execute(
                "INSERT INTO auto_review_requests "
                "(id, platform, owner, repo, pr_number, head_sha, role, state, posted_review_id, "
                "created_at, updated_at, archive_id) "
                "VALUES (?, 'github', 'example', 'project', 7, ?, 'gate', 'posted', ?, 1, 1, ?)",
                (request_id, HEAD, review_id, archive_id),
            )
    # Run startup twice to catch partially applied or repeated migrations.
    _store(db)
    store = _store(db)
    assert store.get("old").posted_review_id == "42"
    assert store.get_by_head("example", "project", 7, HEAD, role="gate").id == "current"
    assert len(store.list_for_head("example", "project", 7, HEAD)) == 2
    row, created = store.enqueue(
        platform="github",
        owner="example",
        repo="project",
        pr_number=7,
        head_sha=HEAD,
        base_sha=BASE,
        installation_id=42,
        role="gate",
    )
    assert not created and row.id == "current"


def test_failed_manual_review_keeps_automatic_post_suppression(db):
    store = _store(db)
    old = _running(store)
    assert store.begin_post(old.id)
    assert store.mark_posted(old.id, 741, confidence=3)
    row, created = store.request_review(
        owner=old.owner,
        repo=old.repo,
        pr_number=old.pr_number,
        head_sha=HEAD,
        base_sha=BASE,
        installation_id=42,
        title="example",
        delivery_key="after-post",
        role=old.role,
        skill=old.skill,
    )
    assert created
    job = store.claim_next("test", lease_seconds=60, deadline_seconds=60)
    assert job.id == row.id
    assert store.mark_skipped(job.id, "provider_error", "transient")
    assert not _revive(store)[1]
    assert store.get(old.id).posted_review_id == "741"


def test_automatic_revival_still_verifies_uncertain_post(db):
    store = _store(db)
    old = _running(store)
    assert store.begin_post(old.id)
    assert store.interrupt_expired(now=time.time() + 3600) == 1
    job = store.claim_next("test", lease_seconds=60, deadline_seconds=60)
    assert job.verify_pending_post
    assert store.mark_skipped(job.id, "post_transient_failed", "transient")
    row, created = _revive(store)
    assert created and row.verify_pending_post
