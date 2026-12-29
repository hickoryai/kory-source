# ruff: noqa: F811 - the imported ``store`` fixture is every test's argument
"""A restart keeps the calls that a worker is still answering."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import threading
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
from mira.llm.kory import KoryProvider, RouterTransportError, SendBudget, send_budget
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


def _hand_over(store: AutoReviewStore, request_id: str) -> Any:
    """The review waits again and a new run claims it, while the old run goes on."""
    assert store.requeue_unposted(request_id)
    return _again(store, request_id, "worker-c")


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
    _hand_over(store, job.id)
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


async def test_a_call_claimed_while_a_stop_interrupts_its_insert_is_kept(
    store, monkeypatch
) -> None:
    job = _running(store)
    seat = _Worker(store)
    stored, release = threading.Event(), threading.Event()
    create = store.create_work

    def slow_create(*args: Any, **kwargs: Any) -> str:
        work_id = create(*args, **kwargs)
        stored.set()
        assert release.wait(10)
        return work_id

    monkeypatch.setattr(store, "create_work", slow_create)
    async with _running_review(store, job, monkeypatch, _with_lookups) as first:
        assert await asyncio.to_thread(stored.wait, 10)
        work = await seat.take()
        stopping = asyncio.create_task(first.stop())
        await asyncio.sleep(0.1)
        release.set()
        await stopping
    monkeypatch.setattr(store, "create_work", create)
    assert store.get(job.id).state == "queued"
    # The call is open, and no close stops the worker's turn.
    assert store.get_work(work.id).state == "pending"
    assert [call.id for call in store.work_for_request(job.id)] == [work.id]
    assert seat.answer(work, json.dumps({"tool": "submit_review", "arguments": REVIEW}))
    async with _running_review(store, _again(store, job.id), monkeypatch, _with_lookups) as second:
        await seat.serve_closes(second.task)
    assert store.get(job.id).state == "posted"
    assert [call.id for call in _calls(store, job.id)] == [work.id]


@pytest.mark.parametrize("write", ["keep_answer", "set_open_key"])
async def test_a_stop_while_an_answer_is_marked_does_not_lose_it(store, monkeypatch, write) -> None:
    """``complete`` in JSON mode keeps no finished answer, so its call opens again."""

    async def review(llm: KoryProvider, _pr: Any) -> ReviewResult:
        ask = llm.review if write == "keep_answer" else llm.complete
        return ReviewResult(summary=json.loads(await ask(_ask("one")))["summary"])

    job = _running(store)
    seat = _Worker(store)
    marking, release = threading.Event(), threading.Event()
    mark = getattr(store, write)

    def slow_mark(*args: Any, **kwargs: Any) -> None:
        mark(*args, **kwargs)
        marking.set()
        assert release.wait(10)

    monkeypatch.setattr(store, write, slow_mark)
    async with _running_review(store, job, monkeypatch, review) as first:
        work = await seat.take()
        assert seat.answer(work)
        assert await asyncio.to_thread(marking.wait, 10)
        stopping = asyncio.create_task(first.stop())
        await asyncio.sleep(0.1)
        release.set()
        await stopping
    monkeypatch.setattr(store, write, mark)
    await _run(store, _again(store, job.id), monkeypatch, review)
    assert store.get(job.id).state == "posted"
    assert [call.id for call in _calls(store, job.id)] == [work.id]


async def test_a_stop_before_the_review_has_the_answer_does_not_lose_it(store, monkeypatch) -> None:
    job = _running(store)
    seat = _Worker(store)
    delivered = asyncio.Event()
    transport = runner.seat_transport

    def interrupted(*args: Any) -> Callable[..., Any]:
        send = transport(*args)

        async def deliver(request: dict[str, Any]) -> dict[str, Any]:
            await send(request)
            delivered.set()
            await asyncio.sleep(60)
            raise AssertionError("the stop did not cancel the call")

        return deliver

    monkeypatch.setattr(runner, "seat_transport", interrupted)
    async with _running_review(store, job, monkeypatch, _one_call) as first:
        work = await seat.take()
        assert seat.answer(work)
        async with asyncio.timeout(10):
            await delivered.wait()
        await first.stop()
    monkeypatch.setattr(runner, "seat_transport", transport)
    await _run(store, _again(store, job.id), monkeypatch, _one_call)
    assert store.get(job.id).state == "posted"
    assert [call.id for call in _calls(store, job.id)] == [work.id]


async def test_a_rejected_answer_is_not_taken_over(store, monkeypatch) -> None:
    async def review(llm: KoryProvider, _pr: Any) -> ReviewResult:
        await llm.complete(_ask("one"))
        return ReviewResult(summary="reviewed")

    job = _running(store)
    seat = _Worker(store)
    async with _running_review(store, job, monkeypatch, review) as run:
        assert seat.answer(await seat.take(), "not json")
        async with asyncio.timeout(10):
            await run.task
    assert store.open_calls(job.id) == ([], [])


@pytest.mark.parametrize("cancelled", [False, True])
async def test_a_run_that_lost_its_lease_expires_nothing_the_next_run_uses(
    store, monkeypatch, cancelled
) -> None:
    """The old run holds a list of inherited calls, or still waits for one."""
    job = _running(store)
    seat = _Worker(store)
    async with _running_review(store, job, monkeypatch, _one_call) as first:
        work = await seat.take()
        await first.stop()
    job = _again(store, job.id)
    loaded, leave = asyncio.Event(), asyncio.Event()

    async def stale(llm: KoryProvider, pr: Any) -> ReviewResult:
        call = asyncio.create_task(_one_call(llm, pr)) if cancelled else None
        await asyncio.sleep(0.1)
        loaded.set()
        await leave.wait()
        if call is not None:
            call.cancel()
            await asyncio.wait({call})
        return ReviewResult(summary="stale")

    old = asyncio.create_task(_run(store, job, monkeypatch, stale))
    async with asyncio.timeout(10):
        await loaded.wait()
    if cancelled:
        # The old run must not see the change before it is cancelled.
        monkeypatch.setattr(runner, "WORK_POLL_SECONDS", 60)
        await asyncio.sleep(0.1)
    _hand_over(store, job.id)
    leave.set()
    async with asyncio.timeout(10):
        await old
    monkeypatch.setattr(runner, "WORK_POLL_SECONDS", 0.01)
    assert store.get_work(work.id).state == "pending"
    assert seat.answer(work)
    await _run(store, store.get(job.id), monkeypatch, _one_call)
    assert store.get(job.id).state == "posted"
    assert [call.id for call in _calls(store, job.id)] == [work.id]


async def test_the_session_of_a_dropped_call_is_closed(store, monkeypatch) -> None:
    job = _running(store)
    seat = _Worker(store)
    async with _running_review(store, job, monkeypatch, _with_lookups) as first:
        work = await seat.take()
        await first.stop()
    monkeypatch.setattr(runner, "commit_companies", lambda _commits: {"claude"})
    async with _running_review(store, _again(store, job.id), monkeypatch, _with_lookups) as second:
        again = await seat.take()
        assert again.conversation_id != work.conversation_id
        submit = json.dumps({"tool": "submit_review", "arguments": REVIEW})
        assert seat.answer(again, submit, actual_model=GROK)
        await seat.serve_closes(second.task)
    assert store.get(job.id).state == "posted"
    assert store.get_work(work.id).state == "expired"
    assert sorted(seat.closed) == sorted([work.conversation_id, again.conversation_id])


async def test_a_taken_over_session_uses_the_transcripts_one_reopen(
    store, monkeypatch, caplog
) -> None:
    caplog.set_level(logging.INFO, logger=runner.__name__)
    job = _running(store)
    seat = _Worker(store)
    async with _running_review(store, job, monkeypatch, _with_lookups) as first:
        assert seat.answer(await seat.take(), _lookup("a.py"))
        work = await seat.take()
        await first.stop()
    seat.opened.clear()  # the relay lost the session
    async with _running_review(store, _again(store, job.id), monkeypatch, _with_lookups) as second:
        assert seat.answer(work, _lookup("b.py"))
        reopened = await seat.take()
        assert reopened.conversation_id not in ("", work.conversation_id)
        assert seat.answer(reopened, _lookup("b.py"))
        later = await seat.take()
        assert later.conversation_id == reopened.conversation_id
        await second.stop()
    seat.opened.clear()  # and its replacement, during another restart
    async with _running_review(store, _again(store, job.id), monkeypatch, _with_lookups) as third:
        assert seat.answer(later, _lookup("c.py"))
        whole = await seat.take()
        # The one reopen is used: the rest runs without a session.
        assert whole.conversation_id == "" and "<diff>" in whole.prompt
        assert seat.answer(whole, json.dumps({"tool": "submit_review", "arguments": REVIEW}))
        await seat.serve_closes(third.task)
    assert store.get(job.id).state == "posted"
    # The second run took one call over, sent it again whole, and asked the next one.
    assert "reused=1 asked=2 taken_over=1 asked_again=0" in caplog.text


@pytest.mark.parametrize("write", ["keep_answer", "set_open_key"])
async def test_a_run_that_lost_its_lease_leaves_the_answer_to_the_next_run(
    store, monkeypatch, write
) -> None:
    """The lease moves after the answer was delivered, before the old run marks it."""

    async def review(llm: KoryProvider, _pr: Any) -> ReviewResult:
        ask = llm.review if write == "keep_answer" else llm.complete
        return ReviewResult(summary=json.loads(await ask(_ask("one")))["summary"])

    job = _running(store)
    seat = _Worker(store)
    mark = getattr(store, write)

    def late_mark(*args: Any, **kwargs: Any) -> None:
        _hand_over(store, job.id)
        mark(*args, **kwargs)

    monkeypatch.setattr(store, write, late_mark)
    old = asyncio.create_task(_run(store, job, monkeypatch, review))
    work = await seat.take()
    assert seat.answer(work)
    async with asyncio.timeout(10):
        await old
    monkeypatch.setattr(store, write, mark)
    [call], lost = store.open_calls(job.id)
    assert (call[1], lost) == (work.id, [])
    assert store.kept_answers(job.id) == []
    await _run(store, store.get(job.id), monkeypatch, review)
    assert store.get(job.id).state == "posted"
    assert [call.id for call in _calls(store, job.id)] == [work.id]


def _answered_call(store: AutoReviewStore, job: Any) -> str:
    work_id = store.create_work(
        job.id, prompt="p", model="auto", timeout_seconds=60, open_key="question"
    )
    assert store.claim_work("seat").id == work_id
    assert store.answer_work(work_id, text=ANSWER, actual_model=CLAUDE, worker="seat")
    return work_id


@pytest.mark.parametrize("ending", ["dropped", "saved"])
async def test_an_old_run_changes_no_call_after_the_next_run_requeued(store, ending) -> None:
    old = _running(store)
    work_id = _answered_call(store, old)
    new = _hand_over(store, old.id)
    assert new.run_id != old.run_id
    if ending == "dropped":
        assert store.drop_calls(new.id, new.run_id, [work_id])
    else:
        store.keep_answer(work_id, "saved", new.run_id)
    kept = store.kept_answers(new.id)
    assert store.requeue_unposted(new.id)
    store.set_open_key(work_id, "question", old.run_id)
    store.keep_answer(work_id, "late", old.run_id)
    assert store.open_calls(new.id) == ([], [])
    assert store.kept_answers(new.id) == kept
    assert len(kept) == (ending == "saved")


async def test_a_run_can_still_save_its_answer_while_the_review_waits(store) -> None:
    job = _running(store)
    work_id = _answered_call(store, job)
    assert store.requeue_unposted(job.id)
    store.set_open_key(work_id, "", job.run_id)  # not the end of the call: no run has it now
    assert [call[1] for call in store.open_calls(job.id)[0]] == [work_id]
    store.keep_answer(work_id, "saved", job.run_id)
    assert store.open_calls(job.id) == ([], [])
    assert [key for key, *_ in store.kept_answers(job.id)] == ["saved"]


async def test_a_dropped_call_with_an_answer_is_not_taken_over_later(store, monkeypatch) -> None:
    job = _running(store)
    seat = _Worker(store)
    async with _running_review(store, job, monkeypatch, _with_lookups) as first:
        work = await seat.take()
        await first.stop()
    assert seat.answer(work, _lookup("a.py"))

    async def changed(_llm: KoryProvider, _pr: Any) -> ReviewResult:
        return ReviewResult(summary="reviewed")

    async with _running_review(store, _again(store, job.id), monkeypatch, changed) as second:
        ended = asyncio.create_task(seat.take())
        async with asyncio.timeout(10):
            await second.task
        ended.cancel()
    assert seat.closed == [work.conversation_id]
    assert store.open_calls(job.id) == ([], [])


@pytest.mark.parametrize("stored", [False, True])
async def test_a_worker_gets_no_close_from_an_old_run(store, monkeypatch, stored) -> None:
    """The next run may use the session of an answer the old run had not marked."""
    job = _running(store)
    seat = _Worker(store)
    create = store.create_work

    def create_late(*args: Any, **kwargs: Any) -> str:
        if stored:
            work_id = create(*args, **kwargs)
            _hand_over(store, job.id)
            return work_id
        _hand_over(store, job.id)
        return create(*args, **kwargs)

    monkeypatch.setattr(store, "create_work", create_late)
    send = runner.seat_transport(store, job.id, job.run_id)
    body = {"conversation_id": "mira-1", "close": True}
    with contextlib.suppress(RouterTransportError):
        await send({"body": body, "timeout": 5})
    assert store.claim_work(seat.name) is None
    assert [work.state for work in store.work_for_request(job.id)] == ["expired"] * stored


async def test_an_old_run_asks_nothing_more(store) -> None:
    job = _running(store)
    _hand_over(store, job.id)
    with pytest.raises(RouterTransportError):
        await runner.seat_transport(store, job.id, job.run_id)({"body": {"prompt": "p"}})
    assert store.work_for_request(job.id) == []


async def test_existing_tables_gain_the_run_id(store) -> None:
    job = _running(store)
    if store._db._backend != "sqlite":
        pytest.skip("the app's server layers drop no column")
    with store._cursor() as cur:
        for table in ("auto_review_requests", "auto_review_history"):
            cur.execute(f"ALTER TABLE {table} DROP COLUMN run_id")
    upgraded = AutoReviewStore(store._db)
    assert upgraded.get(job.id).run_id == ""
    assert upgraded.requeue_unposted(job.id)
    assert _again(upgraded, job.id).run_id


@pytest.mark.parametrize("claimed", [True, False])
async def test_a_session_whose_close_a_worker_was_given_is_not_continued(
    store, monkeypatch, claimed
) -> None:
    """The next run uses the answer, and its next turn goes through a new session."""
    job = _running(store)
    seat = _Worker(store)
    async with _running_review(store, job, monkeypatch, _with_lookups) as first:
        work = await seat.take()
        await first.stop()
    assert seat.answer(work, _lookup("a.py"))
    # The stopped run also closed the session, as it does when the answer was
    # delivered to it and not used yet.
    with store._cursor() as cur:
        cur.execute("UPDATE auto_review_requests SET state = 'running' WHERE id = ?", (job.id,))
    close = store.create_work(
        job.id,
        prompt="",
        model="",
        timeout_seconds=60,
        conversation_id=work.conversation_id,
        close=True,
        run_id=job.run_id,
    )
    if claimed:
        assert store.claim_work(seat.name).id == close
    again = _hand_over(store, job.id)
    assert store.get_work(close).state == "expired"
    async with _running_review(store, again, monkeypatch, _with_lookups) as second:
        later = await seat.take()
        assert (later.conversation_id != work.conversation_id) == claimed
        assert ("<diff>" in later.prompt) == claimed
        assert "RESULT-a.py" in later.prompt
        assert seat.answer(later, json.dumps({"tool": "submit_review", "arguments": REVIEW}))
        await seat.serve_closes(second.task)
    assert store.get(job.id).state == "posted"
    assert [call.id for call in _calls(store, job.id)] == [work.id, later.id]


@pytest.mark.parametrize("answered", [True, False])
async def test_a_run_drops_only_calls_of_its_own_review(store, answered) -> None:
    mine, other = _running(store, number=7), _running(store, number=8)
    if answered:
        work_id = _answered_call(store, other)
    else:
        work_id = store.create_work(
            other.id, prompt="p", model="auto", timeout_seconds=60, open_key="question"
        )
    before = store.open_calls(other.id)
    assert store.drop_calls(mine.id, mine.run_id, [work_id])
    assert store.open_calls(other.id) == before
    assert store.get_work(work_id).state == ("answered" if answered else "pending")
