"""One rule says where a pull request's review stands, and one MCP tool returns it."""

from __future__ import annotations

import json
import time
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from mira.auto_review import store as store_module
from mira.auto_review.activity import record_posted_review
from mira.auto_review.poster import REQUIRED_CHECK_INCOMPLETE
from mira.auto_review.status import ReviewStatus, commit_statuses, review_statuses
from mira.auto_review.store import (
    POST_TRANSIENT_FAILED_CODE,
    PROVIDER_ERROR_CODE,
    RETRYABLE_SKIP_CODES,
    AutoReviewRequest,
    AutoReviewStore,
)
from mira.dashboard.db import AppDatabase
from mira.index.store import IndexStore
from mira.models import PRInfo, ReviewComment, ReviewResult, Severity
from tests.server_db import BACKENDS, app_database

OWNER, REPO, PR = "example", "project", 7
OLD, NEW = "a" * 40, "b" * 40
SECRET = "Traceback: token=internal-detail"


@pytest.fixture(params=BACKENDS)
def store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> Iterator[AutoReviewStore]:
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    with app_database(request.param, "") as database:
        monkeypatch.setattr("mira.dashboard.api._app_db", database)
        yield AutoReviewStore(database)


def push(store: AutoReviewStore, sha: str = NEW, role: str = "gate", number: int = PR):
    row, inserted = store.enqueue(
        platform="github",
        owner=OWNER,
        repo=REPO,
        pr_number=number,
        head_sha=sha,
        base_sha="c" * 40,
        installation_id=42,
        role=role,
    )
    assert inserted
    return row


def claim(store: AutoReviewStore) -> AutoReviewRequest:
    job = store.claim_next("worker", lease_seconds=60, deadline_seconds=60)
    assert job is not None
    return job


def start(store: AutoReviewStore, sha: str = NEW, role: str = "gate", number: int = PR):
    row = push(store, sha, role, number)
    job = claim(store)
    assert job.id == row.id
    return job


def finish(
    store: AutoReviewStore,
    job: AutoReviewRequest,
    confidence: int,
    blockers: int = 0,
    warnings: int = 0,
    *,
    incomplete: bool = False,
    review_id: int = 900,
    event: bool = True,
) -> None:
    assert store.begin_post(job.id)
    assert store.mark_posted(
        job.id, review_id, confidence=confidence, required_check_incomplete=incomplete
    )
    if event:
        found = [Severity.BLOCKER] * blockers + [Severity.WARNING] * warnings
        comments = [
            ReviewComment(
                path="a.py",
                line=1,
                end_line=None,
                severity=severity,
                category="bug",
                title="t",
                body="b",
                confidence=0.9,
            )
            for severity in found
        ]
        info = PRInfo(
            title="",
            description="",
            base_branch="",
            head_branch="",
            url="https://example.test/7",
            number=job.pr_number,
            owner=OWNER,
            repo=REPO,
        )
        assert record_posted_review(job, info, ReviewResult(comments=comments, summary=""))


def post(store: AutoReviewStore, confidence: int, *args, role: str = "gate", sha=NEW, **kwargs):
    job = start(store, sha, role)
    finish(store, job, confidence, *args, **kwargs)
    return job


def status(store: AutoReviewStore, sha: str = "") -> ReviewStatus:
    return review_statuses(store, OWNER, REPO, [PR], heads={PR: sha} if sha else None)[PR]


def set_columns(store: AutoReviewStore, request_id: str, **columns: object) -> None:
    with store._cursor() as cur:
        cur.execute(
            f"UPDATE auto_review_requests SET {', '.join(f'{c} = ?' for c in columns)} "
            "WHERE id = ?",
            (*columns.values(), request_id),
        )


def test_no_review_on_record(store):
    found = status(store)
    assert (found.state, found.head_sha, found.roles) == ("none", "", ())
    push(store)
    assert status(store, OLD).state == "none"


def test_status_shows_confirmed_account_limits_without_the_provider_detail(store):
    job = start(store)
    store.mark_skipped(job.id, PROVIDER_ERROR_CODE, f"kory_seat_exhausted: {SECRET}")
    found = status(store)
    assert found.state == "skipped"
    assert found.reason == "No eligible review account has room."


