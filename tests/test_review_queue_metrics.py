"""The ``review_queue`` and ``review_finished`` stdout lines."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from mira.auto_review import queue_metrics
from mira.auto_review.runner import AutoReviewExecutor
from mira.auto_review.store import (
    MAX_INTERRUPTIONS,
    PROVIDER_ERROR_CODE,
    AutoReviewRequest,
    AutoReviewStore,
)
from mira.dashboard.db import AppDatabase
from tests.server_db import BACKENDS, app_database

# The start of a clock minute.
START = 1_800_000_000.0


@pytest.fixture(params=BACKENDS)
def store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> Iterator[AutoReviewStore]:
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    with app_database(request.param, "") as database:
        yield AutoReviewStore(database)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The store's wall clock, set by the test."""
    now = [START]
    monkeypatch.setattr("mira.auto_review.store.time", SimpleNamespace(time=lambda: now[0]))
    return now


def _enqueue(
    store: AutoReviewStore, head: str = "a", number: int = 7, role: str = "gate"
) -> AutoReviewRequest:
    row, inserted = store.enqueue(
        platform="github",
        owner="example-org",
        repo="example-repo",
        pr_number=number,
        head_sha=head * 40,
        base_sha="0" * 40,
        installation_id=1,
        title="A private title",
        role=role,
    )
    assert inserted
    return row


def _claim(store: AutoReviewStore) -> AutoReviewRequest:
    job = store.claim_next("worker", lease_seconds=60, deadline_seconds=60)
    assert job is not None
    return job


def _call(store: AutoReviewStore, request_id: str, *, close: bool = False) -> str:
    return store.create_work(
        request_id, prompt="A private prompt", model="m", timeout_seconds=600, close=close
    )


def _lines(capsys: pytest.CaptureFixture[str], event: str) -> list[dict]:
    parsed = [
        json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith("{")
    ]
    return [line for line in parsed if line.get("event") == event]


async def _poll(executor: AutoReviewExecutor, monkeypatch: pytest.MonkeyPatch) -> int:
    """Run one pass of the executor loop. Returns how often it looked for a review."""
    looked = 0

    def claim_next(*_: object, **__: object) -> None:
        nonlocal looked
        looked += 1
        executor._stopping = True

    monkeypatch.setattr(executor.store, "claim_next", claim_next)
    executor._stopping = False
    executor._wait = AsyncMock()  # type: ignore[method-assign]
    await asyncio.wait_for(executor._loop(), timeout=30)
    return looked


def test_field_names_are_the_log_metric_contract(
    store: AutoReviewStore, clock: list[float], capsys: pytest.CaptureFixture[str]
) -> None:
    job_id = _enqueue(store).id
    _claim(store)
    queue_metrics.review_queue(store.queue_snapshot(clock[0]))
    store.mark_skipped(job_id, "review_failed", "a private reason")
    out = capsys.readouterr().out
    queue, finished = (json.loads(line) for line in out.splitlines() if line.startswith("{"))
    assert tuple(queue) == queue_metrics.REVIEW_QUEUE_FIELDS
    assert tuple(queue) == (
        "event",
        "queued_reviews",
        "running_reviews",
        "oldest_review_age_seconds",
        "waiting_calls",
        "oldest_call_wait_seconds",
    )
    assert tuple(finished) == queue_metrics.REVIEW_FINISHED_FIELDS
    assert tuple(finished) == (
        "event",
        "role",
        "outcome",
        "queued_to_finished_seconds",
        "run_seconds",
    )
    for private in ("private", "example-org", "example-repo", job_id):
        assert private not in out


def test_empty_line_reads_zero(store: AutoReviewStore) -> None:
    assert store.queue_snapshot(START) == queue_metrics.QueueSnapshot(0, 0, 0.0, 0, 0.0)


