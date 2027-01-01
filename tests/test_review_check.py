"""One GitHub check per commit follows the shared review status, off the review path."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

from mira.auto_review import review_check, runner
from mira.auto_review.review_check import CHECK_NAME, ReviewCheckPublisher
from mira.auto_review.runner import AutoReviewExecutor
from mira.auto_review.status import ReviewStatus
from mira.auto_review.store import PROVIDER_ERROR_CODE, AutoReviewStore
from tests.server_db import BACKENDS, app_database
from tests.test_review_status import NEW, OLD, OWNER, PR, REPO, claim, finish, post, push, start

APP = 77


class GitHub:
    """The check run calls of one repository. ``checks`` maps id to the run shown."""

    def __init__(self) -> None:
        self.permissions: dict[str, str] = {"checks": "write"}
        self.checks: dict[int, dict[str, Any]] = {}
        self.calls: list[tuple[str, str]] = []
        self.tokens: list[str] = []
        self.fail: list[httpx.Response] = []
        # Applies the next write, then loses the reply.
        self.lose_reply = False
        # A finished check cannot go back to an open status.
        self.keep_finished = False

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self.handle))

    @property
    def writes(self) -> list[tuple[str, str]]:
        return [call for call in self.calls if call[0] in ("POST", "PATCH")]

    def handle(self, request: httpx.Request) -> httpx.Response:
        import json

        path = request.url.path
        self.calls.append((request.method, path))
        if path.startswith("/app/installations/"):
            return httpx.Response(200, json={"app_id": APP, "permissions": self.permissions})
        self.tokens.append(request.headers["authorization"])
        if request.method != "GET" and self.fail:
            return self.fail.pop(0)
        if request.method == "GET":
            sha = path.split("/")[-2]
            assert request.url.params["check_name"] == CHECK_NAME
            runs = [run for run in self.checks.values() if run["head_sha"] == sha]
            return httpx.Response(200, json={"check_runs": runs})
        body = json.loads(request.content)
        if request.method == "POST":
            run = {"id": 500 + len(self.checks), "app": {"id": APP}}
            self.checks[run["id"]] = run
        else:
            run = self.checks[int(path.rsplit("/", 1)[1])]
            if self.keep_finished and run["status"] == "completed" != body["status"]:
                return httpx.Response(200, json=run)
        run.update(body)
        if run["status"] != "completed":
            run["conclusion"] = None
        if self.lose_reply:
            self.lose_reply = False
            raise httpx.ReadTimeout("lost")
        return httpx.Response(200, json=run)

    def shown(self, sha: str = NEW) -> tuple[str, str | None]:
        """The newest check on the commit."""
        run = max((r for r in self.checks.values() if r["head_sha"] == sha), key=lambda r: r["id"])
        return run["status"], run.get("conclusion")


class Auth:
    def __init__(self) -> None:
        self.minted = 0
        self.cached = ""

    def app_headers(self) -> dict[str, str]:
        return {"Authorization": "Bearer jwt"}

    def forget_installation_token(self, installation_id: int) -> None:
        self.cached = ""

    async def get_installation_token(self, installation_id: int) -> str:
        assert installation_id == 42
        if not self.cached:
            self.minted += 1
            self.cached = f"token-{self.minted}"
        return self.cached


@pytest.fixture(params=BACKENDS)
def store(tmp_path, monkeypatch, request) -> Iterator[AutoReviewStore]:
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    monkeypatch.delenv("MIRA_GITHUB_API_URL", raising=False)
    monkeypatch.setattr(review_check, "WRITE_GAP_SECONDS", 0.0)
    monkeypatch.setattr(review_check, "TAKEOVER_WAIT_SECONDS", 0.0)
    with app_database(request.param, "") as database:
        monkeypatch.setattr("mira.dashboard.api._app_db", database)
        yield AutoReviewStore(database)


@pytest.fixture
def github() -> GitHub:
    return GitHub()


@pytest.fixture
def auth() -> Auth:
    return Auth()


@pytest.fixture
def publisher(store, github) -> ReviewCheckPublisher:
    return ReviewCheckPublisher(store, "one", github.client)


def check_row(store: AutoReviewStore, sha: str = NEW):
    return store.stored_checks(OWNER, REPO, [sha]).get(sha)


def age(store: AutoReviewStore, seconds: float) -> None:
    """Make every stored review and finding look unchanged for ``seconds``."""
    with store._cursor() as cur:
        for table in ("auto_review_requests", "auto_review_dispositions"):
            cur.execute(f"UPDATE {table} SET updated_at = ?", (time.time() - seconds,))  # noqa: S608


def retry_now(store: AutoReviewStore) -> None:
    with store._cursor() as cur:
        cur.execute("UPDATE auto_review_checks SET retry_at = 0")


def test_the_name_other_tools_match_does_not_change() -> None:
    assert CHECK_NAME == "Kory Source review"


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        ("queued", ("queued", None)),
        ("waiting", ("queued", None)),
        ("reviewing", ("in_progress", None)),
        ("retrying", ("in_progress", None)),
        ("passed", ("completed", "success")),
        ("blockers", ("completed", "failure")),
        ("skipped", ("completed", "action_required")),
        ("superseded", ("completed", "neutral")),
    ],
)
def test_each_state_maps_to_one_check_state(state, expected) -> None:
    status = ReviewStatus(PR, NEW, state, "Why.", "Next.", started_at="2026-01-02T03:04:05+00:00")
    payload = review_check.check_payload(OWNER, REPO, status)
    assert (payload["status"], payload.get("conclusion")) == expected
    assert payload["output"] == {"title": "Why.", "summary": "Next."}
    assert payload["details_url"] == f"https://github.com/{OWNER}/{REPO}/pull/{PR}"
    assert payload.get("started_at") == (
        None if expected[0] == "queued" else "2026-01-02T03:04:05Z"
    )


def test_every_known_state_is_mapped_and_ordered() -> None:
    from typing import get_args

    from mira.auto_review.status import ReviewState

    states = set(get_args(ReviewState)) - {"none"}
    assert set(review_check.CHECK_STATES) == set(review_check.ATTENTION_ORDER) == states


async def test_one_check_follows_the_review_in_place(store, github, auth, publisher) -> None:
    push(store)
    await publisher.run(auth)
    assert github.shown() == ("queued", None)
    job = claim(store)
    await publisher.run(auth)
    assert github.shown() == ("in_progress", None)
    finish(store, job, 2, blockers=1)
    await publisher.run(auth)
    assert github.shown() == ("completed", "failure")
    (only,) = github.checks.values()
    assert only["name"] == CHECK_NAME
    assert only["output"]["title"] == "The review found 1 blocker."
    done = len(github.calls)
    await publisher.run(auth)
    assert len(github.calls) == done, "an unchanged state calls GitHub"


async def test_both_roles_and_a_final_score_settle_the_check(
    store, github, auth, publisher
) -> None:
    gate = start(store, role="gate")
    opinion = start(store, role="opinion")
    finish(store, opinion, 4)
    await publisher.run(auth)
    assert github.shown() == ("in_progress", None), "the gate decides while it runs"
    store.mark_skipped(gate.id, PROVIDER_ERROR_CODE, "x")
    await publisher.run(auth)
    assert github.shown() == ("completed", "action_required")
    post(store, 5, role="security")
    await publisher.run(auth)
    assert github.shown() == ("completed", "success")
    assert len(github.checks) == 1


async def test_two_fast_pushes(store, github, auth, publisher) -> None:
    running = start(store, OLD)
    push(store, NEW)
    await publisher.run(auth)
    assert (github.shown(OLD), github.shown(NEW)) == (("in_progress", None), ("queued", None))
    titles = {run["head_sha"]: run["output"]["title"] for run in github.checks.values()}
    assert titles[NEW] == "The review is queued."
    current = claim(store)
    assert store.get(running.id).state == "running"
    store.supersede_predecessors(current)
    await publisher.run(auth)
    assert github.shown(OLD) == ("completed", "neutral")
    assert github.shown(NEW) == ("in_progress", None)
    assert len(github.checks) == 2


async def test_restart_in_the_middle_of_a_review(store, github, auth, publisher) -> None:
    job = start(store)
    await publisher.run(auth)
    # The instance dies here. The review ends with no publisher running, long ago.
    finish(store, job, 4)
    age(store, 3 * 24 * 3600)
    publisher.release()
    after = ReviewCheckPublisher(store, "two", github.client)
    await after.run(auth)
    assert github.shown() == ("completed", "success")
    assert len(github.checks) == 1


async def test_write_cut_off_by_a_shutdown_is_repeated(store, github, auth, publisher) -> None:
    job = start(store)
    await publisher.run(auth)
    # The write reached GitHub, and the instance stopped before it stored that.
    store.begin_check(OWNER, REPO, NEW)
    next(iter(github.checks.values())).update(status="completed", conclusion="success")
    assert job.state == "running"
    publisher.release()
    await ReviewCheckPublisher(store, "two", github.client).run(auth)
    assert github.shown() == ("in_progress", None)


async def test_replaced_instance_stops_and_resumes_when_the_newer_one_leaves(
    store, github, auth, publisher
) -> None:
    started = store.register_runner("one", "v1")
    push(store)
    await publisher.run(auth)
    newer = ReviewCheckPublisher(store, "two", github.client)
    store.register_runner("two", "v2", started + 5)
    job = claim(store)
    before = len(github.writes)
    await publisher.run(auth)
    assert len(github.writes) == before, "the replaced instance still wrote"
    await newer.run(auth)
    assert github.shown() == ("in_progress", None)
    newer.release()
    store.remove_runner("two")
    finish(store, job, 4)
    await publisher.run(auth)
    assert github.shown() == ("completed", "success")
    assert len(github.checks) == 1


async def test_two_copies_of_one_release_do_not_both_write(store, github, auth, publisher) -> None:
    started = store.register_runner("one", "v1")
    store.register_runner("two", "v1", started + 5)
    push(store)
    await publisher.run(auth)
    claim(store)
    writes = len(github.writes)
    await ReviewCheckPublisher(store, "two", github.client).run(auth)
    assert len(github.writes) == writes


async def test_instance_replaced_during_a_pass_stops_before_the_write(
    store, github, auth, publisher
) -> None:
    started = store.register_runner("one", "v1")
    push(store)
    get_token = auth.get_installation_token

    async def replaced(installation_id: int) -> str:
        store.register_runner("two", "v2", started + 5)
        return await get_token(installation_id)

    auth.get_installation_token = replaced
    await publisher.run(auth)
    assert github.writes == []
    assert check_row(store).attempts == 0
    # Once the newer one has left, it starts over with a full pass.
    auth.get_installation_token = get_token
    store.remove_runner("two")
    age(store, 600)
    await publisher.run(auth)
    assert github.shown() == ("queued", None)


async def test_new_publisher_waits_for_the_old_ones_last_request(
    store, github, auth, publisher, monkeypatch
) -> None:
    monkeypatch.setattr(review_check, "TAKEOVER_WAIT_SECONDS", 60.0)
    push(store)
    await publisher.run(auth)
    assert github.calls == []
    publisher._write_from = 0.0
    await publisher.run(auth)
    assert github.shown() == ("queued", None)


async def test_missing_permission_is_quiet_and_the_grant_turns_it_on(
    store, github, auth, publisher, caplog, monkeypatch
) -> None:
    caplog.set_level(logging.INFO, logger=review_check.__name__)
    github.permissions = {"checks": "read"}
    auth.cached = "token-before-the-grant"
    push(store)
    for _ in range(20):
        await publisher.run(auth)
    assert github.calls == [("GET", "/app/installations/42")]
    (line,) = caplog.records
    assert (line.levelname, "Checks write permission" in line.getMessage()) == ("INFO", True)
    assert check_row(store) is None

    monkeypatch.setattr(review_check, "PERMISSION_RECHECK_SECONDS", 0.0)
    publisher._installations[42].next_at = 0.0
    await publisher.run(auth)
    assert len(caplog.records) == 1, "a second look logs again"
    github.permissions = {"checks": "write"}
    await publisher.run(auth)
    assert github.shown() == ("queued", None)
    assert set(github.tokens) == {"Bearer token-1"}


async def test_permission_taken_away_turns_it_off(store, github, auth, publisher) -> None:
    push(store)
    await publisher.run(auth)
    claim(store)
    github.permissions = {}
    github.fail = [httpx.Response(403, json={"message": "Resource not accessible"})]
    await publisher.run(auth)
    retry_now(store)
    writes = len(github.writes)
    for _ in range(5):
        await publisher.run(auth)
    assert len(github.writes) == writes


async def test_github_5xx_is_retried_with_growing_delays(
    store, github, auth, publisher, caplog
) -> None:
    push(store)
    github.fail = [httpx.Response(502), httpx.Response(503)]
    delays = []
    for _ in range(2):
        before = time.time()
        await publisher.run(auth)
        delays.append(check_row(store).retry_at - before)
        tried = len(github.writes)
        await publisher.run(auth)
        assert len(github.writes) == tried, "it did not wait"
        retry_now(store)
    assert delays[1] > delays[0] >= review_check.RETRY_BASE_SECONDS
    assert "GitHub answered 502" in caplog.text
    # The retry is due although nothing about the review changed since.
    age(store, 600)
    await publisher.run(auth)
    assert github.shown() == ("queued", None)
    assert check_row(store).attempts == 0


@pytest.mark.parametrize(
    "headers",
    [
        {"retry-after": "120"},
        {"x-ratelimit-remaining": "0", "x-ratelimit-reset": "in an hour"},
    ],
)
async def test_rate_limit_pauses_every_write(store, github, auth, publisher, headers) -> None:
    if "x-ratelimit-reset" in headers:
        # Set here, not at collection: a long test job would let the hour pass.
        headers = {**headers, "x-ratelimit-reset": str(int(time.time()) + 3600)}
    push(store, number=PR)
    push(store, OLD, number=PR + 1)
    if "x-ratelimit-reset" in headers:
        # Read the clock here: a slow run reaches this test over an hour after it was collected.
        headers = {**headers, "x-ratelimit-reset": str(int(time.time()) + 3600)}
    github.fail = [httpx.Response(403, headers=headers)]
    await publisher.run(auth)
    assert len(github.writes) == 1
    assert max(row.retry_at for row in store.stored_checks(OWNER, REPO, [OLD, NEW]).values()) >= (
        time.time() + 100
    )
    await publisher.run(auth)
    assert len(github.writes) == 1


async def test_lost_create_reply_does_not_make_a_second_check(
    store, github, auth, publisher
) -> None:
    push(store)
    github.lose_reply = True
    await publisher.run(auth)
    assert check_row(store).check_run_id == 0
    # Another App may use the same name.
    github.checks[900] = {"id": 900, "app": {"id": 1}, "head_sha": NEW, "status": "queued"}
    retry_now(store)
    claim(store)
    await publisher.run(auth)
    assert check_row(store).check_run_id == 500
    assert github.checks[500]["status"] == "in_progress"
    assert github.checks[900]["status"] == "queued"


async def test_cleared_finding_updates_the_check(store, github, auth, publisher) -> None:
    job = start(store)
    finish(store, job, 2, blockers=1)
    now = time.time()
    with store._cursor() as cur:
        cur.execute(
            "INSERT INTO auto_review_dispositions (id, owner, repo, pr_number, head_sha, role, "
            "finding_key, review_id, status, gate_blockers, created_at, updated_at) "
            "VALUES ('d', ?, ?, ?, ?, 'gate', 'k', 900, 'open', 1, ?, ?)",
            (OWNER, REPO, PR, NEW, now, now),
        )
    await publisher.run(auth)
    assert github.shown() == ("completed", "failure")
    # Nothing else happens on this commit for days, then a decision settles it.
    age(store, 5 * 24 * 3600)
    assert store.resolve_finding(OWNER, REPO, PR, NEW, "k", "dec_1", "") == 1
    await publisher.run(auth)
    assert github.shown() == ("completed", "failure"), "its badge is not on GitHub yet"
    store.mark_comment_synced("d")
    await publisher.run(auth)
    assert github.shown() == ("completed", "success")


def rerun(store: AutoReviewStore) -> None:
    store.request_review(
        owner=OWNER,
        repo=REPO,
        pr_number=PR,
        head_sha=NEW,
        base_sha="c" * 40,
        installation_id=42,
        title="",
        delivery_key="again",
        role="gate",
        skill="",
    )


async def test_rerun_reopens_the_same_check(store, github, auth, publisher) -> None:
    post(store, 4)
    await publisher.run(auth)
    rerun(store)
    await publisher.run(auth)
    assert github.shown() == ("queued", None)
    assert len(github.checks) == 1


@pytest.mark.parametrize("refusal", ["unchanged", "422"])
async def test_refused_reopen_leaves_one_current_result(
    store, github, auth, publisher, caplog, refusal
) -> None:
    post(store, 2, blockers=1)
    await publisher.run(auth)
    if refusal == "422":
        github.fail = [httpx.Response(422)]
    else:
        github.keep_finished = True
    rerun(store)
    await publisher.run(auth)
    assert "GitHub would not change check 500" in caplog.text
    assert github.shown() == ("queued", None)
    finish(store, claim(store), 4)
    await publisher.run(auth)
    assert [run["conclusion"] for run in github.checks.values()] == ["neutral", "success"]


async def test_first_check_age_limit(store, github, auth, publisher, monkeypatch) -> None:
    limit = review_check.FIRST_CHECK_MAX_AGE_SECONDS
    post(store, 4)
    age(store, limit + 60)
    # Widen the search, so that only the limit itself can hold the check back.
    monkeypatch.setattr(review_check, "RECENT_SECONDS", 10 * limit)
    publisher._next_full = float("inf")
    publisher._publishing = True
    await publisher.run(auth)
    assert github.checks == {}
    age(store, limit - 60)
    await publisher.run(auth)
    assert github.shown() == ("completed", "success")


async def test_old_commit_with_new_activity_gets_its_check(store, github, auth, publisher) -> None:
    post(store, 4)
    age(store, 3 * review_check.FIRST_CHECK_MAX_AGE_SECONDS)
    await publisher.run(auth)
    assert github.checks == {}
    rerun(store)
    await publisher.run(auth)
    assert github.shown() == ("queued", None)


async def test_review_that_waited_past_the_limit_still_gets_a_check(
    store, github, auth, publisher
) -> None:
    push(store)
    age(store, 3 * review_check.FIRST_CHECK_MAX_AGE_SECONDS)
    await publisher.run(auth)
    assert github.shown() == ("queued", None)


async def test_shared_commit_shows_the_state_that_needs_attention(
    store, github, auth, publisher
) -> None:
    post(store, 4, sha=NEW)
    other = start(store, NEW, number=PR + 1)
    await publisher.run(auth)
    assert github.shown() == ("in_progress", None)
    finish(store, other, 2, blockers=1)
    await publisher.run(auth)
    assert github.shown() == ("completed", "failure")
    (only,) = github.checks.values()
    assert only["details_url"].endswith(f"/pull/{PR + 1}")


def test_attention_order() -> None:
    order = review_check.ATTENTION_ORDER
    statuses = [ReviewStatus(n, NEW, state, "", "") for n, state in enumerate(order)]
    for position in range(len(order)):
        assert review_check.most_urgent(reversed(statuses[position:])).state == order[position]
    assert review_check.most_urgent([ReviewStatus(1, NEW, "none", "", "")]) is None
    # A failure that waits for its next retry shows before a review that runs.
    failed = ReviewStatus(1, NEW, "retrying", "", "", retry_at="2026-01-02T00:00:00+00:00")
    running = ReviewStatus(2, NEW, "reviewing", "", "")
    assert review_check.most_urgent([running, failed]) is failed
    # Nothing runs a review that gave up again, so it shows before one that retries.
    gave_up = ReviewStatus(0, NEW, "skipped", "", "")
    assert review_check.most_urgent([running, failed, gave_up]) is gave_up


async def test_disabled_repository_gets_no_new_check_but_finishes_an_open_one(
    store, github, auth, publisher, monkeypatch
) -> None:
    job = start(store, NEW)
    await publisher.run(auth)
    monkeypatch.setattr(
        "mira.core.repository_control.repository_work_allowed", lambda *_a, **_k: False
    )
    push(store, OLD, number=PR + 1)
    store.mark_skipped(job.id, "repository_disabled", "off")
    await publisher.run(auth)
    assert github.shown(NEW) == ("completed", "action_required")
    assert len(github.checks) == 1


async def test_a_long_backlog_is_written_over_several_passes(
    store, github, auth, publisher, monkeypatch
) -> None:
    monkeypatch.setattr(review_check, "MAX_COMMITS_PER_PASS", 2)
    for number in range(1, 6):
        push(store, f"{number:040x}", number=number)
    age(store, 600)
    for _ in range(3):
        await publisher.run(auth)
    assert len(github.checks) == 5


@pytest.fixture
def executor(store, github, monkeypatch) -> AutoReviewExecutor:
    monkeypatch.setattr(runner, "POLL_SECONDS", 0.02)
    monkeypatch.setattr(review_check, "PASS_SECONDS", 0.0)
    made = AutoReviewExecutor(store, AsyncMock())
    made._checks = ReviewCheckPublisher(store, made.worker_id, github.client)

    async def execute(store, job, reader_factory, **_kwargs):
        finish(store, job, 4)

    monkeypatch.setattr(runner, "execute_request", execute)
    return made


async def until(check, seconds: float = 5.0) -> None:
    async with asyncio.timeout(seconds):
        while not check():
            await asyncio.sleep(0.01)


async def test_executor_publishes_and_releases_its_turn(
    store, github, auth, executor, monkeypatch
) -> None:
    monkeypatch.setattr(runner, "_app_auth", auth)
    push(store)
    await executor.start()
    try:
        await until(lambda: github.checks and github.shown() == ("completed", "success"))
    finally:
        await executor.stop()
    assert store.acquire_publication_lock(review_check.LOCK_KEY, "next", 60)


@pytest.mark.parametrize("trouble", ["hangs", "fails"])
async def test_github_trouble_never_holds_a_review(
    store, github, auth, executor, monkeypatch, trouble
) -> None:
    entered = asyncio.Event()

    async def token(_installation_id: int) -> str:
        entered.set()
        if trouble == "hangs":
            await asyncio.Event().wait()
        raise RuntimeError("GitHub is down")

    monkeypatch.setattr(
        runner,
        "_app_auth",
        SimpleNamespace(
            app_headers=auth.app_headers,
            forget_installation_token=auth.forget_installation_token,
            get_installation_token=token,
        ),
    )
    monkeypatch.setattr(executor, "_publish_resolutions", AsyncMock())
    first = push(store)
    await executor.start()
    try:
        await asyncio.wait_for(entered.wait(), 5)
        second = push(store, OLD, number=PR + 1)
        await until(lambda: store.get(second.id).state == "posted")
        assert store.get(first.id).state == "posted"
    finally:
        await asyncio.wait_for(executor.stop(), 5)


def test_a_full_pass_reads_each_pull_request_once_however_many_pushes_it_has(
    store, publisher, monkeypatch
) -> None:
    """Reading them again for every push held up decision searches on the same server."""
    shas = [f"{n:040x}" for n in range(1, 13)]
    for n, sha in enumerate(shas):
        post(store, 4, sha=sha, review_id=900 + n)
    reads: list[str] = []
    for name in ("status_rows", "status_findings"):
        read = getattr(store, name)
        monkeypatch.setattr(
            store,
            name,
            lambda *args, _name=name, _read=read, **kwargs: (
                reads.append(_name) or _read(*args, **kwargs)
            ),
        )

    due = publisher._due(0.0, True)

    assert sorted(commit.head_sha for commit, *_ in due) == shas
    assert {state for *_, state in due} == {"passed"}
    assert sorted(reads) == ["status_findings", "status_rows"]
