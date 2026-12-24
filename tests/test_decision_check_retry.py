"""A failed decision check repeats only that check, never the finished review."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from mira.auto_review.poster import REQUIRED_CHECK_INCOMPLETE, TRANSIENT_POST_CODE
from mira.auto_review.result_codec import load_result
from mira.auto_review.runner import execute_request
from mira.auto_review.status import review_statuses
from mira.auto_review.store import SEAT_RETRY_EXHAUSTED_CODE, AutoReviewStore
from mira.dashboard.db import AppDatabase
from mira.exceptions import LLMError
from mira.models import ReviewComment, ReviewResult, Severity
from mira.registry.review_decisions import UNCHECKED, _Unchecked
from tests.test_auto_review import (
    HEAD,
    HEAD_NEXT,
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

    async def __call__(self, engine, reader, snapshot, diff_text, result) -> None:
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


def _state(store: AutoReviewStore) -> str:
    return review_statuses(store, OWNER, REPO, [NUMBER])[NUMBER].state


async def test_a_failed_check_is_repeated_without_reviewing_again(
    db: AppDatabase,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    check = _Check(monkeypatch, failures=1)
    store, provider = _store(db), _Provider()
    job = _gate_running(store)

    first = await _execute(store, job, monkeypatch, provider)
    waiting = store.get(job.id)
    assert (waiting.state, waiting.seat_retry_count) == ("queued", 1)
    assert waiting.error_message == REQUIRED_CHECK_INCOMPLETE
    kept = load_result(waiting.retry_result_json)
    assert kept is not None and kept.required_check_incomplete
    assert [c.title for c in kept.comments] == ["Kept finding"]
    assert provider.post_calls == 0
    assert provider.statuses == ["error"]
    assert _state(store) == "retrying"

    second = await _execute(store, _claim(store, job.id), monkeypatch, provider)
    assert (first.snapshot_calls, second.snapshot_calls, check.calls) == (1, 0, 2)
    posted = store.get(job.id)
    assert (posted.state, posted.required_check_incomplete) == ("posted", 0)
    assert posted.retry_result_json == ""
    assert posted.created_at == job.created_at
    assert provider.post_calls == 1
    [body] = provider.bodies
    assert CHECKED in body and UNCHECKED not in body
    assert "Role: gate" in body and "Role: incomplete" not in body
    assert "Kept finding" in body
    assert provider.statuses == ["error", "success"]
    second.llm.close_conversations.assert_awaited()


async def test_the_repeated_check_starts_from_a_clean_result(
    db: AppDatabase,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    check = _Check(monkeypatch, failures=1)
    store = _store(db)
    job = _gate_running(store)
    await _execute(store, job, monkeypatch, _Provider())
    await _execute(store, _claim(store, job.id), monkeypatch, _Provider())
    again = check.given[1]
    assert not again.required_check_incomplete
    assert again.decision_review.outcome == "checked"
    assert [c.title for c in again.comments] == ["Kept finding"]


async def test_three_failed_checks_end_skipped_after_one_review(
    db: AppDatabase,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    check = _Check(monkeypatch, failures=99)
    store, provider = _store(db), _Provider()
    job = _gate_running(store)
    engines = [await _execute(store, job, monkeypatch, provider)]
    for _ in range(2):
        engines.append(await _execute(store, _claim(store, job.id), monkeypatch, provider))

    assert [engine.snapshot_calls for engine in engines] == [1, 0, 0]
    assert check.calls == 3
    final = store.get(job.id)
    assert (final.state, final.error_code) == ("skipped", SEAT_RETRY_EXHAUSTED_CODE)
    assert final.retry_result_json == ""
    assert final.posted_confidence == 0
    assert provider.post_calls == 0
    assert set(provider.statuses) == {"error"}
    assert store.final_review("github", OWNER, REPO, NUMBER, HEAD) is None
    assert store.latest_posted_head("github", OWNER, REPO, NUMBER) is None
    assert _state(store) == "skipped"


async def test_another_incomplete_required_check_repeats_the_whole_review(
    db: AppDatabase,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    _engine: type[_Finds],
) -> None:
    _engine.incomplete = True
    _Check(monkeypatch, failures=1)
    store = _store(db)
    job = _gate_running(store)
    await _execute(store, job, monkeypatch, _Provider())
    assert store.get(job.id).retry_result_json == ""
    second = await _execute(store, _claim(store, job.id), monkeypatch, _Provider())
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


@pytest.mark.parametrize("damage", ["{", "null", "[]", "unknown_receipt_field"])
async def test_an_unreadable_kept_review_repeats_the_whole_review(
    db: AppDatabase,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    damage: str,
) -> None:
    _Check(monkeypatch, failures=1)
    store, provider = _store(db), _Provider()
    job = _gate_running(store)
    await _execute(store, job, monkeypatch, provider)
    saved = json.loads(store.get(job.id).retry_result_json)
    saved["decision_review"]["from_another_version"] = 1
    with store._cursor() as cur:
        cur.execute(
            "UPDATE auto_review_requests SET retry_result_json = ? WHERE id = ?",
            (json.dumps(saved) if damage == "unknown_receipt_field" else damage, job.id),
        )
    second = await _execute(store, _claim(store, job.id), monkeypatch, provider)
    assert second.snapshot_calls == 1
    assert store.get(job.id).state == "posted"


async def test_a_restart_during_the_retry_keeps_the_review_and_its_retry_count(
    db: AppDatabase,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    check = _Check(monkeypatch, failures=1)
    store, provider = _store(db), _Provider()
    job = _gate_running(store)
    await _execute(store, job, monkeypatch, provider)
    retry = _claim(store, job.id)
    assert store.requeue_unposted(retry.id, lease_owner=retry.lease_owner)

    second = await _execute(store, _claim(store, job.id), monkeypatch, provider)
    assert (second.snapshot_calls, check.calls) == (0, 2)
    row = store.get(job.id)
    assert (row.state, row.seat_retry_count, row.interrupt_count) == ("posted", 1, 1)


async def test_an_unreadable_github_keeps_the_review_and_uses_the_same_retries(
    db: AppDatabase,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    check = _Check(monkeypatch, failures=1)
    store, provider = _store(db), _Provider()
    job = _gate_running(store)
    await _execute(store, job, monkeypatch, provider)
    saved = store.get(job.id).retry_result_json

    async def unreadable(*_args) -> object:
        return SimpleNamespace(get_pull=AsyncMock(side_effect=_server_error(503)))

    await execute_request(store, _claim(store, job.id), unreadable)
    waiting = store.get(job.id)
    assert (waiting.state, waiting.seat_retry_count, waiting.post_attempts) == ("queued", 2, 0)
    assert waiting.retry_result_json == saved

    retry = _claim(store, job.id)
    second = await _execute(store, retry, monkeypatch, provider)
    assert (second.snapshot_calls, check.calls) == (0, 2)
    assert store.get(job.id).state == "posted"


async def test_an_unreadable_github_on_the_last_retry_ends_skipped(
    db: AppDatabase,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _Check(monkeypatch, failures=99)
    store, provider = _store(db), _Provider()
    job = _gate_running(store)
    await _execute(store, job, monkeypatch, provider)
    await _execute(store, _claim(store, job.id), monkeypatch, provider)

    async def unreadable(*_args) -> object:
        return SimpleNamespace(get_pull=AsyncMock(side_effect=_server_error(503)))

    await execute_request(store, _claim(store, job.id), unreadable)
    final = store.get(job.id)
    assert (final.state, final.error_code) == ("skipped", SEAT_RETRY_EXHAUSTED_CODE)
    assert provider.post_calls == 0


async def test_a_new_push_replaces_the_waiting_retry(
    db: AppDatabase,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _Check(monkeypatch, failures=1)
    store, provider = _store(db), _Provider()
    job = _gate_running(store)
    await _execute(store, job, monkeypatch, provider)
    newer, inserted = store.enqueue(
        platform="github",
        owner=OWNER,
        repo=REPO,
        pr_number=NUMBER,
        head_sha=HEAD_NEXT,
        base_sha=job.base_sha,
        installation_id=42,
        role="gate",
        skill="review-gate",
    )
    assert inserted
    assert store.get(job.id).state == "superseded"
    _backoff_over(store, job.id)
    claimed = store.claim_next("worker-b", lease_seconds=60, deadline_seconds=60, keep_gate=True)
    assert claimed.id == newer.id
    assert claimed.retry_result_json == ""
    assert provider.post_calls == 0


async def test_a_failed_status_write_repeats_only_that_write(
    db: AppDatabase,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The status write fails on the first retry, after its check failed too."""
    check = _Check(monkeypatch, failures=2)
    store, provider = _store(db), _Provider()
    provider.post_commit_status = AsyncMock(side_effect=[None, _server_error(503), None, None])
    job = _gate_running(store)
    await _execute(store, job, monkeypatch, provider)
    await _execute(store, _claim(store, job.id), monkeypatch, provider)
    row = store.get(job.id)
    assert (row.error_code, row.seat_retry_count, check.calls) == (TRANSIENT_POST_CODE, 1, 2)

    await _execute(store, _claim(store, job.id), monkeypatch, provider)
    row = store.get(job.id)
    assert (row.seat_retry_count, check.calls) == (2, 2)

    last = await _execute(store, _claim(store, job.id), monkeypatch, provider)
    assert (last.snapshot_calls, check.calls) == (0, 3)
    assert store.get(job.id).state == "posted"