def test_stuck_review_is_still_counted_at_41_minutes(
    store: AutoReviewStore, clock: list[float]
) -> None:
    _enqueue(store)
    _claim(store)
    clock[0] += 60
    _enqueue(store, number=8)
    snapshot = store.queue_snapshot(START + 41 * 60)
    assert (snapshot.queued_reviews, snapshot.running_reviews) == (1, 1)
    assert snapshot.oldest_review_age_seconds == 41 * 60 > 2400


def test_restarted_review_keeps_its_first_queue_time(
    store: AutoReviewStore, clock: list[float], capsys: pytest.CaptureFixture[str]
) -> None:
    _enqueue(store)
    job = _claim(store)
    clock[0] += 600
    assert store.requeue_unposted(job.id)
    assert _lines(capsys, "review_finished") == []
    assert store.queue_snapshot(clock[0]).oldest_review_age_seconds == 600

    clock[0] += 100
    restarted = _claim(store)
    assert store.attempt_wait(restarted.run_id) == 100
    clock[0] += 50
    assert store.begin_post(job.id)
    assert store.mark_posted(job.id, 1)
    assert not store.mark_posted(job.id, 1)
    assert _lines(capsys, "review_finished") == [
        {
            "event": "review_finished",
            "role": "gate",
            "outcome": "posted",
            "queued_to_finished_seconds": 750.0,
            "run_seconds": 50.0,
        }
    ]
    assert store.queue_snapshot(clock[0]).running_reviews == 0


def test_new_push_starts_its_own_clock_and_the_old_head_logs_nothing(
    store: AutoReviewStore, clock: list[float], capsys: pytest.CaptureFixture[str]
) -> None:
    _enqueue(store)
    clock[0] += 300
    _enqueue(store, head="b")
    snapshot = store.queue_snapshot(clock[0] + 10)
    assert snapshot.queued_reviews == 1
    assert snapshot.oldest_review_age_seconds == 10
    assert _lines(capsys, "review_finished") == []


def test_canceling_an_active_review_closes_its_attempt(
    store: AutoReviewStore, clock: list[float], capsys: pytest.CaptureFixture[str]
) -> None:
    _enqueue(store)
    old = _claim(store)
    clock[0] += 30
    _enqueue(store, head="b")
    current = _claim(store)
    store.supersede_predecessors(current)

    with store._cursor() as cur:
        cur.execute(
            "SELECT ended_at, end_reason FROM auto_review_attempts WHERE run_id = ?",
            (old.run_id,),
        )
        assert tuple(cur.fetchone()) == (clock[0], "superseded")
    [event] = _lines(capsys, "review_finished")
    assert (event["outcome"], event["run_seconds"]) == ("superseded", 30.0)


def test_reactivated_head_excludes_the_time_it_spent_superseded(
    store: AutoReviewStore, clock: list[float]
) -> None:
    old = _enqueue(store)
    clock[0] += 10
    _enqueue(store, head="b")
    current = _claim(store)
    assert store.get(old.id).state == "superseded"

    clock[0] += 300
    reactivated = store.advance(current.id, old.head_sha)
    assert reactivated is not None
    assert store.attempt_wait(reactivated.run_id) == 0


def test_interruption_cap_logs_each_skipped_review_once(
    store: AutoReviewStore, clock: list[float], capsys: pytest.CaptureFixture[str]
) -> None:
    _enqueue(store)
    _enqueue(store, number=8, role="opinion")
    for _ in range(MAX_INTERRUPTIONS):
        _claim(store)
        _claim(store)
        clock[0] += 100
        store.interrupt_expired()
    store.interrupt_expired()
    lines = _lines(capsys, "review_finished")
    assert sorted(line["role"] for line in lines) == ["gate", "opinion"]
    assert {line["outcome"] for line in lines} == {"skipped"}
    assert {line["queued_to_finished_seconds"] for line in lines} == {300.0}


