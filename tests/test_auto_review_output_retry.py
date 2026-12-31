"""A gate review whose answer could not be read runs again by itself."""

import time
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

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


async def test_a_closed_pull_request_ends_the_retries(line):
    await line.run()
    line.reader.get_pull.return_value = replace(frozen(HEADS[0]).meta, state="closed")
    assert (await line.run()).state == "skipped"
    assert len(line.lines) == 1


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
        line.now = row.retry_at


async def test_a_run_past_its_deadline_does_not_end_the_retries(line, monkeypatch):
    await line.run()
    job = line.claim()
    executor = AutoReviewExecutor(line.store, AsyncMock())
    executor.worker_id = "worker"
    monkeypatch.setattr(
        "mira.auto_review.runner.execute_request", AsyncMock(side_effect=TimeoutError)
    )
    await executor._run(job)
    row = line.store.get(job.id)
    assert (row.state, row.output_retry_count) == ("queued", 2)


async def test_a_requested_review_starts_the_waiting_retry(line):
    await line.run()
    await line.run()
    assert line.claim() is None
    row, created = line.store.request_review(
        head_sha=HEADS[0],
        base_sha=BASE,
        installation_id=1,
        title="",
        delivery_key="asked",
        role="gate",
        skill="review-pr",
        **PULL,
    )
    assert (row.id, created) == (line.first.id, False)
    assert line.claim().id == line.first.id


def test_a_lost_lease_changes_nothing(line):
    job = line.claim()
    assert not line.store.retry_invalid_output(replace(job, lease_owner="other"), "late")
    assert line.store.get(job.id).state == "running"


def test_the_other_gate_model_goes_first_and_grok_stays_last():
    for detected in (set(), {"claude"}, {"codex"}):
        plain = review_routing("gate", "", detected, "").preference
        swapped = review_routing("gate", "", detected, "", alternate=True).preference
        assert swapped == (plain[1], plain[0], "grok")
