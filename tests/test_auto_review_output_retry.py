"""A gate review whose answer could not be read runs again by itself."""

import time
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from mira.auto_review.review_check import check_payload
from mira.auto_review.reviewer_routing import review_routing
from mira.auto_review.runner import AutoReviewExecutor, execute_request
from mira.auto_review.status import review_statuses
from mira.auto_review.store import (
    OUTPUT_RETRY_WINDOW_SECONDS,
    REVIEW_OUTPUT_INVALID_CODE,
    AutoReviewStore,
)
from mira.exceptions import LLMError
from mira.llm.kory import RouterTransportError
from mira.models import ReviewResult
from mira.review_api.snapshot import SnapshotError
from tests.server_db import BACKENDS, app_database
from tests.test_auto_review_incremental import BASE, HEADS, frozen

UNREADABLE = LLMError("kory_bad_response", detail="a scrap of code")
PULL = {"owner": "example", "repo": "project", "pr_number": 1}


@pytest.fixture(params=BACKENDS)
def store(tmp_path, monkeypatch, request):
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    with app_database(request.param, "", admin_password="test") as db:
        monkeypatch.setattr("mira.dashboard.api._app_db", db)
        yield AutoReviewStore(db)


class Line:
    """The review line with a clock the test moves."""

    def __init__(self, store, monkeypatch):
        self.store = store
        self.now = time.time()
        monkeypatch.setattr("mira.auto_review.store.time", SimpleNamespace(time=lambda: self.now))
        self.first = self.push(HEADS[0])
        self.reader = SimpleNamespace(
            get_pull=AsyncMock(return_value=frozen(HEADS[0]).meta),
            pull_commits=AsyncMock(return_value=[]),
        )
        monkeypatch.setattr(
            "mira.auto_review.runner.capture", AsyncMock(return_value=frozen(HEADS[0]))
        )
        monkeypatch.setattr("mira.auto_review.runner.attach_review_decisions", AsyncMock())
        self.writer = SimpleNamespace(post_review=AsyncMock(return_value=[]), last_review_id=17)
        monkeypatch.setattr("mira.auto_review.runner._posting_provider", lambda req: self.writer)
        self.lines: list[str] = []

    def push(self, head):
        return self.store.enqueue(
            platform="github", head_sha=head, base_sha=BASE, installation_id=1, role="gate", **PULL
        )[0]

    def request(self, delivery):
        return self.store.request_review(
            head_sha=HEADS[0],
            base_sha=BASE,
            installation_id=1,
            title="",
            delivery_key=delivery,
            role="gate",
            skill="review-pr",
            **PULL,
        )

    def claim(self):
        return self.store.claim_next("worker", lease_seconds=60, deadline_seconds=60)

    async def run(self, outcome=UNREADABLE):
        from mira.llm.kory import review_skill_line

        async def review_snapshot(*_args, **_kwargs):
            self.lines.append(review_skill_line.get())
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        job = self.claim()
        assert job is not None and job.id == self.first.id
        engine = SimpleNamespace(review_snapshot=review_snapshot, llm=None)
        await execute_request(
            self.store, job, AsyncMock(return_value=self.reader), engine_factory=lambda *_: engine
        )
        return self.store.get(job.id)

    def status(self):
        return review_statuses(self.store, "example", "project", [1])[1]


@pytest.fixture
def line(store, monkeypatch):
    return Line(store, monkeypatch)


async def test_a_later_answer_posts_the_review(line):
    row = await line.run()
    assert (row.state, row.error_code, row.retry_at) == (
        "queued",
        REVIEW_OUTPUT_INVALID_CODE,
        line.now,
    )
    row = await line.run(ReviewResult())
    assert row.state == "posted"
    line.writer.post_review.assert_awaited_once()
    # The retry started with the other gate model.
    assert "prefer=opus|sol|grok" in line.lines[0]
    assert "prefer=sol|opus|grok" in line.lines[1]