def test_review_that_never_ran_has_no_run_time(
    store: AutoReviewStore, clock: list[float], capsys: pytest.CaptureFixture[str]
) -> None:
    posted = _enqueue(store, role="opinion")
    _claim(store)
    assert store.begin_post(posted.id)
    assert store.mark_posted(posted.id, 1, confidence=5)
    capsys.readouterr()
    _enqueue(store)
    clock[0] += 30
    assert store.claim_next("worker", lease_seconds=60, deadline_seconds=60) is None
    (line,) = _lines(capsys, "review_finished")
    assert (line["outcome"], line["queued_to_finished_seconds"], line["run_seconds"]) == (
        "skipped",
        30.0,
        0.0,
    )


def test_waiting_calls_are_the_ones_no_worker_holds(
    store: AutoReviewStore, clock: list[float]
) -> None:
    job = _enqueue(store)
    _claim(store)
    _call(store, job.id)
    clock[0] += 20
    _call(store, job.id)
    _call(store, job.id, close=True)
    store.create_work("", prompt="p", model="m", timeout_seconds=600)
    snapshot = store.queue_snapshot(clock[0])
    assert (snapshot.waiting_calls, snapshot.oldest_call_wait_seconds) == (2, 20.0)

    assert store.claim_work("seat", now=clock[0], lease_seconds=30) is not None
    snapshot = store.queue_snapshot(clock[0] + 5)
    assert (snapshot.waiting_calls, snapshot.oldest_call_wait_seconds) == (1, 5.0)
    # The worker stopped polling, so its call waits for another one again.
    assert store.queue_snapshot(clock[0] + 31).waiting_calls == 2
    # Past its deadline no worker can pick the call up.
    assert store.queue_snapshot(clock[0] + 601).waiting_calls == 0


@pytest.mark.parametrize("ending", ["finished", "superseded"])
def test_calls_of_reviews_that_ended_are_left_out(
    store: AutoReviewStore, clock: list[float], ending: str
) -> None:
    _enqueue(store)
    job = _claim(store)
    _call(store, job.id)
    assert store.queue_snapshot(clock[0]).waiting_calls == 1
    if ending == "finished":
        assert store.mark_skipped(job.id, "review_failed", "x")
    else:
        store.supersede_running(job)
    assert store.queue_snapshot(clock[0]).waiting_calls == 0


def test_one_instance_claims_each_minute(store: AutoReviewStore) -> None:
    assert store.claim_queue_minute("a", START + 1)
    assert not store.claim_queue_minute("b", START + 1)
    assert not store.claim_queue_minute("a", START + 59.9)
    assert store.claim_queue_minute("b", START + 60)
    # A clock that runs behind cannot take the same minute again.
    assert not store.claim_queue_minute("a", START + 59)
    assert store.claim_queue_minute("a", START + 600)


def test_racing_instances_claim_a_minute_once(store: AutoReviewStore) -> None:
    db = store._db
    if db._backend == "sqlite":
        stores = [store] * 4
    else:
        stores = [AutoReviewStore(AppDatabase(url=db._url, admin_password="")) for _ in range(4)]
    try:
        with ThreadPoolExecutor(4) as pool:
            for minute in range(10):
                now = START + minute * 60
                won = list(
                    pool.map(lambda s, at=now: s.claim_queue_minute("x", at), stores)  # type: ignore[misc]
                )
                assert won.count(True) == 1
    finally:
        for other in stores:
            if other is not store and other._db._pg_conn is not None:
                other._db._pg_conn.close()


