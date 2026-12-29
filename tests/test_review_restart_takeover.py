# ruff: noqa: F811 - the imported ``store`` fixture is every test's argument
"""A restart keeps the calls that a worker is still answering."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import pytest

from mira.auto_review import runner, worker
from mira.auto_review.runner import AutoReviewExecutor
from mira.auto_review.store import AutoReviewStore, AutoReviewWork
from mira.core.passes import agentic_review_loop
from mira.exceptions import LLMError
from mira.llm.kory import KoryProvider, SendBudget, send_budget
from mira.models import ReviewResult
from mira.tracing.review_usage import ReviewUsage
from tests.test_auto_review import HEAD_NEXT, _running
from tests.test_review_saved_answers import (
    CLAUDE,
    GROK,
    REPORTED,
    REVIEW,
    _again,
    _ask,
    _run,
    store,  # noqa: F401 - the fixture, on every configured database
)

ANSWER = json.dumps(REVIEW)


class _Worker:
    """A seat worker that takes calls and answers only when the test says so."""

    def __init__(self, store: AutoReviewStore, name: str = "seat") -> None:
        self.store, self.name = store, name
        self.held: list[AutoReviewWork] = []
        self.closed: list[str] = []
        self.opened: set[str] = set()

    async def take(self) -> AutoReviewWork:
        """The next model call offered to this worker. Closes are answered at once."""
        async with asyncio.timeout(10):
            while True:
                work = await asyncio.to_thread(
                    self.store.claim_work, self.name, tuple(held.id for held in self.held)
                )
                if work is None:
                    await asyncio.sleep(0.01)
                elif work.is_close:
                    self.closed.append(work.conversation_id)
                    self.store.answer_work(work.id, state="closed", worker=self.name)
                else:
                    self.held.append(work)
                    return work

    async def serve_closes(self, review: asyncio.Task[None]) -> None:
        """Answer the closes of a review until it ends."""
        ended = asyncio.create_task(self.take())
        async with asyncio.timeout(10):
            await asyncio.wait({review, ended}, return_when=asyncio.FIRST_COMPLETED)
        assert not ended.done(), "the review asked for more"
        ended.cancel()
        await review

    def answer(self, work: AutoReviewWork, text: str = ANSWER, **kwargs: Any) -> bool:
        self.held.remove(work)
        conversation = None
        if work.conversation_id:
            conversation = {
                "id": work.conversation_id,
                "opened": work.conversation_id not in self.opened,
            }
            self.opened.add(work.conversation_id)
        kwargs = {"text": text, "actual_model": CLAUDE, "usage": REPORTED, **kwargs}
        return self.store.answer_work(
            work.id, conversation=conversation, worker=self.name, **kwargs
        )


@contextlib.asynccontextmanager
async def _running_review(store, job, monkeypatch, review: Callable[..., Any]):
    """One run in its own task, stopped as a release stops it when ``stop`` is awaited."""
    executor = AutoReviewExecutor(store, None)
    executor.worker_id = job.lease_owner

    async def execute(_store: Any, row: Any, _reader: Any, **_kwargs: Any) -> None:
        await _run(store, row, monkeypatch, review)

    monkeypatch.setattr(runner, "execute_request", execute)
    task = asyncio.create_task(executor._run(job))
    executor._tasks.add(task)
    try:
        yield SimpleNamespace(task=task, stop=executor.stop)
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


async def _one_call(llm: KoryProvider, _pr: Any) -> ReviewResult:
    return ReviewResult(summary=json.loads(await llm.review(_ask("one")))["summary"])


def _calls(store: AutoReviewStore, request_id: str) -> list[AutoReviewWork]:
    return [work for work in store.work_for_request(request_id) if not work.is_close]


def _lapse(store: AutoReviewStore, work_id: str) -> None:
    with store._cursor() as cur:
        cur.execute(
            "UPDATE auto_review_work SET claim_expires_at = ? WHERE id = ?",
            (time.time() - 1, work_id),
        )


@pytest.mark.parametrize("arrives", ["between the runs", "during the next run"])
async def test_a_restart_uses_the_open_calls_answer_exactly_once(
    store, monkeypatch, caplog, arrives
) -> None:
    caplog.set_level(logging.INFO, logger=runner.__name__)
    used: list[ReviewUsage] = []
    monkeypatch.setattr(
        "mira.auto_review.queue_metrics.review_usage", lambda usage, **_: used.append(usage)
    )
    job = _running(store)
    seat = _Worker(store)
    async with _running_review(store, job, monkeypatch, _one_call) as first:
        work = await seat.take()
        await first.stop()
    assert store.get(job.id).state == "queued"
    assert store.get_work(work.id).state == "pending"
    if arrives == "between the runs":
        assert seat.answer(work)

    async with _running_review(store, _again(store, job.id), monkeypatch, _one_call) as second:
        if arrives == "during the next run":
            await asyncio.sleep(0.1)
            assert seat.answer(work)
        async with asyncio.timeout(10):
            await second.task
    assert store.get(job.id).state == "posted"
    assert [call.id for call in _calls(store, job.id)] == [work.id]
    assert "reused=0 asked=0 taken_over=1 asked_again=0" in caplog.text
    # Sent once and answered once, over both runs.
    [usage] = used
    assert (usage.model_calls, usage.input_tokens) == (1, REPORTED["input_tokens"])
    # A third run would find a finished answer, not an open call.
    assert store.open_calls(job.id) == ([], [])
    assert len(store.kept_answers(job.id)) == 1


async def test_a_call_survives_two_restarts(store, monkeypatch) -> None:
    job = _running(store)
    seat = _Worker(store)
    async with _running_review(store, job, monkeypatch, _one_call) as first:
        work = await seat.take()
        await first.stop()
    async with _running_review(store, _again(store, job.id), monkeypatch, _one_call) as second:
        await asyncio.sleep(0.1)
        await second.stop()
    assert seat.answer(work)
    await _run(store, _again(store, job.id), monkeypatch, _one_call)
    assert store.get(job.id).state == "posted"
    assert len(_calls(store, job.id)) == 1


@pytest.mark.parametrize("lost", ["lapsed", "never claimed", "failed"])
async def test_a_lost_workers_call_is_asked_again(store, monkeypatch, caplog, lost) -> None:
    caplog.set_level(logging.INFO, logger=runner.__name__)
    job = _running(store)
    seat = _Worker(store, "gone")
    async with _running_review(store, job, monkeypatch, _one_call) as first:
        if lost == "never claimed":
            async with asyncio.timeout(10):
                while not _calls(store, job.id):
                    await asyncio.sleep(0.01)
        else:
            work = await seat.take()
        await first.stop()
    [old] = _calls(store, job.id)
    if lost == "lapsed":
        _lapse(store, old.id)
        with store._cursor() as cur:
            cur.execute("DELETE FROM auto_review_workers")
    elif lost == "failed":
        assert seat.answer(work, text="", error_code="timeout", usage=None)

    other = _Worker(store, "other")
    async with _running_review(store, _again(store, job.id), monkeypatch, _one_call) as second:
        again = await other.take()
        assert again.id != old.id
        assert not store.answer_work(old.id, text=ANSWER, actual_model=CLAUDE, worker="gone")
        assert other.answer(again)
        async with asyncio.timeout(10):
            await second.task
    assert store.get(job.id).state == "posted"
    assert "reused=0 asked=1 taken_over=0 asked_again=1" in caplog.text


async def test_a_superseded_commit_takes_over_nothing(store, monkeypatch, caplog) -> None:
    caplog.set_level(logging.INFO, logger=runner.__name__)
    job = _running(store)
    seat = _Worker(store)
    async with _running_review(store, job, monkeypatch, _one_call) as first:
        work = await seat.take()
        await first.stop()
    newer = _running(store, HEAD_NEXT)
    assert store.get(job.id).state == "superseded"
    assert not seat.answer(work)
    async with _running_review(store, newer, monkeypatch, _one_call) as second:
        again = await seat.take()
        assert again.id != work.id and again.request_id == newer.id
        assert seat.answer(again)
        async with asyncio.timeout(10):
            await second.task
    assert store.get(newer.id).state == "posted"
    assert "reused=0 asked=1 taken_over=0 asked_again=0" in caplog.text


def _lookup(path: str) -> str:
    return json.dumps({"calls": [{"tool": "read_file", "arguments": {"path": path}}]})


class _Files:
    async def execute(self, _name: str, args: dict) -> str:
        return f"RESULT-{args['path']}"


async def _with_lookups(llm: KoryProvider, _pr: Any) -> ReviewResult:
    raw = await agentic_review_loop(llm, _ask("diff"), _Files())
    if not raw:
        raise LLMError("kory_timeout", seconds=1)
    return ReviewResult(summary=json.loads(raw)["summary"])


@pytest.mark.parametrize(("open_turn", "kept"), [(1, True), (2, True), (2, False)])
async def test_the_calls_session_goes_on_after_the_restart(
    store, monkeypatch, open_turn, kept
) -> None:
    """The next turn sends only what is new, and nothing closed the session in between."""
    job = _running(store)
    seat = _Worker(store)
    async with _running_review(store, job, monkeypatch, _with_lookups) as first:
        work = await seat.take()
        if open_turn == 2:
            assert seat.answer(work, _lookup("a.py"))
            work = await seat.take()
        await first.stop()
    session = work.conversation_id
    if not kept:
        seat.opened.symmetric_difference_update({session})  # the relay lost it
    async with _running_review(store, _again(store, job.id), monkeypatch, _with_lookups) as second:
        assert seat.answer(work, _lookup("b.py"))
        later = await seat.take()
        if kept:
            assert later.conversation_id == session and not seat.closed
            assert "RESULT-b.py" in later.prompt and "<diff>" not in later.prompt
        else:
            # An answer from an empty session is never used.
            assert later.conversation_id != session
            assert "<diff>" in later.prompt and "RESULT-b.py" not in later.prompt
        assert seat.answer(later, json.dumps({"tool": "submit_review", "arguments": REVIEW}))
        await seat.serve_closes(second.task)
    assert store.get(job.id).state == "posted"


async def test_only_an_equal_question_is_taken_over(store, monkeypatch) -> None:
    """A changed question or routing line asks anew and closes the old call."""
    job = _running(store)
    seat = _Worker(store)
    async with _running_review(store, job, monkeypatch, _one_call) as first:
        work = await seat.take()
        await first.stop()
    monkeypatch.setattr(runner, "commit_companies", lambda _commits: {"claude"})
    async with _running_review(store, _again(store, job.id), monkeypatch, _one_call) as second:
        again = await seat.take()
        assert again.id != work.id
        assert seat.answer(again, actual_model=GROK)
        async with asyncio.timeout(10):
            await second.task
    assert store.get(job.id).state == "posted"
    assert store.get_work(work.id).state == "expired"


async def test_an_ended_review_still_closes_its_open_call(store, monkeypatch) -> None:
    """Only a stopping process leaves a call open. A cancelled part of a review does not."""

    async def review(llm: KoryProvider, _pr: Any) -> ReviewResult:
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(0.3):
                await llm.review(_ask("slow"))
        return ReviewResult(summary="reviewed")

    job = _running(store)
    seat = _Worker(store)
    async with _running_review(store, job, monkeypatch, review) as run:
        work = await seat.take()
        async with asyncio.timeout(10):
            await run.task
    assert store.get_work(work.id).state == "expired"


async def test_the_decision_check_takes_over_its_call_with_its_text_limit(
    store, monkeypatch
) -> None:
    budgets: list[SendBudget] = []

    async def decisions(engine: Any, *_args: Any, **_kwargs: Any) -> None:
        budgets.append(SendBudget(1000))
        token = send_budget.set(budgets[-1])
        try:
            await engine.llm.complete(_ask("decide"))
        finally:
            send_budget.reset(token)

    monkeypatch.setattr(runner, "attach_review_decisions", decisions)
    job = _running(store)
    seat = _Worker(store)
    async with _running_review(store, job, monkeypatch, _one_call) as first:
        seat.answer(await seat.take())
        work = await seat.take()
        await first.stop()
    assert seat.answer(work)
    await _run(store, _again(store, job.id), monkeypatch, _one_call)
    assert store.get(job.id).state == "posted"
    assert len(_calls(store, job.id)) == 2
    first_limit, second_limit = budgets
    assert (second_limit.limit, second_limit.sent) == (first_limit.limit, 0)
    # A finished answer of the check is still not offered to a later run.
    assert len(store.kept_answers(job.id)) == 1


async def test_a_run_that_lost_its_lease_leaves_the_call_to_the_next_run(
    store, monkeypatch
) -> None:
    job = _running(store)
    seat = _Worker(store)
    old = asyncio.create_task(_run(store, job, monkeypatch, _with_lookups))
    work = await seat.take()
    assert work.conversation_id
    with store._cursor() as cur:
        cur.execute(
            "UPDATE auto_review_requests SET lease_owner = 'worker-b' WHERE id = ?", (job.id,)
        )
    async with asyncio.timeout(10):
        await old
    assert store.get(job.id).state == "running"
    assert store.get_work(work.id).state == "pending"
    # A close would stop the turn that the worker still runs.
    assert [call.id for call in store.work_for_request(job.id)] == [work.id]


async def test_a_stopped_worker_gives_its_calls_up_at_once(store) -> None:
    job = _running(store)
    work_id = store.create_work(job.id, prompt="p", model="auto", timeout_seconds=60)
    assert store.claim_work("local").id == work_id
    assert store.claim_work("other") is None
    store.release_worker("local")
    assert store.claim_work("other").id == work_id


async def test_the_local_reviewer_releases_its_calls_when_it_stops(store, monkeypatch) -> None:
    job = _running(store)
    work_id = store.create_work(job.id, prompt="p", model="auto", timeout_seconds=60)
    assert store.claim_work("local").id == work_id
    monkeypatch.setattr("mira.auto_review.routes._db", lambda: store._db)
    monkeypatch.setattr(worker, "_local_worker", "local")
    monkeypatch.setattr(worker, "_local_task", asyncio.create_task(asyncio.sleep(60)))
    await worker.stop_local_reviewer()
    assert store.work_claim(work_id) == ("", 0.0)


async def test_a_call_that_the_old_version_wrote_is_asked_again(store) -> None:
    """Both versions run during a release. The old one names no question."""
    job = _running(store)
    columns = "id, request_id, state, timeout_seconds, created_at, deadline_at, claim_owner"
    now = time.time()
    with store._cursor() as cur:
        cur.execute(
            f"INSERT INTO auto_review_work ({columns}, claim_expires_at) "  # noqa: S608
            "VALUES ('aw_old', ?, 'pending', 60, ?, ?, 'seat', ?)",
            (job.id, now, now + 60, now + 60),
        )
    assert store.requeue_unposted(job.id)
    _again(store, job.id)
    assert store.get_work("aw_old").state == "expired"
    assert store.open_calls(job.id) == ([], [])