def test_status_shows_a_live_room_wait(store):
    job = start(store)
    work = store.create_work(job.id, prompt="check", model="auto", timeout_seconds=60)
    with store._cursor() as cur:
        cur.execute(
            "UPDATE auto_review_work SET room_wait_until = ? WHERE id = ?", (time.time() + 60, work)
        )
    assert status(store).state == "waiting"
    assert status(store).reason == "Waiting for room on a review account."
    assert store.claim_work("seat").id == work
    assert status(store).state == "reviewing"


def test_queued_then_reviewing(store):
    push(store)
    queued = status(store)
    assert (queued.state, queued.head_sha, queued.started_at) == ("queued", NEW, None)
    assert (queued.attempt, queued.max_attempts) == (1, 3)
    claim(store)
    running = status(store)
    assert running.state == "reviewing"
    assert running.started_at.endswith("+00:00")


def test_new_head_is_ready_while_an_older_commit_is_reviewing(store):
    old = start(store, OLD, "gate")
    push(store, NEW, "gate")
    push(store, NEW, "opinion")
    found = status(store)
    assert (found.head_sha, found.state) == (NEW, "queued")
    assert {role.role: role.state for role in found.roles} == {
        "gate": "queued",
        "opinion": "queued",
    }
    assert status(store, OLD).state == "reviewing"
    claim(store)  # opinion
    store.supersede_predecessors(claim(store))
    assert store.get(old.id).state == "superseded"
    assert status(store, OLD).state == "superseded"


def test_replaced_commit_is_superseded_and_a_finished_one_keeps_its_result(store):
    push(store, OLD)
    push(store, NEW)
    assert status(store, OLD).state == "superseded"
    assert status(store).state == "queued"
    finish(store, claim(store), 4)
    newest = "d" * 40
    push(store, newest)
    assert status(store).head_sha == newest
    assert status(store, NEW).state == "passed"


def test_older_commit_put_back_on_the_queue_is_superseded(store):
    old = start(store, OLD)
    push(store, NEW)
    assert store.requeue_unposted(old.id)
    assert status(store, OLD).state == "superseded"


def test_force_push_back_to_a_reviewed_commit_makes_it_current_again(store):
    post(store, 4, sha=OLD)
    newer = start(store, NEW)
    store.supersede_running(newer)
    found = status(store)
    assert (found.head_sha, found.state) == (OLD, "passed")
    assert status(store, NEW).state == "superseded"


def test_every_commit_superseded_still_answers(store):
    store.supersede_running(start(store))
    assert status(store).state == "superseded"


def test_interruptions_retry_then_skip(store):
    push(store)
    for attempt in (2, 3):
        job = claim(store)
        assert store.requeue_unposted(job.id)
        found = status(store)
        assert (found.state, found.attempt, found.max_attempts) == ("retrying", attempt, 3)
        assert found.started_at is None
        assert "interrupted" in found.reason
    job = claim(store)
    again = status(store)
    assert (again.state, again.attempt) == ("reviewing", 3)
    assert not store.requeue_unposted(job.id)
    skipped = status(store)
    assert (skipped.state, skipped.attempt, skipped.max_attempts) == ("skipped", 3, 3)
    assert "not retried by itself" in skipped.next_step


def test_lapsed_lease_is_a_retry(store):
    start(store)
    assert store.interrupt_expired(time.time() + 120) == 1
    assert status(store).state == "retrying"


@pytest.mark.parametrize(
    ("message", "retry_words", "skip_words"),
    [
        (SECRET, "model was unavailable", "stayed unavailable"),
        (REQUIRED_CHECK_INCOMPLETE, "review check did not finish", "review check did not"),
    ],
)
def test_model_failures_retry_then_skip(store, message, retry_words, skip_words):
    push(store)
    for attempt in (2, 3):
        job = claim(store)
        store.retry_seat_failure(job, message)
        found = status(store)
        assert (found.state, found.attempt, found.max_attempts) == ("retrying", attempt, 3)
        assert retry_words in found.reason
        set_columns(store, job.id, retry_at=0)
    store.retry_seat_failure(claim(store), message)
    skipped = status(store)
    assert (skipped.state, skipped.attempt) == ("skipped", 3)
    assert skip_words in skipped.reason
    assert SECRET not in json.dumps(skipped.as_dict())