async def test_two_executors_write_one_line_a_minute(
    store: AutoReviewStore, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    now = [time.time() // 60 * 60 + 1]
    monkeypatch.setattr("mira.auto_review.runner.time.time", lambda: now[0])
    executors = [AutoReviewExecutor(store, AsyncMock()) for _ in range(2)]
    for expected in (1, 1):
        for _ in range(3):
            for executor in executors:
                assert await _poll(executor, monkeypatch) == 1
        assert len(_lines(capsys, "review_queue")) == expected
        now[0] += 60


@pytest.mark.parametrize("broken", ["claim_queue_minute", "queue_snapshot"])
async def test_failed_read_does_not_stop_the_executor(
    store: AutoReviewStore,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    broken: str,
) -> None:
    def fail(*_: object) -> None:
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(store, broken, fail)
    assert await _poll(AutoReviewExecutor(store, AsyncMock()), monkeypatch) == 1
    assert _lines(capsys, "review_queue") == []


def test_failed_finished_line_does_not_change_the_result(
    store: AutoReviewStore, clock: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    job = _enqueue(store)
    _claim(store)

    def fail(**_: object) -> None:
        raise RuntimeError("no stdout")

    monkeypatch.setattr(queue_metrics, "review_finished", fail)
    assert store.mark_skipped(job.id, "review_failed", "x")
    row = store.get(job.id)
    assert row is not None and row.state == "skipped"


def test_three_attempts_report_only_the_95_seconds_waiting(
    store: AutoReviewStore, clock: list[float], capsys: pytest.CaptureFixture[str]
) -> None:
    request = _enqueue(store)
    clock[0] = START + 0.389
    first = _claim(store)
    clock[0] = START + 1823.373
    store.retry_seat_failure(first, "first provider failure")
    clock[0] = START + 1856.288
    second = _claim(store)
    clock[0] = START + 5081.254
    store.retry_seat_failure(second, "second provider failure")
    clock[0] = START + 5142.446
    third = _claim(store)
    clock[0] = START + 7251.491
    assert store.begin_post(request.id)
    assert store.mark_posted(request.id, 1)

    assert third.started_at - request.created_at == pytest.approx(5142.446)
    assert [store.attempt_wait(run.run_id) for run in (first, second, third)] == pytest.approx(
        [0.389, 32.915, 61.192]
    )
    key = (request.platform, request.owner, request.repo, request.pr_number)
    activity = store.queue_activity([key])[key]
    assert activity.wait_rounds == 1
    assert activity.avg_wait_ms == pytest.approx(94_496)
    (sample,) = store.wait_samples(START, clock[0])
    assert sample == pytest.approx((third.started_at, 94.496))
    with store._cursor() as cur:
        cur.execute(
            "SELECT run_id, requested_at, started_at, ended_at, end_reason "
            "FROM auto_review_attempts WHERE request_id = ? ORDER BY started_at",
            (request.id,),
        )
        assert cur.fetchall() == [
            (first.run_id, START, first.started_at, START + 1823.373, PROVIDER_ERROR_CODE),
            (
                second.run_id,
                START + 1823.373,
                second.started_at,
                START + 5081.254,
                PROVIDER_ERROR_CODE,
            ),
            (third.run_id, START + 5081.254, third.started_at, clock[0], "posted"),
        ]
    (finished,) = _lines(capsys, "review_finished")
    assert finished["queued_to_finished_seconds"] == 7251.5


@pytest.mark.parametrize("previous_run", ["run_before_upgrade", ""])
@pytest.mark.parametrize("advance", [True, False], ids=["advance", "claim"])
def test_legacy_retry_uses_the_last_queue_update(
    store: AutoReviewStore, clock: list[float], previous_run: str, advance: bool
) -> None:
    _enqueue(store, head="a")
    old = _claim(store)
    clock[0] += 100
    target = _enqueue(store, head="b")
    with store._cursor() as cur:
        cur.execute(
            "UPDATE auto_review_requests SET run_id = ?, output_retry_count = 1, "
            "output_retry_since = ?, updated_at = ? WHERE id = ?",
            (previous_run, START + 900, START + 900, target.id),
        )
    clock[0] = START + 925
    if advance:
        next_attempt = store.advance(old.id, target.head_sha)
    else:
        store.supersede_running(old)
        next_attempt = _claim(store)

    assert next_attempt is not None and next_attempt.id == target.id
    assert store.attempt_wait(next_attempt.run_id) == 25