async def test_repeated_failures_wait_longer_and_end_after_a_day(line):
    start = line.now
    waits = []
    while (row := await line.run()).state == "queued":
        waits.append(row.retry_at - line.now)
        if row.retry_at > line.now:
            assert line.claim() is None
        line.now = row.retry_at
    assert waits[:5] == [0, 120, 600, 3600, 3600]
    assert set(waits[3:]) == {3600}
    assert OUTPUT_RETRY_WINDOW_SECONDS - 3600 < line.now - start <= OUTPUT_RETRY_WINDOW_SECONDS
    assert (row.state, row.error_code) == ("skipped", REVIEW_OUTPUT_INVALID_CODE)
    line.writer.post_review.assert_not_called()
    assert check_payload("example", "project", line.status())["conclusion"] == "action_required"
    # Later activity on the pull request starts a new day of retries.
    revived, created = line.store.enqueue(
        platform="github",
        head_sha=HEADS[0],
        base_sha=BASE,
        installation_id=1,
        role="gate",
        revive_unposted=True,
        **PULL,
    )
    assert created and revived.output_retry_count == 0


async def test_the_check_shows_the_failure_and_the_next_retry(line):
    await line.run()
    found = line.status()
    assert found.reason.endswith("could not be read. The review will try again now.")
    assert check_payload("example", "project", found)["status"] == "in_progress"
    row = await line.run()
    found = line.status()
    payload = check_payload("example", "project", found)
    at = time.strftime("%H:%M UTC", time.gmtime(row.retry_at))
    assert (found.state, found.attempt, found.max_attempts) == ("retrying", 3, None)
    assert payload["conclusion"] == "action_required"
    assert "could not be read" in payload["output"]["title"]
    assert payload["output"]["title"].endswith(f"try again at {at}.")
    line.now = row.retry_at
    line.claim()
    assert check_payload("example", "project", line.status())["status"] == "in_progress"


async def test_a_newer_commit_ends_the_retries(line):
    await line.run()
    newer = line.push(HEADS[1])
    assert line.store.get(line.first.id).state == "superseded"
    assert line.claim().id == newer.id


async def test_a_push_without_an_event_ends_the_retries(line):
    await line.run()
    line.reader.get_pull.return_value = frozen(HEADS[1]).meta
    assert (await line.run()).state == "superseded"
    assert len(line.lines) == 1


async def test_a_commit_that_is_current_again_starts_its_own_retries(line):
    await line.run()
    line.push(HEADS[1])
    moved = line.store.advance(line.claim().id, HEADS[0])
    assert (moved.id, moved.state) == (line.first.id, "running")
    assert (moved.output_retry_count, moved.output_retry_since, moved.output_failed_at) == (0, 0, 0)


async def test_a_closed_pull_request_ends_the_retries(line):
    await line.run()
    line.reader.get_pull.return_value = replace(frozen(HEADS[0]).meta, state="closed")
    row = await line.run()
    assert (row.state, row.error_code) == ("skipped", "pull_closed")
    assert line.status().reason.startswith("The pull request closed")
    assert len(line.lines) == 1
    # Reopening it queues the same head again.
    assert line.store.enqueue(
        platform="github",
        head_sha=HEADS[0],
        base_sha=BASE,
        installation_id=1,
        role="gate",
        revive_unposted=True,
        **PULL,
    )[1]


async def test_a_retry_claimed_after_the_last_day_does_not_run(line):
    await line.run()
    line.now = (await line.run()).retry_at
    failure = check_payload("example", "project", line.status())
    line.now += OUTPUT_RETRY_WINDOW_SECONDS
    assert line.claim() is None
    row = line.store.get(line.first.id)
    assert (row.state, row.error_code) == ("skipped", REVIEW_OUTPUT_INVALID_CODE)
    # It did not run, so the check still shows the last failure and not a new one.
    after = check_payload("example", "project", line.status())
    assert after["conclusion"] == "action_required"
    assert after["completed_at"] == failure["completed_at"]
    assert len(line.lines) == 2
    line.writer.post_review.assert_not_called()


async def test_an_old_read_cannot_skip_a_finished_review(line):
    await line.run()
    waiting = line.store.get(line.first.id)
    line.writer.post_review.side_effect = httpx.ConnectError("no route")
    saved = await line.run(ReviewResult())
    line.now += OUTPUT_RETRY_WINDOW_SECONDS + 1
    line.store._skip_ended_retry(waiting)
    assert line.store.get(waiting.id) == saved
    line.writer.post_review.side_effect = None
    assert (await line.run()).state == "posted"