async def test_a_blocker_with_an_unchecked_decision_posts_at_once_as_incomplete(
    db: AppDatabase,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    _engine: type[_Finds],
) -> None:
    _engine.severity = Severity.BLOCKER
    check = _Check(monkeypatch, failures=1)
    store, provider = _store(db), _Provider()
    job = _gate_running(store)
    await _execute(store, job, monkeypatch, provider)
    row = store.get(job.id)
    assert (row.state, row.required_check_incomplete, row.seat_retry_count) == ("posted", 1, 0)
    assert check.calls == 1
    [body] = provider.bodies
    assert "Role: incomplete" in body and "Role: gate" not in body
    assert provider.statuses == ["failure"]


@pytest.mark.parametrize("status_on", [True, False])
async def test_a_final_review_neither_cancels_the_waiting_check_nor_counts_it_twice(
    db: AppDatabase,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    status_on: bool,
) -> None:
    events: list[str] = []
    monkeypatch.setattr(
        "mira.auto_review.poster.record_posted_review",
        lambda request, *_args, **_kwargs: events.append(request.role),
    )
    monkeypatch.setenv("MIRA_GITHUB_COMMIT_STATUS", "1" if status_on else "0")
    check = _Check(monkeypatch, failures=1)
    store, provider = _store(db), _Provider()
    job = _gate_running(store)
    await _execute(store, job, monkeypatch, provider)
    opinion = _running(store)
    assert store.begin_post(opinion.id, lease_owner=opinion.lease_owner)
    assert store.mark_posted(opinion.id, 99, confidence=5, lease_owner=opinion.lease_owner)
    assert store.final_review("github", OWNER, REPO, NUMBER, HEAD).id == opinion.id

    _backoff_over(store, job.id)
    retry = store.claim_next("worker-b", lease_seconds=60, deadline_seconds=60, keep_gate=status_on)
    assert retry is not None and retry.id == job.id
    second = await _execute(store, retry, monkeypatch, provider)
    assert (second.snapshot_calls, check.calls) == (0, 2)
    assert store.get(job.id).state == "posted"
    assert "Kept finding" in provider.bodies[0]
    # One post, one recorded review, and nothing left to claim.
    assert (provider.post_calls, events) == (1, ["gate"])
    assert store.claim_next("worker-c", lease_seconds=60, deadline_seconds=60) is None
    status = review_statuses(store, OWNER, REPO, [NUMBER])[NUMBER]
    assert [role.role for role in status.roles] == ["gate", "opinion"]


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
