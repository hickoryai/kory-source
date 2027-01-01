"""A review that runs again asks only for the answers it does not have yet."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import subprocess
import sys
import time
from collections.abc import AsyncIterator, Callable, Iterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from mira.auto_review import runner
from mira.auto_review.config import skill_line, trial_mira_config
from mira.auto_review.poster import actual_models_from_work, post_if_current
from mira.auto_review.reviewer_routing import line_excludes
from mira.auto_review.runner import execute_request, seat_transport
from mira.auto_review.store import AutoReviewStore
from mira.core.passes import _security_scan_once, agentic_review_loop
from mira.exceptions import LLMError
from mira.llm import kory
from mira.llm.kory import KoryProvider, SendBudget, answer_key, send_budget
from mira.models import ReviewResult
from mira.tracing.review_usage import ReviewUsage
from tests.server_db import BACKENDS, app_database
from tests.test_auto_review import HEAD, HEAD_NEXT, _backoff_over, _FlakyProvider, _frozen, _running

REVIEW = {"comments": [], "summary": "ok"}
REPORTED = {"input_tokens": 100, "cached_tokens": 0, "output_tokens": 10}
CLAUDE = "claude@x/claude-opus-8-2"
GROK = "grok@x/grok-4.7"
FAIL = object()  # the seat reports a timeout
RELAY_TIMEOUT = object()  # the relay returned a timeout response and closed the turn
TRANSPORT_OUTAGE = object()
HANG = object()  # the seat never answers


@pytest.fixture(params=BACKENDS)
def store(tmp_path, monkeypatch, request) -> Iterator[AutoReviewStore]:
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    monkeypatch.setenv("MIRA_KORY_ALLOW_UNTRACED", "1")
    monkeypatch.setenv("MIRA_GITHUB_COMMIT_STATUS", "1")
    monkeypatch.delenv("LLM_OTLP_ENDPOINT", raising=False)
    monkeypatch.setattr(runner, "WORK_POLL_SECONDS", 0.01)
    monkeypatch.setattr(runner, "attach_review_decisions", AsyncMock())
    with app_database(request.param, "") as database:
        yield AutoReviewStore(database)


class _Seat:
    """Answers parked calls. ``reply`` maps a prompt to its answer, FAIL or HANG."""

    def __init__(self, store: AutoReviewStore, reply: Callable[[str], Any]) -> None:
        self.store = store
        self.reply = reply
        self.model = CLAUDE
        self.prompts: list[str] = []

    def asked(self, *names: str) -> list[str]:
        """Which of ``names`` were asked, in order, since the last call."""
        prompts, self.prompts = self.prompts, []
        return [name for text in prompts for name in names if f"<{name}>" in text]

    async def run(self) -> None:
        opened: set[str] = set()
        held: list[str] = []  # calls it still runs, which each poll names
        while True:
            work = await asyncio.to_thread(self.store.claim_work, "seat", tuple(held))
            if work is None:
                await asyncio.sleep(0.01)
                continue
            text: Any = ""
            if not work.is_close:
                self.prompts.append(work.prompt)
                text = self.reply(work.prompt)
                if text is HANG:
                    held.append(work.id)
                    continue
            error = (
                "workstation_outage"
                if text is TRANSPORT_OUTAGE
                else "timeout"
                if text is FAIL or text is RELAY_TIMEOUT
                else ""
            )
            self.store.answer_work(
                work.id,
                text="" if error else text,
                actual_model="" if work.is_close else self.model,
                error_code=error,
                failure_reason="http_504:timeout" if text is RELAY_TIMEOUT else None,
                conversation={
                    "id": work.conversation_id,
                    "opened": work.conversation_id not in opened,
                }
                if work.conversation_id
                else None,
                usage=None if work.is_close else REPORTED,
                worker="seat",
            )
            opened.add(work.conversation_id)


@contextlib.asynccontextmanager
async def _seated(store: AutoReviewStore, reply: Callable[[str], Any]) -> AsyncIterator[_Seat]:
    seat = _Seat(store, reply)
    task = asyncio.create_task(seat.run())
    try:
        yield seat
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


def _ask(name: str) -> list[dict]:
    return [{"role": "user", "content": f"<{name}>"}]


async def _three_parts(llm: KoryProvider, _pr: Any) -> ReviewResult:
    """Three calls, one after the other. The last one can fail or hang."""
    for name in ("one", "two", "three"):
        await llm.review(_ask(name))
    return ReviewResult(summary="reviewed")


async def _run(
    store: AutoReviewStore,
    job: Any,
    monkeypatch: pytest.MonkeyPatch,
    review: Callable[..., Any] = _three_parts,
    github: _FlakyProvider | None = None,
) -> _FlakyProvider:
    github = github or _FlakyProvider([])

    async def capture(_reader: object, req: Any, **_kwargs: object) -> Any:
        return _frozen(req.head_sha)

    monkeypatch.setattr(runner, "capture", capture)

    def engine(_provider: object, transport: Any) -> Any:
        llm = KoryProvider(trial_mira_config().llm, transport=transport, relay=False)

        async def review_snapshot(pr_info: Any, _diff: str, **_kwargs: Any) -> ReviewResult:
            return await review(llm, pr_info)

        return SimpleNamespace(llm=llm, review_snapshot=review_snapshot)

    async def reader(*_args: object) -> Any:
        snapshot = _frozen(job.head_sha)
        return SimpleNamespace(
            get_pull=AsyncMock(return_value=snapshot.meta),
            freeze=AsyncMock(return_value=snapshot),
            incremental=AsyncMock(return_value=snapshot),
            pull_commits=AsyncMock(return_value=[]),
        )

    async def post(store_arg, request_id, pr_info, result, head_sha) -> int | None:
        return await post_if_current(store_arg, request_id, github, pr_info, result, head_sha)

    async with asyncio.timeout(20):
        await execute_request(store, job, reader, engine_factory=engine, poster=post)
    return github


def _again(store: AutoReviewStore, request_id: str, worker: str = "worker-b") -> Any:
    _backoff_over(store, request_id)
    job = store.claim_next(worker, lease_seconds=60, deadline_seconds=60, keep_gate=True)
    assert job is not None and job.id == request_id
    return job


def _good_until(broken: str, outcome: Any) -> tuple[dict[str, Any], Callable[[str], Any]]:
    """A seat that answers well, except that ``broken`` gives ``outcome`` for now."""
    now = {broken: outcome}

    def reply(prompt: str) -> Any:
        for name, value in now.items():
            if f"<{name}>" in prompt:
                return value
        return json.dumps(REVIEW)

    return now, reply


def _usage(store: AutoReviewStore, request_id: str) -> ReviewUsage:
    with store._cursor() as cur:
        cur.execute("SELECT usage_json FROM auto_review_usage WHERE request_id = ?", (request_id,))
        return ReviewUsage.loads(cur.fetchone()[0])


async def test_a_run_after_a_timeout_asks_only_for_the_unfinished_call(
    store, monkeypatch, caplog
) -> None:
    caplog.set_level(logging.INFO, logger=runner.__name__)
    used: list[ReviewUsage] = []
    monkeypatch.setattr(
        "mira.auto_review.queue_metrics.review_usage", lambda usage, **_: used.append(usage)
    )
    job = _running(store)
    broken, reply = _good_until("three", FAIL)
    async with _seated(store, reply) as seat:
        await _run(store, job, monkeypatch)
        assert store.get(job.id).state == "queued"
        assert seat.asked("one", "two", "three") == ["one", "two", "three"]

        broken.clear()
        seat.model = GROK
        await _run(store, _again(store, job.id), monkeypatch)
        assert seat.asked("one", "two", "three") == ["three"]
    assert store.get(job.id).state == "posted"
    assert f"request={job.id} reused=2 asked=1" in caplog.text
    # The footer names the model of each answer, reused or new.
    assert actual_models_from_work(store, job.id) == [CLAUDE, GROK]
    # Four calls were sent and three were answered. A reused answer adds nothing.
    [total] = used
    assert (total.model_calls, total.input_tokens, total.output_tokens) == (4, 300, 30)


async def test_a_run_after_a_shutdown_asks_only_for_the_unfinished_call(store, monkeypatch) -> None:
    job = _running(store)
    broken, reply = _good_until("three", HANG)
    async with _seated(store, reply) as seat:
        stopped = asyncio.create_task(_run(store, job, monkeypatch))
        async with asyncio.timeout(10):
            while not any("<three>" in prompt for prompt in seat.prompts):
                await asyncio.sleep(0.01)
        stopped.cancel()
        with pytest.raises(asyncio.CancelledError):
            await stopped
        assert store.get(job.id).state == "queued"
        seat.asked()

        broken.clear()
        await _run(store, _again(store, job.id), monkeypatch)
        assert seat.asked("one", "two", "three") == ["three"]
    row = store.get(job.id)
    # A stopped run still counts as an interruption, as before.
    assert (row.state, row.interrupt_count) == ("posted", 1)


async def test_a_new_commit_or_a_new_request_reuses_nothing(store, monkeypatch) -> None:
    job = _running(store)
    _, reply = _good_until("none", FAIL)
    async with _seated(store, reply) as seat:
        await _run(store, job, monkeypatch)
        assert len(seat.asked("one", "two", "three")) == 3

        newer = _running(store, HEAD_NEXT)
        await _run(store, newer, monkeypatch)
        assert len(seat.asked("one", "two", "three")) == 3

        asked, created = store.request_review(
            owner="hickoryai", repo="hickory-ai", pr_number=7, head_sha=HEAD_NEXT,
            base_sha=newer.base_sha, installation_id=42, title="trial",
            delivery_key="again", role=newer.role, skill=newer.skill,
        )  # fmt: skip
        assert created and asked.id != newer.id
        again = store.claim_next("worker-c", lease_seconds=60, deadline_seconds=60, keep_gate=True)
        await _run(store, again, monkeypatch)
        assert len(seat.asked("one", "two", "three")) == 3
    assert job.head_sha == HEAD


@pytest.mark.parametrize(
    "rejected",
    [
        "I will review this next.",  # no closing JSON object
        json.dumps({"summary": "no comments field"}),
        # The provider accepts it for an opinion review; the review cannot read it.
        json.dumps({"comments": ["not an object"], "summary": "ok"}),
    ],
)
async def test_an_answer_the_review_could_not_use_is_asked_again(
    store, monkeypatch, rejected
) -> None:
    async def review(llm: KoryProvider, _pr: Any) -> ReviewResult:
        with contextlib.suppress(kory.LLMError):
            await llm.review(_ask("one"))
        await llm.review(_ask("two"))
        await llm.review(_ask("three"))
        return ReviewResult(summary="reviewed")

    job = _running(store)
    broken, reply = _good_until("three", FAIL)
    broken["one"] = rejected
    async with _seated(store, reply) as seat:
        await _run(store, job, monkeypatch, review)
        seat.asked()
        broken.clear()
        await _run(store, _again(store, job.id), monkeypatch, review)
        assert seat.asked("one", "two", "three") == ["one", "three"]


async def test_only_a_plain_text_completion_is_reused(store, monkeypatch) -> None:
    """Valid JSON can still have a shape that the caller cannot read."""

    async def review(llm: KoryProvider, _pr: Any) -> ReviewResult:
        await llm.complete(_ask("json"), json_mode=True)
        await llm.complete(_ask("text"), json_mode=False)
        await llm.review(_ask("last"))
        return ReviewResult(summary="reviewed")

    job = _running(store)
    broken, reply = _good_until("last", FAIL)
    broken["json"] = json.dumps({"wrong": "shape"})
    async with _seated(store, reply) as seat:
        await _run(store, job, monkeypatch, review)
        assert seat.asked("json", "text", "last") == ["json", "text", "last"]
        broken.clear()
        await _run(store, _again(store, job.id), monkeypatch, review)
        assert seat.asked("json", "text", "last") == ["json", "last"]


async def test_a_reused_first_step_still_sets_the_text_limit(store, monkeypatch) -> None:
    budgets: list[SendBudget] = []

    async def review(llm: KoryProvider, _pr: Any) -> ReviewResult:
        budgets.append(SendBudget(100_000))
        token = send_budget.set(budgets[-1])
        try:
            await llm.review(_ask("first"))
            await llm.review(_ask("second" + " longer" * 500))
        finally:
            send_budget.reset(token)
        return ReviewResult(summary="reviewed")

    def reply(prompt: str) -> Any:
        return FAIL if "second" in prompt and len(budgets) == 1 else json.dumps(REVIEW)

    job = _running(store)
    async with _seated(store, reply) as seat:
        await _run(store, job, monkeypatch, review)
        seat.asked()
        await _run(store, _again(store, job.id), monkeypatch, review)
        [prompt] = seat.prompts
    assert "second" in prompt
    fresh, resumed = budgets
    assert resumed.limit == fresh.limit
    assert resumed.sent == len(prompt.encode())


async def test_an_answer_from_an_excluded_company_is_asked_again(store, monkeypatch) -> None:
    job = _running(store)
    broken, reply = _good_until("three", FAIL)
    async with _seated(store, reply) as seat:
        await _run(store, job, monkeypatch)
        seat.asked()
        broken.clear()
        # The pull request gained a commit co-authored by that company's model.
        monkeypatch.setattr(runner, "commit_companies", lambda _commits: {"claude"})
        seat.model = GROK
        await _run(store, _again(store, job.id), monkeypatch)
        assert seat.asked("one", "two", "three") == ["one", "two", "three"]


def test_which_models_a_routing_line_rules_out() -> None:
    line = skill_line("opinion", prefer=("grok",), exclude=("claude*", "codex*"))
    assert line_excludes(line, CLAUDE)
    assert line_excludes(line, "codex/gpt-6.1-sol")
    assert not line_excludes(line, GROK)
    assert line_excludes(line, "unknown")  # nothing shows that it is allowed
    assert not line_excludes(skill_line("gate", prefer=("opus",)), "unknown")
    assert not line_excludes("", CLAUDE)


async def test_the_decision_check_runs_fresh_with_its_whole_text_limit(store, monkeypatch) -> None:
    budgets: list[SendBudget] = []

    async def decisions(engine: Any, *_args: Any, **_kwargs: Any) -> None:
        budgets.append(SendBudget(1000))
        token = send_budget.set(budgets[-1])
        try:
            await engine.llm.complete(_ask("decide"))
        finally:
            send_budget.reset(token)
        if len(budgets) == 1:
            raise kory.LLMError("kory_timeout", seconds=1)

    monkeypatch.setattr(runner, "attach_review_decisions", decisions)
    job = _running(store)
    async with _seated(store, lambda _prompt: json.dumps(REVIEW)) as seat:
        await _run(store, job, monkeypatch)
        # The check runs beside the review, and its failure lets the review finish.
        asked = seat.asked("one", "two", "three", "decide")
        assert sorted(asked) == ["decide", "one", "three", "two"]
        await _run(store, _again(store, job.id), monkeypatch)
        assert seat.asked("one", "two", "three", "decide") == ["decide"]
    first, second = budgets
    assert (first.limit, first.sent) == (second.limit, second.sent)
    assert store.get(job.id).state == "posted"


async def test_missing_required_work_still_blocks_after_reuse(store, monkeypatch) -> None:
    async def review(llm: KoryProvider, _pr: Any) -> ReviewResult:
        result = ReviewResult(summary="reviewed")
        await llm.review(_ask("main"))
        try:
            await llm.review(_ask("required"))
        except kory.LLMError:
            result.required_check_incomplete = True
        return result

    job = _running(store, role="gate")
    broken, reply = _good_until("required", FAIL)
    async with _seated(store, reply) as seat:
        github = await _run(store, job, monkeypatch, review)
        assert seat.asked("main", "required") == ["main", "required"]
        await _run(store, _again(store, job.id), monkeypatch, review, github)
        assert seat.asked("main", "required") == ["required"]
        assert (github.post_calls, store.get(job.id).state) == (0, "queued")
        broken.clear()
        await _run(store, _again(store, job.id), monkeypatch, review, github)
        assert seat.asked("main", "required") == ["required"]
    assert (github.post_calls, store.get(job.id).state) == (1, "posted")


async def test_equal_questions_get_separate_answers(store, monkeypatch) -> None:
    seen: list[list[str]] = []

    async def review(llm: KoryProvider, _pr: Any) -> ReviewResult:
        raws = await asyncio.gather(*(llm.review(_ask("same")) for _ in range(2)))
        seen.append(sorted(json.loads(raw)["summary"] for raw in raws))
        await llm.review(_ask("last"))
        return ReviewResult(summary="reviewed")

    numbers = iter(range(10))
    broken = {"last"}

    def reply(prompt: str) -> Any:
        if "<last>" in prompt and broken:
            return FAIL
        return json.dumps({"comments": [], "summary": f"answer {next(numbers)}"})

    job = _running(store)
    async with _seated(store, reply) as seat:
        await _run(store, job, monkeypatch, review)
        broken.clear()
        seat.asked()
        await _run(store, _again(store, job.id), monkeypatch, review)
        assert seat.asked("same", "last") == ["last"]
    assert seen == [["answer 0", "answer 1"]] * 2


async def test_a_review_with_lookups_continues_from_its_last_finished_step(
    store, monkeypatch
) -> None:
    """The saved steps are replayed, then a new session gets the whole transcript."""
    broken = {"now"}

    class _Executor:
        async def execute(self, _name: str, args: dict) -> str:
            return f"RESULT-{args['path']}"

    async def review(llm: KoryProvider, _pr: Any) -> ReviewResult:
        raw = await agentic_review_loop(llm, _ask("diff"), _Executor())
        if not raw:
            raise kory.LLMError("kory_timeout", seconds=1)
        return ReviewResult(summary=json.loads(raw)["summary"])

    def reply(prompt: str) -> Any:
        done = len(set(re.findall(r"RESULT-(\w\.py)", prompt)))
        if "RESULT-b.py" in prompt:
            if broken:
                return FAIL
            return json.dumps({"tool": "submit_review", "arguments": REVIEW})
        path = "b.py" if done else "a.py"
        return json.dumps({"calls": [{"tool": "read_file", "arguments": {"path": path}}]})

    job = _running(store)
    async with _seated(store, reply) as seat:
        await _run(store, job, monkeypatch, review)
        assert store.get(job.id).state == "queued"
        first = _usage(store, job.id)
        broken.clear()
        seat.prompts.clear()
        used: list[ReviewUsage] = []
        monkeypatch.setattr(
            "mira.auto_review.queue_metrics.review_usage", lambda usage, **_: used.append(usage)
        )
        await _run(store, _again(store, job.id), monkeypatch, review)
    [prompt] = seat.prompts
    assert all(part in prompt for part in ("<diff>", "RESULT-a.py", "RESULT-b.py", "## Tools"))
    assert store.get(job.id).state == "posted"
    [total] = used
    assert total.model_calls == first.model_calls + 1
    assert total.lookup_bytes == first.lookup_bytes == {"read_file": 2 * len("RESULT-a.py")}
    assert total.resends == first.resends


@pytest.mark.parametrize("kept", [False, True])
@pytest.mark.parametrize("recover", [False, True])
async def test_a_confirmed_timeout_retries_only_the_missing_turn(store, monkeypatch, kept, recover):
    runs = 0
    lookups = []

    class Executor:
        async def execute(self, _name: str, args: dict) -> str:
            lookups.append(args["path"])
            return "LOOKUP CONTENT"

    async def review(llm: KoryProvider, _pr: Any) -> ReviewResult:
        nonlocal runs
        runs += 1
        if kept:
            messages = _ask("review")
            try:
                result = await agentic_review_loop(llm, messages, Executor())
            except LLMError as exc:
                assert exc.code == "kory_timeout"
                raise
            if not result:
                result = await llm.review(messages)
            return ReviewResult(summary=json.loads(result)["summary"])
        return await _three_parts(llm, _pr)

    timeouts = 0

    def reply(prompt: str) -> Any:
        nonlocal timeouts
        if kept and "LOOKUP CONTENT" not in prompt:
            return json.dumps({"calls": [{"tool": "read_file", "arguments": {"path": "a.py"}}]})
        if kept or "<three>" in prompt:
            timeouts += 1
            if timeouts == 1 or not recover:
                return RELAY_TIMEOUT
        return json.dumps({"tool": "submit_review", "arguments": REVIEW} if kept else REVIEW)

    job = _running(store)
    async with _seated(store, reply) as seat:
        await _run(store, job, monkeypatch, review)
    row = store.get(job.id)
    assert row.state == ("posted" if recover else "queued")
    if not recover:
        assert row.error_message.startswith("kory_timeout:")
    assert runs == 1
    assert timeouts == 2
    if kept:
        first, missing_turn, retry = seat.prompts
        assert "<review>" in first and "<review>" not in missing_turn
        assert "<review>" in retry and "LOOKUP CONTENT" in retry
        assert lookups == ["a.py"]
    else:
        assert seat.asked("one", "two", "three") == ["one", "two", "three", "three"]


async def test_a_transport_retry_does_not_use_the_timeout_retry(store, monkeypatch):
    job = _running(store)
    answers = iter((TRANSPORT_OUTAGE, RELAY_TIMEOUT, json.dumps(REVIEW)))

    async def review(llm: KoryProvider, _pr: Any) -> ReviewResult:
        await llm.review(_ask("review"))
        return ReviewResult(summary="reviewed")

    async with _seated(store, lambda _: next(answers)) as seat:
        await _run(store, job, monkeypatch, review)
    assert store.get(job.id).state == "posted"
    assert seat.asked("review") == ["review"] * 3


async def test_an_opening_turn_timeout_counts_one_resend(store, monkeypatch):
    job = _running(store)
    used: list[ReviewUsage] = []
    monkeypatch.setattr(
        "mira.auto_review.queue_metrics.review_usage", lambda usage, **_: used.append(usage)
    )
    answers = iter((RELAY_TIMEOUT, json.dumps({"tool": "submit_review", "arguments": REVIEW})))

    async def review(llm: KoryProvider, _pr: Any) -> ReviewResult:
        result = await agentic_review_loop(llm, _ask("review"), SimpleNamespace())
        return ReviewResult(summary=json.loads(result)["summary"])

    async with _seated(store, lambda _: next(answers)) as seat:
        await _run(store, job, monkeypatch, review)
    assert store.get(job.id).state == "posted"
    assert seat.asked("review") == ["review", "review"]
    [usage] = used
    assert usage.resends == 1
    assert usage.model_calls == 2


async def test_security_turn_timeout_requeues_without_a_fallback_call(store, monkeypatch):
    job = _running(store)

    async def review(llm: KoryProvider, _pr: Any) -> ReviewResult:
        await _security_scan_once(llm, llm, [], "Example", executor=SimpleNamespace())
        return ReviewResult(summary="reviewed")

    async with _seated(store, lambda _: RELAY_TIMEOUT) as seat:
        await _run(store, job, monkeypatch, review)
    row = store.get(job.id)
    assert row.state == "queued"
    assert row.error_message.startswith("kory_timeout:")
    assert len(seat.prompts) == 2


async def test_a_late_success_before_the_existing_deadline_is_accepted(store, monkeypatch):
    now = time.time()
    clock = SimpleNamespace(time=lambda: now)
    monkeypatch.setattr("mira.auto_review.store.time", clock)
    job = _running(store)

    async def review(llm: KoryProvider, _pr: Any) -> ReviewResult:
        await llm.review(_ask("slow"))
        return ReviewResult(summary="reviewed")

    def reply(_prompt: str) -> str:
        nonlocal now
        now += trial_mira_config().llm.kory_timeout_seconds - 1
        return json.dumps(REVIEW)

    async with _seated(store, reply) as seat:
        await _run(store, job, monkeypatch, review)
    assert store.get(job.id).state == "posted"
    assert seat.asked("slow") == ["slow"]


def test_a_key_is_the_same_in_every_process() -> None:
    code = "from mira.llm.kory import answer_key; print(answer_key('auto', 'caf\\u00e9 \\ud800'))"
    keys = {
        subprocess.run(  # noqa: S603
            [sys.executable, "-c", code], capture_output=True, text=True, check=True
        ).stdout.strip()
        for _ in range(2)
    }
    assert keys == {answer_key("auto", "caf\u00e9 \ud800")}
    assert answer_key("auto", "x") != answer_key("grok/grok-4.6", "x")


async def test_unreadable_saved_answers_only_cost_new_calls(store, monkeypatch, caplog) -> None:
    def broken(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("database is busy")

    monkeypatch.setattr(store, "kept_answers", broken)
    monkeypatch.setattr(store, "keep_answer", broken)
    job = _running(store)
    async with _seated(store, lambda _prompt: json.dumps(REVIEW)):
        await _run(store, job, monkeypatch)
    assert store.get(job.id).state == "posted"
    assert "saved answers unreadable" in caplog.text


async def test_an_existing_database_gains_the_column(store) -> None:
    """Rows written before the upgrade stay, and none of them is offered again."""
    job = _running(store)
    async with _seated(store, lambda _prompt: "answer"):
        payload = await seat_transport(store, job.id)({"body": {"prompt": "p"}, "timeout": 30})
    drop = "ALTER TABLE auto_review_work DROP COLUMN replay_key"
    if store._db._backend == "mysql":
        # The app never drops a column, so its MySQL layer refuses to translate one.
        # A last poll of the seat may still be using the connection.
        conn = store._db._pg_conn
        with conn.lock, conn.raw.cursor() as cur:
            cur.execute(drop)
    else:
        with store._cursor() as cur:
            cur.execute(drop)
    upgraded = AutoReviewStore(store._db)
    [work] = upgraded.work_for_request(job.id)
    assert (work.id, work.text) == (payload["work_id"], "answer")
    assert upgraded.kept_answers(job.id) == []
    upgraded.keep_answer(work.id, "key", job.run_id)
    assert upgraded.kept_answers(job.id) == [("key", "answer", CLAUDE)]