async def test_a_retry_whose_time_ends_during_the_claim_does_not_run(line, monkeypatch):
    await line.run()

    def slow(_waiting):
        line.now += OUTPUT_RETRY_WINDOW_SECONDS + 1
        return False

    monkeypatch.setattr(line.store, "_skip_if_final", slow)
    assert line.claim() is None
    assert line.store.get(line.first.id).state == "queued"
    assert line.claim() is None
    assert line.store.get(line.first.id).state == "skipped"


async def test_an_old_read_cannot_start_a_later_retry_early(line, monkeypatch):
    await line.run()
    original = line.store._skip_if_final

    def other_executor_fails_first(_waiting):
        monkeypatch.setattr(line.store, "_skip_if_final", original)
        assert line.store.retry_invalid_output(line.claim(), "unreadable")
        return False

    monkeypatch.setattr(line.store, "_skip_if_final", other_executor_fails_first)
    assert line.claim() is None
    row = line.store.get(line.first.id)
    assert (row.state, row.output_retry_count, row.retry_at) == ("queued", 2, line.now + 120)


async def test_a_finished_review_waits_for_github_on_its_own_schedule(line):
    for _ in range(2):
        line.now = (await line.run()).retry_at
    line.writer.post_review.side_effect = httpx.ConnectError("no route")
    row = await line.run(ReviewResult())
    assert (row.state, row.post_attempts, row.output_failed_at) == ("queued", 1, 0)
    found = line.status()
    assert (found.state, found.retry_at) == ("retrying", None)
    assert found.reason.startswith("GitHub did not respond.")
    assert check_payload("example", "project", found)["status"] == "in_progress"
    line.request("asked")
    assert line.store.get(row.id).retry_at == row.retry_at
    # The finished review posts, also after the last day of retries.
    line.now = max(line.now + OUTPUT_RETRY_WINDOW_SECONDS + 1, row.retry_at)
    line.writer.post_review.side_effect = None
    assert (await line.run()).state == "posted"
    assert len(line.lines) == 3


async def test_an_interrupted_retry_does_not_look_like_a_failure(line):
    for _ in range(2):
        line.now = (await line.run()).retry_at
    line.store.requeue_unposted(line.claim().id)
    assert line.status().retry_at is None


async def test_each_failure_has_its_own_time_on_the_check(line):
    times = []
    await line.run()
    for _ in range(3):
        row = await line.run()
        payload = check_payload("example", "project", line.status())
        assert payload["completed_at"] == time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(line.now))
        line.now += 1
        assert check_payload("example", "project", line.status()) == payload
        times.append(payload["completed_at"])
        line.now = row.retry_at
    assert times == sorted(set(times))


@pytest.mark.parametrize("kind", ["timeout", "workstation_outage", "seat_exhausted"])
async def test_a_model_outage_does_not_end_the_retries(line, kind):
    await line.run()
    for wait in (120, 600, 3600, 3600):
        row = await line.run(RouterTransportError("no answer", kind=kind))
        assert (row.state, row.retry_at - line.now) == ("queued", wait)
        line.now = row.retry_at
    assert (await line.run(ReviewResult())).state == "posted"


async def test_unreadable_github_does_not_end_the_retries(line):
    await line.run()
    line.reader.get_pull.side_effect = SnapshotError("github_unavailable", "GitHub unavailable")
    for wait in (120, 600, 3600):
        row = await line.run()
        assert (row.state, row.retry_at - line.now) == ("queued", wait)
        assert line.status().reason.startswith("GitHub could not be read. The review will try")
        line.now = row.retry_at


async def test_github_setup_that_fails_does_not_end_the_retries(line):
    await line.run()
    job = line.claim()
    await execute_request(line.store, job, AsyncMock(side_effect=httpx.ConnectError("no route")))
    row = line.store.get(job.id)
    assert (row.state, row.error_code) == ("queued", "github_unavailable")
    assert row.retry_at - line.now == 120


@pytest.fixture
def run_late(line, monkeypatch):
    """Run a claimed review that passes its deadline."""

    async def run(job):
        executor = AutoReviewExecutor(line.store, AsyncMock())
        executor.worker_id = "worker"
        with monkeypatch.context() as patch:
            patch.setattr(
                "mira.auto_review.runner.execute_request", AsyncMock(side_effect=TimeoutError)
            )
            await executor._run(job)
        return line.store.get(job.id)

    return run