def test_mixed_failures_never_show_an_attempt_past_the_limit(store):
    row = push(store)
    for interruptions in range(3):
        for failures in range(3):
            set_columns(store, row.id, interrupt_count=interruptions, seat_retry_count=failures)
            found = status(store)
            assert found.attempt == 1 + interruptions + failures
            assert found.attempt <= found.max_attempts


def test_finished_review_that_github_did_not_take_is_retrying(store):
    job = start(store)
    assert store.begin_post(job.id)
    assert store.defer_post(
        job.id,
        retry_at=time.time() + 60,
        result_json="{}",
        code="post_transient",
        message=SECRET,
    )
    found = status(store)
    assert (found.state, found.attempt) == ("retrying", 1)
    assert "GitHub did not respond" in found.reason


@pytest.mark.parametrize("code", sorted({*RETRYABLE_SKIP_CODES, "review_failed", "new_code"}))
def test_skips_say_whether_they_retry_and_hide_internal_text(store, code):
    job = start(store)
    assert store.mark_skipped(job.id, code, SECRET)
    found = status(store)
    assert found.state == "skipped"
    assert ("next pull request event" in found.next_step) == (code in RETRYABLE_SKIP_CODES)
    text = json.dumps(found.as_dict())
    assert SECRET not in text


def test_every_retryable_code_has_plain_words():
    from mira.auto_review.status import _SKIP_REASONS

    assert set(_SKIP_REASONS) >= RETRYABLE_SKIP_CODES
    assert {PROVIDER_ERROR_CODE, POST_TRANSIENT_FAILED_CODE} <= set(_SKIP_REASONS)


def test_passed_with_no_warnings_needs_no_action(store):
    post(store, 4)
    assert (status(store).warnings, status(store).next_step) == (0, "No action needed.")


def test_passed_with_warnings(store):
    post(store, 4, 0, 2)
    found = status(store)
    assert (found.state, found.blockers, found.warnings) == ("passed", 0, 2)
    assert "warnings" in found.next_step


def test_blockers_count(store):
    post(store, 2, 2, 1)
    found = status(store)
    assert (found.state, found.blockers, found.warnings) == ("blockers", 2, 1)
    assert found.reason == "The review found 2 blockers."


def test_unknown_counts_are_null_and_never_a_pass_without_a_score(store):
    post(store, 4, event=False)
    found = status(store)
    assert (found.state, found.warnings) == ("passed", None)
    assert "warning count is unknown" in found.next_step
    for confidence, state in ((2, "blockers"), (0, "skipped")):
        row = store.get_by_head(OWNER, REPO, PR, NEW)
        set_columns(store, row.id, posted_confidence=confidence)
        found = status(store)
        assert (found.state, found.blockers) == (state, None)


def test_a_score_of_two_without_a_known_blocker_is_not_a_pass(store):
    post(store, 2)
    found = status(store)
    assert (found.state, found.blockers, found.reason) == (
        "blockers",
        0,
        "The review scored 2/5.",
    )


def test_two_events_that_both_match_leave_the_counts_unknown(store):
    job = post(store, 4, 0, 1)
    row = store.get(job.id)
    with closing(IndexStore.open(OWNER, REPO)) as index:
        now = row.finished_at + 0.01
        index.record_review(
            pr_number=PR,
            pr_title="",
            pr_url="",
            comments_posted=3,
            blockers=0,
            warnings=3,
            duration_ms=int((now - row.started_at) * 1000),
            created_at=now,
        )
    assert (status(store).state, status(store).warnings) == ("passed", None)


def _finding(store: AutoReviewStore, key: str, *, blockers: int, review_id: int = 900) -> None:
    assert store.record_disposition(
        owner=OWNER,
        repo=REPO,
        pr_number=PR,
        head_sha=NEW,
        base_sha="",
        role="gate",
        finding_key=key,
        status="open",
        comment_id=1,
        review_id=review_id,
        gate_blockers=blockers,
        gate_warnings=1,
    )


def _settle(store: AutoReviewStore, key: str) -> None:
    store.resolve_finding(OWNER, REPO, PR, NEW, key, "dec_1", "settled")
    row = next(d for d in store.dispositions_for_head(OWNER, REPO, PR, NEW) if d.finding_key == key)
    store.mark_comment_synced(row.id)


