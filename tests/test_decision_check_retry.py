"""A failed decision check never holds back, delays or repeats the finished review."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from mira.auto_review.poster import REQUIRED_CHECK_INCOMPLETE
from mira.auto_review.result_codec import dump_result, load_result
from mira.auto_review.runner import execute_request
from mira.auto_review.store import SEAT_RETRY_EXHAUSTED_CODE, AutoReviewStore
from mira.dashboard.db import AppDatabase
from mira.exceptions import LLMError
from mira.models import DecisionReviewReceipt, ReviewComment, ReviewResult, Severity
from mira.registry.review_decisions import MAX_ATTEMPTS, UNCHECKED, _Unchecked
from tests.test_auto_review import (
    HEAD,
    _backoff_over,
    _Engine,
    _execute,
    _FlakyProvider,
    _gate_running,
    _running,
    _server_error,
    _store,
    db,  # noqa: F401  (fixture)
)

CHECKED = "## Decisions\n\nNo decision changes."
OWNER, REPO, NUMBER = "hickoryai", "hickory-ai", 7


@pytest.fixture(autouse=True)
def _status_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MIRA_GITHUB_COMMIT_STATUS", "1")


class _Check:
    """The decision pass: fails ``failures`` times, then completes."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, failures: int) -> None:
        self.failures = failures
        self.calls = 0
        self.given: list[ReviewResult] = []
        monkeypatch.setattr("mira.registry.review_decisions._attach", self)

    async def __call__(self, engine, reader, snapshot, diff_text, result, run) -> None:
        self.calls += 1
        self.given.append(result)
        assert snapshot.meta.head_sha == HEAD
        if self.calls <= self.failures:
            raise _Unchecked("model_failure")
        result.decisions_section = CHECKED


class _Finds(_Engine):
    """Leaves the given findings, or fails with ``error``."""

    severity = Severity.WARNING
    incomplete = False
    error: Exception | None = None

    async def review_snapshot(self, pr_info, diff_text, **kwargs) -> ReviewResult:
        result = await super().review_snapshot(pr_info, diff_text, **kwargs)
        if self.error:
            raise self.error
        result.comments = [
            ReviewComment(
                path="app/a.py",
                line=1,
                end_line=None,
                severity=self.severity,
                category="bug",
                title="Kept finding",
                body="Kept finding body.",
                confidence=0.9,
            )
        ]
        result.required_check_incomplete = self.incomplete
        return result


@pytest.fixture(autouse=True)
def _engine(monkeypatch: pytest.MonkeyPatch) -> type[_Finds]:
    kind = type("_Case", (_Finds,), {})
    monkeypatch.setattr("tests.test_auto_review._Engine", kind)
    return kind


class _Provider(_FlakyProvider):
    def __init__(self) -> None:
        super().__init__([])
        self.bodies: list[str] = []

    async def post_review(self, pr_info, rendered) -> list[int]:
        self.bodies.append(rendered.body_with_all_findings)
        return await super().post_review(pr_info, rendered)


def _claim(store: AutoReviewStore, request_id: str):
    _backoff_over(store, request_id)
    job = store.claim_next("worker-b", lease_seconds=60, deadline_seconds=60, keep_gate=True)
    assert job is not None and job.id == request_id
    return job


@pytest.mark.parametrize("severity", [Severity.WARNING, Severity.BLOCKER])
async def test_an_unchecked_main_review_posts_at_once_and_counts(
    db: AppDatabase,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    _engine: type[_Finds],
    severity: Severity,
) -> None:
    _engine.severity = severity
    check = _Check(monkeypatch, failures=99)
    store, provider = _store(db), _Provider()
    job = _gate_running(store)
    engine = await _execute(store, job, monkeypatch, provider)

    row = store.get(job.id)
    assert (row.state, row.required_check_incomplete, row.seat_retry_count) == ("posted", 0, 0)
    assert (engine.snapshot_calls, check.calls) == (1, MAX_ATTEMPTS)
    [body] = provider.bodies
    assert "Role: gate" in body and "Role: incomplete" not in body
    assert UNCHECKED in body and "## Decisions" not in body
    assert "Kept finding" in body
    # The status follows the code findings alone.
    assert provider.statuses == ["failure" if severity == Severity.BLOCKER else "success"]
    assert store.latest_posted_head("github", OWNER, REPO, NUMBER) == HEAD