async def test_a_finished_review_survives_a_late_post(line, run_late):
    await line.run()
    line.writer.post_review.side_effect = httpx.ConnectError("no route")
    saved = await line.run(ReviewResult())
    assert saved.retry_result_json
    line.now = saved.retry_at
    row = await run_late(line.claim())
    assert (row.state, row.retry_result_json) == ("queued", saved.retry_result_json)
    line.now = row.retry_at
    line.writer.post_review.side_effect = None
    assert (await line.run()).state == "posted"
    assert len(line.lines) == 2


async def test_a_post_with_an_unknown_outcome_is_still_checked(line, run_late, monkeypatch):
    await line.run()
    job = line.claim()
    with line.store._cursor() as cur:
        cur.execute(
            "UPDATE auto_review_requests SET posted_review_id = 'pending' WHERE id = ?", (job.id,)
        )
    row = await run_late(job)
    assert (row.state, row.posted_review_id) == ("running", "pending")
    line.now += 61
    line.store.interrupt_expired(line.now)
    # Later failures keep the mark, so the next post looks for the earlier one first.
    row = await run_late(line.claim())
    assert (row.state, row.verify_pending_post) == ("queued", 1)
    line.now = row.retry_at
    row = await line.run()
    assert (row.state, row.verify_pending_post) == ("queued", 1)
    line.now = row.retry_at
    found = AsyncMock(return_value=17)
    monkeypatch.setattr("mira.auto_review.poster.find_posted_review", found)
    assert (await line.run(ReviewResult())).state == "posted"
    assert found.await_args.kwargs["required"] is True
    line.writer.post_review.assert_not_called()


async def test_a_run_past_its_deadline_does_not_end_the_retries(line, run_late):
    await line.run()
    row = await run_late(line.claim())
    assert (row.state, row.output_retry_count) == ("queued", 2)
    assert line.status().reason.startswith("The review did not finish in time.")


async def test_a_requested_review_starts_the_waiting_retry(line):
    await line.run()
    await line.run()
    assert line.claim() is None
    line.now += 60
    row, created = line.request("asked")
    assert (row.id, created) == (line.first.id, False)
    # The same delivery again changes nothing.
    line.now += 1
    line.request("asked")
    job = line.claim()
    assert (job.id, job.output_retry_since) == (line.first.id, line.now - 1)


def test_a_lost_lease_changes_nothing(line):
    job = line.claim()
    assert not line.store.retry_invalid_output(replace(job, lease_owner="other"), "late")
    assert line.store.get(job.id).state == "running"


@pytest.mark.parametrize("ended", [False, True])
async def test_an_earlier_run_cannot_change_the_next_one(line, ended):
    await line.run()
    old = line.claim()
    line.now += 61
    line.store.interrupt_expired(line.now)
    current = line.claim()
    assert (current.lease_owner, current.output_retry_count) == (
        old.lease_owner,
        old.output_retry_count,
    )
    if ended:
        line.now += OUTPUT_RETRY_WINDOW_SECONDS
    assert not line.store.retry_invalid_output(old, "late")
    assert line.store.get(old.id) == current


async def test_the_status_reads_the_retry_of_current_and_archived_rounds(line):
    await line.run()
    waiting = await line.run()
    (row,) = line.store.status_rows("github", "example", "project", [1])
    expected = (2, waiting.output_failed_at, waiting.retry_at)
    assert (row.output_retry_count, row.output_failed_at, row.retry_at) == expected
    assert (row.archived, row.waiting_for_room, row.seat_error) == (0, 0, "")
    line.now = waiting.retry_at
    while (row := await line.run()).state == "queued":
        line.now = row.retry_at
    line.request("again")
    rows = line.store.status_rows("github", "example", "project", [1])
    counts = {row.archived: (row.output_retry_count, row.output_failed_at) for row in rows}
    assert counts[0] == (0, 0)
    assert counts[1][0] > 2 and counts[1][1] == 0


def test_the_other_gate_model_goes_first_and_grok_stays_last():
    for detected in (set(), {"claude"}, {"codex"}):
        plain = review_routing("gate", "", detected, "").preference
        swapped = review_routing("gate", "", detected, "", alternate=True).preference
        assert swapped == (plain[1], plain[0], "grok")
