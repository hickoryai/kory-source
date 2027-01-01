# ruff: noqa: F811 - the imported ``store`` fixture is every test's argument
"""The decision check runs at the same time as the review, and both end before it posts."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from typing import Any

import pytest

from mira.auto_review import runner
from mira.core.passes import _agentic_steps
from mira.exceptions import LLMError
from mira.llm import kory
from mira.llm.agentic_tools import _MAX_TOTAL_OUTPUT_BYTES, AgenticToolExecutor
from mira.llm.kory import KoryProvider
from mira.models import (
    DecisionReviewReceipt,
    DecisionSettlement,
    FileHistoryEntry,
    ReviewComment,
    ReviewResult,
    Severity,
)
from mira.registry.review_decisions import UNCHECKED
from mira.review_api.snapshot import ReadOnlySnapshotProvider, local_snapshot
from tests.test_auto_review import _running
from tests.test_review_restart_takeover import _calls, _running_review, _Worker
from tests.test_review_saved_answers import (
    REVIEW,
    _again,
    _ask,
    _run,
    _seated,
    store,  # noqa: F401 - the fixture, on every configured database
)


def _comment(title: str, source: str = "") -> ReviewComment:
    return ReviewComment(
        path="a.py",
        line=1,
        end_line=None,
        severity=Severity.BLOCKER,
        category="bug",
        title=title,
        body=title,
        confidence=1.0,
        source_pass=source,
    )


def _decide(result: ReviewResult, outcome: str = "checked") -> None:
    result.comments = [*result.comments, _comment("decision", "decisions")]
    result.decisions_section = "## Decisions\n\nOne note." if outcome == "checked" else UNCHECKED
    result.decision_review = DecisionReviewReceipt(
        "v1", "head", outcome, "" if outcome == "checked" else "timed_out"
    )
    result.decision_settlements = [DecisionSettlement("key", "head", "dec_1", "why", {})]


def _capture_results(monkeypatch) -> list[ReviewResult]:
    results: list[ReviewResult] = []
    real = runner._review

    async def review(*args: Any, **kwargs: Any) -> Any:
        result = await real(*args, **kwargs)
        results.append(result)
        return result

    monkeypatch.setattr(runner, "_review", review)
    return results


async def test_queue_timing_read_failure_still_posts_the_review(store, monkeypatch) -> None:
    def unavailable(_run_id: str) -> float:
        raise sqlite3.OperationalError("attempt timing unavailable")

    async def review(_llm: KoryProvider, _pr: Any) -> ReviewResult:
        return ReviewResult(summary="reviewed")

    monkeypatch.setattr(store, "attempt_wait", unavailable)
    job = _running(store)
    await _run(store, job, monkeypatch, review)
    assert store.get(job.id).state == "posted"


@pytest.mark.parametrize("outcome", ["checked", "unchecked"])
@pytest.mark.parametrize("last", ["review", "decisions"])
async def test_both_parts_overlap_and_either_can_end_last(
    store, monkeypatch, last, outcome
) -> None:
    """Each part waits for the other to start, so running them in turn would hang."""
    started = {"review": asyncio.Event(), "decisions": asyncio.Event()}
    ended = {"review": asyncio.Event(), "decisions": asyncio.Event()}
    order: list[str] = []

    async def part(name: str, other: str) -> None:
        started[name].set()
        await started[other].wait()
        if name == last:
            await ended[other].wait()
        order.append(name)
        ended[name].set()

    async def review(_llm: KoryProvider, _pr: Any) -> ReviewResult:
        await part("review", "decisions")
        return ReviewResult(summary="reviewed", comments=[_comment("bug")])

    async def decisions(_engine, _reader, _snapshot, _diff, result, **_kwargs) -> None:
        await part("decisions", "review")
        _decide(result, outcome)

    monkeypatch.setattr(runner, "attach_review_decisions", decisions)
    results = _capture_results(monkeypatch)
    job = _running(store)
    async with asyncio.timeout(10):
        await _run(store, job, monkeypatch, review)
    assert store.get(job.id).state == "posted"
    assert order[-1] == last
    # The published result is the same in both orders.
    [result] = results
    expected = ReviewResult()
    _decide(expected, outcome)
    assert [c.title for c in result.comments] == ["bug", "decision"]
    assert result.decisions_section == expected.decisions_section
    assert result.decision_review == expected.decision_review
    assert result.decision_settlements == expected.decision_settlements


async def test_the_review_waits_for_a_slower_check(store, monkeypatch) -> None:
    release = asyncio.Event()

    async def decisions(*_args: Any, **_kwargs: Any) -> None:
        await release.wait()

    async def review(_llm: KoryProvider, _pr: Any) -> ReviewResult:
        return ReviewResult(summary="reviewed")

    monkeypatch.setattr(runner, "attach_review_decisions", decisions)
    job = _running(store)
    run = asyncio.create_task(_run(store, job, monkeypatch, review))
    await asyncio.sleep(0.3)
    assert not run.done() and store.get(job.id).state == "running"
    release.set()
    await run
    assert store.get(job.id).state == "posted"


async def test_a_failed_review_ends_the_check_and_its_open_call(store, monkeypatch) -> None:
    ended: list[str] = []
    asked = asyncio.Event()

    async def decisions(engine: Any, *_args: Any, **_kwargs: Any) -> None:
        try:
            await engine.llm.complete(_ask("the decisions question"))
        except asyncio.CancelledError:
            ended.append("cancelled")
            raise

    async def review(_llm: KoryProvider, _pr: Any) -> ReviewResult:
        await asked.wait()
        raise LLMError("kory_timeout", seconds=1)

    monkeypatch.setattr(runner, "attach_review_decisions", decisions)
    job = _running(store)
    seat = _Worker(store)
    run = asyncio.create_task(_run(store, job, monkeypatch, review))
    work = await seat.take()
    asked.set()
    await run
    assert ended == ["cancelled"]
    assert store.get(job.id).state == "queued"
    assert store.get_work(work.id).state == "expired"


async def test_a_restart_takes_over_the_open_calls_of_both_parts(store, monkeypatch) -> None:
    async def decisions(engine: Any, *_args: Any, **_kwargs: Any) -> None:
        await engine.llm.complete(_ask("the decisions question"))

    async def review(llm: KoryProvider, _pr: Any) -> ReviewResult:
        await llm.review(_ask("one"))
        return ReviewResult(summary="reviewed")

    monkeypatch.setattr(runner, "attach_review_decisions", decisions)
    job = _running(store)
    seat = _Worker(store)
    async with _running_review(store, job, monkeypatch, review) as first:
        works = [await seat.take(), await seat.take()]
        # Each call is logged under its own part, although both are open at once.
        stages = {"the decisions question" in work.prompt: work.stage for work in works}
        assert stages == {True: "decisions", False: "review"}
        await first.stop()
    assert store.get(job.id).state == "queued"
    for work in works:
        assert seat.answer(work)
    await _run(store, _again(store, job.id), monkeypatch, review)
    assert store.get(job.id).state == "posted"
    assert {call.id for call in _calls(store, job.id)} == {work.id for work in works}
    # Only the review's own answer may be used again.
    assert len(store.kept_answers(job.id)) == 1


async def test_the_check_stays_out_of_the_reviews_token_total(store, monkeypatch) -> None:
    checked = asyncio.Event()
    totals: list[int] = []

    async def decisions(engine: Any, *_args: Any, **_kwargs: Any) -> None:
        assert kory.beside_review.get()
        await engine.llm.complete(_ask("the decisions question"))
        checked.set()

    async def review(llm: KoryProvider, _pr: Any) -> ReviewResult:
        assert not kory.beside_review.get()
        await checked.wait()
        totals.append(llm.usage["total_tokens"])
        await llm.review(_ask("one"))
        totals.append(llm.usage["total_tokens"])
        return ReviewResult(summary="reviewed")

    monkeypatch.setattr(runner, "attach_review_decisions", decisions)
    job = _running(store)
    async with _seated(store, lambda _prompt: json.dumps(REVIEW)):
        await _run(store, job, monkeypatch, review)
    assert totals == [0, 110]


async def test_a_stop_ends_both_parts() -> None:
    running: set[str] = set()

    async def part(name: str) -> Any:
        running.add(name)
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0)
            running.discard(name)

    both = asyncio.create_task(runner._beside(part("review"), part("decisions")))
    async with asyncio.timeout(5):
        while len(running) < 2:
            await asyncio.sleep(0)
    both.cancel()
    with pytest.raises(asyncio.CancelledError):
        await both
    assert not running


# ── reads that do not depend on each other ──────────────────────────────────


class _Source:
    """Files that answer after a moment. ``most`` is how many were read at once."""

    def __init__(self, files: dict[str, str]) -> None:
        self.files = files
        self.now = self.most = 0
        self.read: list[str] = []

    async def fetch(self, path: str) -> str | None:
        self.read.append(path)
        self.now += 1
        self.most = max(self.most, self.now)
        try:
            await asyncio.sleep(0.01)
        finally:
            self.now -= 1
        return self.files.get(path)


async def test_a_search_reads_files_together_with_the_same_answer() -> None:
    files = {f"f{n:02}.py": "x = 1\nneedle\n" if n % 5 == 0 else "x = 1\n" for n in range(20)}
    source = _Source(files)
    executor = AgenticToolExecutor(source, sorted(files))
    answer = await executor.execute("grep_repo", {"pattern": "needle"})
    assert answer.splitlines() == [
        "Content matches (scanned 15 of 20 candidate files; search incomplete):",
        "f00.py:2: needle",
        "f05.py:2: needle",
        "f10.py:2: needle",
    ]
    assert source.read == sorted(files)[:15]
    assert source.most == 8


async def test_a_search_with_enough_hits_stops_reading() -> None:
    files = {f"f{n:02}.py": "needle\n" * 40 for n in range(20)}
    source = _Source(files)
    await AgenticToolExecutor(source, sorted(files)).execute("grep_repo", {"pattern": "needle"})
    assert len(source.read) == 8


async def test_one_steps_files_are_read_together_and_once() -> None:
    source = _Source({"a.py": "a", "b.py": "b"})
    executor = AgenticToolExecutor(source, ["a.py", "b.py"])
    calls = [("read_file", {"path": p}) for p in ("a.py", "b.py", "a.py", "missing.py")]
    await executor.prefetch([*calls, ("grep_repo", {"pattern": "x"})])
    assert (source.read, source.most) == (["a.py", "b.py"], 2)
    assert "    1  a" in await executor.execute("read_file", {"path": "a.py"})
    assert "file not found" in await executor.execute("read_file", {"path": "missing.py"})
    assert source.read == ["a.py", "b.py"]
    # A step past the output limit reads nothing.
    executor.bytes_used = _MAX_TOTAL_OUTPUT_BYTES
    executor.repo_tree.append("c.py")
    await executor.prefetch([("read_file", {"path": "c.py"})])
    assert source.read == ["a.py", "b.py"]


class _Failing(_Source):
    """``bad`` raises at once, while the files read beside it are still open."""

    def __init__(self, files: dict[str, str], bad: str) -> None:
        super().__init__(files)
        self.bad = bad

    async def fetch(self, path: str) -> str | None:
        if path == self.bad:
            self.read.append(path)
            raise OSError("no answer")
        return await super().fetch(path)


@pytest.mark.parametrize(("hits", "reached"), [(30, False), (29, True)])
async def test_a_failed_read_matters_only_when_the_search_gets_there(hits, reached) -> None:
    source = _Failing({"a.py": "needle\n" * hits, "c.py": "x"}, "b.py")
    executor = AgenticToolExecutor(source, ["a.py", "b.py", "c.py"])
    answer = await executor.execute("grep_repo", {"pattern": "needle"})
    assert source.now == 0
    if reached:
        assert answer == "[error executing `grep_repo`: no answer]"
    else:
        assert answer.count("a.py:") == 30


@pytest.mark.parametrize("outcome", ["failure", "hit limit", "cancel"])
async def test_ordered_search_cancels_and_joins_unneeded_reads(outcome: str) -> None:
    later_started = asyncio.Event()
    later_closed = asyncio.Event()

    class Source:
        async def fetch(self, path: str) -> str:
            if path == "a.py":
                await later_started.wait()
                if outcome == "cancel":
                    await asyncio.Event().wait()
                if outcome == "failure":
                    raise OSError("first failure")
                return "needle\n" * 30
            if path == "b.py":
                raise OSError("later failure")
            later_started.set()
            try:
                await asyncio.Event().wait()
            finally:
                await asyncio.sleep(0)
                later_closed.set()
            return ""

    executor = AgenticToolExecutor(Source(), ["a.py", "b.py", "c.py"])
    async with asyncio.timeout(2):
        search = asyncio.create_task(executor.execute("grep_repo", {"pattern": "needle"}))
        await later_started.wait()
        if outcome == "cancel":
            search.cancel()
            with pytest.raises(asyncio.CancelledError):
                await search
        elif outcome == "failure":
            assert await search == "[error executing `grep_repo`: first failure]"
        else:
            assert (await search).count("a.py:") == 30
    assert later_closed.is_set()


@pytest.mark.parametrize(("room", "expected"), [(16_000, 1), (16_001, 2), (50_000, 4)])
async def test_early_read_reserve(room: int, expected: int) -> None:
    paths = [f"f{n}.py" for n in range(6)]
    source = _Source(dict.fromkeys(paths, "x"))
    executor = AgenticToolExecutor(source, paths, bytes_used=_MAX_TOTAL_OUTPUT_BYTES - room)
    await executor.prefetch([("read_file", {"path": path}) for path in paths])
    assert source.read == paths[:expected]


async def _step(executor: AgenticToolExecutor, paths: list[str]) -> list[str]:
    """Run one agentic step that reads ``paths``, and return what the model is told."""

    class _Model:
        async def complete_agentic(self, convo: list[dict], tools: Any) -> dict:
            if any(m["role"] == "tool" for m in convo):
                return {"tool_calls": [{"function": {"name": "submit_review", "arguments": "{}"}}]}
            return {
                "tool_calls": [
                    {
                        "id": p,
                        "function": {"name": "read_file", "arguments": json.dumps({"path": p})},
                    }
                    for p in paths
                ]
            }

    convo: list[dict] = []
    await _agentic_steps(_Model(), convo, executor, [], max_steps=2, max_lookups=20)
    return [m["content"] for m in convo if m["role"] == "tool"]


async def test_a_step_reads_only_files_whose_lookup_still_fits() -> None:
    paths = [f"f{n}.py" for n in range(6)]
    source = _Source(dict.fromkeys(paths, "x" * 40))
    executor = AgenticToolExecutor(source, paths, bytes_used=_MAX_TOTAL_OUTPUT_BYTES - 1)
    told = await _step(executor, paths)
    assert source.read == ["f0.py"]
    assert "x" * 40 in told[0]
    assert all("tool budget exhausted" in answer for answer in told[1:])


async def test_small_files_make_room_for_more_early_reads() -> None:
    paths = [f"f{n}.py" for n in range(8)]
    source = _Source(dict.fromkeys(paths, "x"))
    told = await _step(AgenticToolExecutor(source, paths), paths)
    assert (source.read, source.most) == (paths, 4)
    assert all("    1  x" in answer for answer in told)


async def test_a_file_that_failed_early_is_read_again_by_its_lookup() -> None:
    source = _Failing({"a.py": "a", "c.py": "c"}, "b.py")
    told = await _step(
        AgenticToolExecutor(source, ["a.py", "b.py", "c.py"]), ["a.py", "b.py", "c.py"]
    )
    assert told[1] == "[error executing `read_file`: no answer]"
    assert "    1  c" in told[2]
    assert sorted(source.read) == ["a.py", "b.py", "b.py", "c.py"]


@pytest.mark.parametrize("stopped", [False, True])
async def test_no_history_read_outlives_a_failure_or_a_stop(stopped) -> None:
    started: list[str] = []
    opened: set[str] = set()

    class _Reader:
        async def history(self, path: str, ref: str, limit: int) -> list[FileHistoryEntry]:
            started.append(path)
            if path == "0" and not stopped:
                await asyncio.sleep(0.01)
                raise OSError("no answer")
            opened.add(path)
            try:
                await asyncio.Event().wait()
            finally:
                await asyncio.sleep(0.01)
                opened.discard(path)
            return []

    provider = ReadOnlySnapshotProvider(_Reader(), local_snapshot("o", "r", "b", "h", ""))
    run = asyncio.create_task(provider.get_file_history(None, [str(n) for n in range(20)]))
    if stopped:
        await asyncio.sleep(0.01)
        run.cancel()
    async with asyncio.timeout(5):
        with pytest.raises(asyncio.CancelledError if stopped else OSError):
            await run
    assert not opened
    # Nothing waiting for a slot starts once the caller has the error.
    before = len(started)
    await asyncio.sleep(0.03)
    assert len(started) == before < 20


async def test_file_history_is_read_together_and_keeps_its_order() -> None:
    now = most = 0

    class _Reader:
        async def history(self, path: str, ref: str, limit: int) -> list[FileHistoryEntry]:
            nonlocal now, most
            now += 1
            most = max(most, now)
            await asyncio.sleep(0.001 * (20 - int(path)))
            now -= 1
            if path == "3":
                return []
            return [FileHistoryEntry(sha=path, message="", author="", date="")]

    provider = ReadOnlySnapshotProvider(_Reader(), local_snapshot("o", "r", "b", "h", ""))
    paths = [str(n) for n in range(20)]
    found = await provider.get_file_history(None, paths)
    assert list(found) == [p for p in paths if p != "3"]
    assert most == 8