async def test_a_check_that_recovers_is_repeated_inside_the_same_review(
    db: AppDatabase,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    check = _Check(monkeypatch, failures=1)
    store, provider = _store(db), _Provider()
    job = _gate_running(store)
    engine = await _execute(store, job, monkeypatch, provider)
    assert (engine.snapshot_calls, check.calls) == (1, 2)
    [body] = provider.bodies
    assert CHECKED in body and UNCHECKED not in body


async def test_an_incomplete_repository_rule_still_repeats_the_whole_review(
    db: AppDatabase,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    _engine: type[_Finds],
) -> None:
    _engine.incomplete = True
    _Check(monkeypatch, failures=0)
    store, provider = _store(db), _Provider()
    job = _gate_running(store)
    await _execute(store, job, monkeypatch, provider)
    waiting = store.get(job.id)
    assert (waiting.state, waiting.retry_result_json) == ("queued", "")
    assert waiting.error_message == REQUIRED_CHECK_INCOMPLETE
    assert provider.post_calls == 0
    second = await _execute(store, _claim(store, job.id), monkeypatch, provider)
    assert second.snapshot_calls == 1


async def test_a_model_failure_inside_the_review_repeats_the_whole_review(
    db: AppDatabase,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    _engine: type[_Finds],
) -> None:
    check = _Check(monkeypatch, failures=0)
    _engine.error = LLMError("kory_timeout", seconds=900)
    store, provider = _store(db), _Provider()
    job = _gate_running(store)
    await _execute(store, job, monkeypatch, provider)
    waiting = store.get(job.id)
    assert (waiting.state, waiting.retry_result_json, check.calls) == ("queued", "", 0)

    _engine.error = None
    second = await _execute(store, _claim(store, job.id), monkeypatch, provider)
    assert (second.snapshot_calls, check.calls) == (1, 1)
    assert store.get(job.id).state == "posted"


async def test_a_review_kept_by_an_older_release_is_reviewed_again(
    db: AppDatabase,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """That release saved an unposted review to repeat only its decision check."""
    _Check(monkeypatch, failures=0)
    store, provider = _store(db), _Provider()
    job = _gate_running(store)
    result = ReviewResult(
        summary="old", decision_review=DecisionReviewReceipt("v1", HEAD, "unchecked")
    )
    saved = json.loads(dump_result(result))
    assert load_result(json.dumps(saved)) is not None
    saved["decision_review"].update(only_incomplete=True, recheck=True)
    store.retry_seat_failure(job, "waiting")
    with store._cursor() as cur:
        cur.execute(
            "UPDATE auto_review_requests SET retry_result_json = ? WHERE id = ?",
            (json.dumps(saved), job.id),
        )
    again = await _execute(store, _claim(store, job.id), monkeypatch, provider)
    assert again.snapshot_calls == 1
    assert store.get(job.id).state == "posted"
    [body] = provider.bodies
    assert CHECKED in body


async def test_an_unreadable_github_uses_the_seat_retries_and_then_skips(
    db: AppDatabase,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    _engine: type[_Finds],
) -> None:
    _engine.incomplete = True
    _Check(monkeypatch, failures=0)
    store, provider = _store(db), _Provider()
    job = _gate_running(store)
    await _execute(store, job, monkeypatch, provider)

    async def unreadable(*_args) -> object:
        return SimpleNamespace(get_pull=AsyncMock(side_effect=_server_error(503)))

    await execute_request(store, _claim(store, job.id), unreadable)
    waiting = store.get(job.id)
    assert (waiting.state, waiting.seat_retry_count, waiting.post_attempts) == ("queued", 2, 0)
    await execute_request(store, _claim(store, job.id), unreadable)
    final = store.get(job.id)
    assert (final.state, final.error_code) == ("skipped", SEAT_RETRY_EXHAUSTED_CODE)
    assert provider.post_calls == 0


async def test_an_unchecked_opinion_review_still_posts_without_a_retry(
    db: AppDatabase,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    check = _Check(monkeypatch, failures=1)
    store, provider = _store(db), _Provider()
    job = _running(store)
    await _execute(store, job, monkeypatch, provider)
    assert (store.get(job.id).state, check.calls) == ("posted", 1)
    assert UNCHECKED in provider.bodies[0]