def test_blockers_settled_by_a_decision_are_not_counted(store):
    post(store, 2, 2, 1)
    _finding(store, "one", blockers=2)
    _finding(store, "two", blockers=2)
    _finding(store, "earlier-review", blockers=9, review_id=899)
    assert status(store).blockers == 2
    _settle(store, "one")
    assert (status(store).state, status(store).blockers) == ("blockers", 1)
    _settle(store, "two")
    found = status(store)
    assert (found.state, found.blockers, found.warnings) == ("passed", 0, 1)


def test_incomplete_required_check_is_never_a_pass(store):
    post(store, 0, 1, incomplete=True)
    _finding(store, "one", blockers=1)
    assert status(store).state == "blockers"
    _settle(store, "one")
    found = status(store)
    assert found.state == "skipped"
    assert "review check did not finish" in found.reason


def test_five_of_five_opinion_settles_a_waiting_or_skipped_gate(store):
    gate = start(store, role="gate")
    post(store, 5, role="opinion")
    found = status(store)
    assert (found.state, found.settled_by) == ("passed", "opinion")
    assert {role.role: role.state for role in found.roles} == {
        "gate": "reviewing",
        "opinion": "passed",
    }
    store.mark_skipped(gate.id, "review_failed", SECRET)
    assert status(store).state == "passed"


def test_gate_review_the_queue_drops_after_a_five_of_five_is_not_a_failure(store):
    post(store, 5, role="opinion")
    push(store, role="gate")
    assert store.claim_next("worker", lease_seconds=60, deadline_seconds=60) is None
    found = status(store)
    assert (found.state, found.settled_by) == ("passed", "opinion")
    assert (found.roles[0].state, found.roles[0].next_step) == ("skipped", "No action needed.")


@pytest.mark.parametrize("last", ["gate", "opinion"])
def test_latest_of_two_five_of_five_reviews_settles_during_a_rerun(store, last):
    jobs = {role: start(store, role=role) for role in ("gate", "opinion")}
    first = "opinion" if last == "gate" else "gate"
    finish(store, jobs[first], 5, 0, 0, review_id=901)
    finish(store, jobs[last], 5, 0, 2, review_id=902)
    _rerun(store, "one")
    found = status(store)
    assert found.roles[0].state == "queued"
    assert (found.state, found.settled_by, found.warnings) == ("passed", last, 2)


def test_gate_blocker_outweighs_a_five_of_five_opinion(store):
    gate = start(store, role="gate")
    post(store, 5, role="opinion", review_id=901)
    finish(store, gate, 2, 1)
    found = status(store)
    assert (found.state, found.settled_by, found.blockers) == ("blockers", "gate", 1)


@pytest.mark.parametrize(("gate", "state"), [((4,), "passed"), ((2, 1), "blockers")])
def test_gate_settles_when_no_review_is_five_of_five(store, gate, state):
    post(store, 4, role="opinion", review_id=901)
    push(store, role="gate")
    assert status(store).state == "queued"
    finish(store, claim(store), *gate)
    assert (status(store).state, status(store).settled_by) == (state, "gate")


def test_opinion_alone_settles_when_there_is_no_gate_review(store):
    post(store, 2, 1, role="opinion")
    assert (status(store).state, status(store).settled_by) == ("blockers", "opinion")


def _rerun(store: AutoReviewStore, key: str) -> None:
    _, created = store.request_review(
        owner=OWNER,
        repo=REPO,
        pr_number=PR,
        head_sha=NEW,
        base_sha="",
        installation_id=42,
        title="",
        delivery_key=key,
        role="gate",
        skill="",
    )
    assert created


def test_rerun_shows_progress_and_a_failed_rerun_keeps_the_posted_result(store):
    post(store, 2, 1)
    _rerun(store, "one")
    assert status(store).state == "queued"
    store.mark_skipped(claim(store).id, "review_failed", SECRET)
    assert (status(store).state, status(store).blockers) == ("blockers", 1)
    _rerun(store, "two")
    finish(store, claim(store), 4, review_id=902)
    assert status(store).state == "passed"


def test_earlier_five_of_five_holds_until_a_rerun_finds_a_blocker(store):
    post(store, 5)
    _rerun(store, "one")
    assert status(store).state == "passed"
    assert status(store).roles[0].state == "queued"
    finish(store, claim(store), 2, 1, review_id=902)
    assert status(store).state == "blockers"


def test_many_pull_requests_use_a_fixed_number_of_indexed_reads(tmp_path, monkeypatch):
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    database = AppDatabase(url="", admin_password="")
    store = AutoReviewStore(database)
    numbers = list(range(1, 101))
    for number in numbers:
        finish(store, start(store, number=number), 4, 0, number % 3)
    statements: list[str] = []
    conn = database._sqlite_conn
    conn.set_trace_callback(statements.append)
    try:
        found = review_statuses(store, OWNER, REPO, numbers)
    finally:
        conn.set_trace_callback(None)
    assert [found[number].warnings for number in numbers] == [n % 3 for n in numbers]
    reads = [sql for sql in statements if sql.startswith("SELECT")]
    assert len(reads) == 2
    for sql in reads:
        plan = [row[3] for row in conn.execute(f"EXPLAIN QUERY PLAN {sql}")]
        assert any("SEARCH" in line for line in plan) and not any("SCAN" in line for line in plan)


def test_several_commits_get_the_status_each_gets_alone(store):
    """Blockers, a clean review, a rerun, a replaced push, a live review and no review."""
    other = PR + 1
    shas = [letter * 40 for letter in "123456"]
    post(store, 2, 1, 2, sha=shas[0], review_id=901)
    post(store, 4, 0, 1, sha=shas[1], role="opinion", review_id=903)
    post(store, 5, sha=shas[1], review_id=902)
    post(store, 3, 1, sha=shas[2], review_id=904, event=False)
    push(store, shas[3])
    start(store, shas[4], number=other)
    wanted = {PR: [*shas, ""], other: [shas[4], shas[0], ""]}

    found = commit_statuses(store, OWNER, REPO, wanted)

    assert found == {
        number: [
            review_statuses(store, OWNER, REPO, [number], heads={number: sha})[number]
            for sha in named
        ]
        for number, named in wanted.items()
    }
    assert [s.head_sha for s in found[PR]][:-1] == shas
    assert len({s.state for named in found.values() for s in named}) >= 4


@pytest.fixture
def tool(store, monkeypatch):
    from mira.registry import access, mcp
    from mira.registry.model import Actor

    monkeypatch.setattr("mira.registry.get_registry", lambda: object())
    monkeypatch.setattr(
        mcp,
        "context_for_actor",
        lambda _: access.AccessContext("member", "read", frozenset({"team"})),
    )
    policy = SimpleNamespace(
        corpus_id="team",
        repositories=(("1", "example/project"),),
        admits_repository=lambda repo: repo.lower() == "example/project",
    )
    monkeypatch.setattr(access, "current_policy", lambda: policy)

    async def call(claims=None, **args):
        message = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "get_review_status",
                "arguments": {"repo": "example/project", "pr_numbers": [PR], **args},
            },
        }
        return (await mcp.handle_message(message, Actor("agent", "member"), claims))["result"]

    return call


async def test_tool_answers_each_pull_request_in_order(store, tool):
    post(store, 4, 0, 1)
    # Works with the review executor off, and matches the name without case.
    result = await tool(repo="Example/Project", pr_numbers=[8, PR, PR])
    assert not result["isError"]
    none, passed = result["structuredContent"]["pull_requests"]
    assert (none["pr_number"], none["state"]) == (8, "none")
    assert (passed["head_sha"], passed["state"], passed["warnings"]) == (NEW, "passed", 1)
    assert passed["roles"][0]["role"] == "gate"


async def test_tool_refuses_other_repositories_the_same_way(tool):
    denied = await tool(repo="example/private")
    scoped = await tool(claims={"repos": ["example/other"]})
    assert denied["isError"] and scoped["isError"]
    assert denied["content"] == scoped["content"] == [{"type": "text", "text": "not found"}]
    assert not (await tool(claims={"repos": ["example/*"]}))["isError"]


@pytest.mark.parametrize("numbers", [[], [0], [True], ["7"], 7, None, list(range(1, 102))])
async def test_tool_bounds_its_input(tool, numbers):
    result = await tool(pr_numbers=numbers)
    assert result["isError"]
    assert "pull request numbers" in result["content"][0]["text"]


async def test_tool_reports_a_failed_read_without_internal_text(store, tool, monkeypatch):
    def broken(*_args):
        raise RuntimeError(SECRET)

    monkeypatch.setattr(store_module.AutoReviewStore, "status_rows", broken)
    result = await tool()
    assert result["isError"]
    assert "unavailable" in result["content"][0]["text"]
    assert SECRET not in json.dumps(result)
