"""The review runner and sign-in keep their database work off the event loop.

A claim runs in a thread, which a cancellation cannot stop. So these tests also
cut a claim off at each point and check that its review is neither lost nor run
twice.
"""

from __future__ import annotations

import asyncio
import ssl
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from mira.auto_review import poster, runner
from mira.auto_review.runner import AutoReviewExecutor
from mira.auto_review.store import AutoReviewStore
from mira.dashboard.auth import SESSION_COOKIE, AuthMiddleware, create_auth_router
from mira.dashboard.db import AppDatabase
from mira.dashboard.iap_auth import ASSERTION_HEADER, IapSettings
from mira.models import PRInfo, ReviewResult
from mira.off_loop import finish
from mira.registry.required_decisions import reconcile_resolutions
from mira.review_api import snapshot as snapshot_module
from mira.review_api.snapshot import FrozenSnapshot, PullMeta, SnapshotReader
from tests.gc_pause import no_gc_pause
from tests.server_db import BACKENDS, app_database

HEAD, NEXT_HEAD, BASE = "a" * 40, "b" * 40, "c" * 40
DIFF = "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-old\n+new\n"
# Loop stalls above this fail a test. Each blocked database step lasts far longer.
MAX_LAG = 0.2
BLOCK = 0.6


@pytest.fixture(params=BACKENDS)
def db(tmp_path, monkeypatch, request) -> Iterator[AppDatabase]:
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("MIRA_GITHUB_COMMIT_STATUS", raising=False)
    monkeypatch.setattr(runner, "POLL_SECONDS", 0.02)
    with app_database(request.param, "") as database:
        monkeypatch.setattr("mira.dashboard.api._app_db", database)
        yield database


@pytest.fixture
def store(db: AppDatabase) -> AutoReviewStore:
    return AutoReviewStore(db)


@pytest.fixture
def runs(monkeypatch) -> list[tuple[str, str]]:
    """Every review that started, as (request, executor). Each one posts at once."""
    started: list[tuple[str, str]] = []

    async def execute(store, job, reader_factory, **_kwargs):
        started.append((job.id, job.lease_owner))
        assert await finish(store.begin_post, job.id, lease_owner=job.lease_owner)
        await finish(store.mark_posted, job.id, "1", confidence=5, lease_owner=job.lease_owner)

    monkeypatch.setattr(runner, "execute_request", execute)
    return started


def push(store: AutoReviewStore, head: str = HEAD):
    row, _ = store.enqueue(
        platform="github",
        owner="example",
        repo="project",
        pr_number=1,
        head_sha=head,
        base_sha=BASE,
        installation_id=1,
    )
    return row


def executor(store: AutoReviewStore) -> AutoReviewExecutor:
    return AutoReviewExecutor(store, AsyncMock())


async def until(check: Callable[[], Any], seconds: float = 5.0) -> None:
    async with asyncio.timeout(seconds):
        while not check():
            await asyncio.sleep(0.01)


@contextmanager
def loop_lag() -> Iterator[list[float]]:
    """Record the longest gap between event loop ticks while the block runs."""
    worst = [0.0]

    async def beat() -> None:
        last = time.monotonic()
        while True:
            await asyncio.sleep(0.01)
            now = time.monotonic()
            worst[0] = max(worst[0], now - last)
            last = now

    task = asyncio.get_running_loop().create_task(beat())
    try:
        with no_gc_pause():
            yield worst
    finally:
        task.cancel()


class Gate:
    """Wraps one store call so that it waits, before or after its real work."""

    def __init__(self, monkeypatch, target: Any, name: str, *, after: bool = False) -> None:
        self.entered, self.release = threading.Event(), threading.Event()
        original = getattr(target, name)

        def held(*args: Any, **kwargs: Any) -> Any:
            done = original(*args, **kwargs) if after else None
            self.entered.set()
            assert self.release.wait(10)
            return done if after else original(*args, **kwargs)

        monkeypatch.setattr(target, name, held)

    async def reached(self) -> None:
        assert await asyncio.to_thread(self.entered.wait, 5)


# ── the runner ──────────────────────────────────────────────────────────


@pytest.mark.parametrize("call", ["register_runner", "runner_replaced", "claim_next"])
async def test_slow_claim_step_at_startup_does_not_stall_the_loop(
    store, runs, monkeypatch, call
) -> None:
    original = getattr(store, call)

    def slow(*args: Any, **kwargs: Any) -> Any:
        time.sleep(BLOCK)
        return original(*args, **kwargs)

    monkeypatch.setattr(store, call, slow)
    row = push(store)
    current = executor(store)
    try:
        with loop_lag() as lag:
            await current.start()
            await until(lambda: runs)
    finally:
        await current.stop()
    assert lag[0] < MAX_LAG, f"event loop stalled {lag[0]:.3f}s in {call}"
    assert runs == [(row.id, current.worker_id)]


async def test_a_busy_shared_pool_does_not_delay_a_claim(store, runs, monkeypatch) -> None:
    # Everything else the loop does in the shared pool is stubbed out.
    current = executor(store)
    monkeypatch.setattr(current, "_log_queue", AsyncMock())
    monkeypatch.setattr(store, "interrupt_expired", lambda **_kwargs: 0)
    claimed = threading.Event()
    original = store.claim_next

    def claim(*args: Any, **kwargs: Any) -> Any:
        claimed.set()
        return original(*args, **kwargs)

    monkeypatch.setattr(store, "claim_next", claim)
    pool = ThreadPoolExecutor(max_workers=1)
    asyncio.get_running_loop().set_default_executor(pool)
    release = threading.Event()
    busy = asyncio.create_task(asyncio.to_thread(release.wait, 10))
    try:
        await asyncio.sleep(0.05)
        push(store)
        claiming = asyncio.create_task(current._next_job())
        assert (await asyncio.wait_for(claiming, 5)).pr_number == 1
        assert claimed.is_set() and not busy.done()
    finally:
        release.set()
        await busy


async def test_a_whole_review_never_reads_the_database_on_the_loop(db, store, monkeypatch) -> None:
    """Claim, review, post and records of one review, from server start to finish."""
    loop_thread = threading.get_ident()
    on_loop: list[str] = []
    watching = True

    def watched(cls: type, name: str) -> None:
        original = getattr(cls, name)

        def call(self: Any, *args: Any, **kwargs: Any) -> Any:
            if watching and threading.get_ident() == loop_thread:
                on_loop.append(name)
            return original(self, *args, **kwargs)

        monkeypatch.setattr(cls, name, call)

    watched(AutoReviewStore, "_cursor")
    for name in ("repository_control", "get_repo", "get_setting", "upsert_pr_review_progress"):
        watched(AppDatabase, name)
    meta = PullMeta(
        owner="example",
        repo="project",
        number=1,
        title="change",
        description="",
        state="open",
        head_sha=HEAD,
        head_ref="feature",
        head_repo="example/project",
        base_sha=BASE,
        base_ref="main",
        url="https://github.com/example/project/pull/1",
        author="author",
        changed_files=1,
    )
    frozen = FrozenSnapshot(meta=meta, merge_base_sha=BASE, diff_text=DIFF, changed_paths=["a.py"])
    github = SimpleNamespace(
        get_pull=AsyncMock(return_value=meta),
        freeze=AsyncMock(return_value=frozen),
        pull_commits=AsyncMock(return_value=[]),
        issue_comments=AsyncMock(return_value=[]),
    )

    class Provider:
        last_review_id = 0

        async def post_review(self, _pr_info: PRInfo, _rendered: object) -> list[int]:
            self.last_review_id = 77
            return []

        async def find_review_with_marker(self, _pr_info: PRInfo, _marker: str) -> None:
            return None

    async def review_snapshot(*_args: Any, **_kwargs: Any) -> ReviewResult:
        return ReviewResult(summary="fine", reviewed_paths=["a.py"], total_paths=["a.py"])

    engine = SimpleNamespace(review_snapshot=review_snapshot, llm=None)
    execute = runner.execute_request

    async def with_engine(*args: Any, **kwargs: Any) -> None:
        await execute(*args, **kwargs, engine_factory=lambda *_: engine)

    monkeypatch.setattr(runner, "execute_request", with_engine)
    monkeypatch.setattr(runner, "_posting_provider", lambda _req: Provider())
    monkeypatch.setattr(runner, "_app_auth", SimpleNamespace(get_installation_token=AsyncMock()))
    monkeypatch.setattr(runner, "SnapshotReader", lambda *_args: github)
    row = await asyncio.to_thread(push, store)
    current = AutoReviewExecutor(store, runner._reader_factory(runner._app_auth))
    # Their own requests to GitHub are not part of this test.
    current._checks.kick = lambda _auth: None  # type: ignore[method-assign]
    current._missed_pushes.kick = lambda: None  # type: ignore[method-assign]
    await current.start()
    try:
        async with asyncio.timeout(10):
            while (await asyncio.to_thread(store.get, row.id)).state != "posted" or current._tasks:
                await asyncio.sleep(0.01)
    finally:
        # Shutdown reads on the loop on purpose: no request is open by then.
        watching = False
        await current.stop()
    assert on_loop == []


async def test_resolution_sweep_reads_off_the_loop(store, monkeypatch) -> None:
    threads: list[int] = []
    for name in ("unpublished_resolutions", "dirty_publications"):

        def read(*_args: Any, **_kwargs: Any) -> list[Any]:
            threads.append(threading.get_ident())
            return []

        monkeypatch.setattr(store, name, read)
    assert await reconcile_resolutions(store, lambda _installation: None) == 0
    assert len(threads) == 2 and threading.get_ident() not in threads


# ── a claim that a shutdown cuts off ────────────────────────────────────


async def assert_runs_once_afterwards(store, row, runs) -> None:
    """The next release runs the head, once, and it was not counted as interrupted."""
    waiting = store.get(row.id)
    assert (waiting.state, waiting.lease_owner, waiting.interrupt_count) == ("queued", "", 0)
    assert runs == []
    following = executor(store)
    await following.start()
    try:
        await until(lambda: store.get(row.id).state == "posted")
        await asyncio.sleep(0.1)  # several more polls
    finally:
        await following.stop()
    assert runs == [(row.id, following.worker_id)]


@pytest.mark.parametrize("claimed", [False, True], ids=["before-commit", "after-commit"])
async def test_shutdown_during_a_claim_neither_loses_nor_repeats_it(
    store, runs, monkeypatch, claimed
) -> None:
    row = push(store)
    with monkeypatch.context() as patch:
        gate = Gate(patch, store, "claim_next", after=claimed)
        current = executor(store)
        await current.start()
        await gate.reached()
        assert store.get(row.id).state == ("running" if claimed else "queued")
        stopping = asyncio.create_task(current.stop())
        await asyncio.sleep(0.05)
        assert not stopping.done()  # it waits for the claim
        gate.release.set()
        await asyncio.wait_for(stopping, 5)
    assert not current._tasks
    await assert_runs_once_afterwards(store, row, runs)


async def test_cancel_between_the_claim_and_its_task_requeues_the_head(
    store, runs, monkeypatch
) -> None:
    """The claim has returned, but the loop is cancelled before it starts the review."""
    row = push(store)
    current = executor(store)
    claim = runner.poll_threads.review_claim
    cut = asyncio.Event()

    async def cancelled_on_return(fn: Callable[[], Any]) -> Any:
        job = await claim(fn)
        if job is not None:
            current._stopping = True
            current._loop_task.cancel()
            cut.set()
        return job

    with monkeypatch.context() as patch:
        patch.setattr(runner.poll_threads, "review_claim", cancelled_on_return)
        await current.start()
        await asyncio.wait_for(cut.wait(), 5)
        await current.stop()
    await assert_runs_once_afterwards(store, row, runs)


@pytest.mark.parametrize("claimed", [False, True], ids=["before-commit", "after-commit"])
async def test_a_stuck_claim_does_not_hold_up_shutdown_and_gives_its_head_back(
    store, runs, monkeypatch, claimed
) -> None:
    row = push(store)
    with monkeypatch.context() as patch:
        patch.setattr(runner, "STOP_CLAIM_SECONDS", 0.05)
        gate = Gate(patch, store, "claim_next", after=claimed)
        current = executor(store)
        await current.start()
        await gate.reached()
        try:
            await asyncio.wait_for(current.stop(), 3)
        finally:
            gate.release.set()
        assert await asyncio.wait_for(current._claiming, 5) is None or claimed
    after = store.get(row.id)
    assert (after.state, after.lease_owner) == ("queued", "")
    # Only a claim that lands after the shutdown gave up counts as one interruption.
    assert after.interrupt_count == (0 if claimed else 1)
    assert runs == []


def test_the_wait_for_a_claim_fits_the_time_the_platform_gives() -> None:
    from mira.cli import SHUTDOWN_CONNECTION_SECONDS

    waits = runner.STOP_CLAIM_SECONDS + runner.STOP_CLEANUP_SECONDS + runner.STOP_EXIT_SECONDS
    assert SHUTDOWN_CONNECTION_SECONDS + waits <= 8  # Cloud Run kills after 10 seconds.


async def test_a_claim_not_yet_started_is_skipped_once_shutdown_begins(store, monkeypatch) -> None:
    row = push(store)
    gate = Gate(monkeypatch, store, "runner_replaced")
    current = executor(store)
    await current.start()
    await gate.reached()
    stopping = asyncio.create_task(current.stop())
    await asyncio.sleep(0.05)
    gate.release.set()
    await asyncio.wait_for(stopping, 5)
    assert store.get(row.id).state == "queued"
    assert store.get(row.id).interrupt_count == 0


async def test_cancel_while_moving_to_a_newer_head_requeues_the_newer_head(
    store, monkeypatch
) -> None:
    """``advance`` moves the lease in a thread; the head it moved to must not be left running."""
    push(store)
    job = store.claim_next("worker", lease_seconds=60, deadline_seconds=60)
    newer = push(store, NEXT_HEAD)

    def snapshot(head: str) -> FrozenSnapshot:
        meta = PullMeta(
            *("example", "project", 1, "change", "", "open", head, "feature"),
            *("example/project", BASE, "main", "https://github.com/example/project/pull/1"),
            *("author", 1),
        )
        return FrozenSnapshot(meta, BASE, DIFF, ["a.py"])

    reader = SimpleNamespace(
        get_pull=AsyncMock(return_value=snapshot(NEXT_HEAD).meta),
        freeze=AsyncMock(return_value=snapshot(NEXT_HEAD)),
        incremental=AsyncMock(return_value=snapshot(NEXT_HEAD)),
        pull_commits=AsyncMock(return_value=[]),
        issue_comments=AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(runner, "capture", AsyncMock(return_value=snapshot(HEAD)))
    engine = SimpleNamespace(review_snapshot=AsyncMock(return_value=ReviewResult()), llm=None)
    execute = runner.execute_request

    async def with_engine(*args: Any, **kwargs: Any) -> None:
        await execute(*args, **kwargs, engine_factory=lambda *_: engine)

    monkeypatch.setattr(runner, "execute_request", with_engine)
    gate = Gate(monkeypatch, store, "advance", after=True)
    current = AutoReviewExecutor(store, AsyncMock(return_value=reader))
    current.worker_id = "worker"
    task = asyncio.create_task(current._run(job))
    await gate.reached()
    task.cancel()
    await asyncio.sleep(0.05)
    gate.release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 5)
    after = store.get(newer.id)
    assert (after.state, after.lease_owner) == ("queued", "")


@pytest.mark.parametrize(
    ("role", "cut"), [("opinion", "mark"), ("gate", "mark"), ("gate", "status")]
)
async def test_cancel_after_posting_still_records_the_required_findings_once(
    store, monkeypatch, role, cut
) -> None:
    """A posted head is never posted again, so no later run could record them."""
    row, _ = store.enqueue(
        platform="github",
        owner="example",
        repo="project",
        pr_number=1,
        head_sha=HEAD,
        base_sha=BASE,
        installation_id=1,
        role=role,
    )
    job = store.claim_next("worker", lease_seconds=60, deadline_seconds=60)
    recorded: list[str] = []
    monkeypatch.setattr(
        poster, "_record_required", lambda _store, existing, *_args: recorded.append(existing.id)
    )
    in_status = asyncio.Event()

    async def status(*_args: Any, **_kwargs: Any) -> None:
        assert recorded == []  # the first status comes before the record
        in_status.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(poster, "publish_gate_status", status)
    gate = Gate(monkeypatch, store, "mark_posted", after=True)
    github = SimpleNamespace(
        post_review=AsyncMock(return_value=[]),
        find_review_with_marker=AsyncMock(return_value=None),
        last_review_id=77,
    )
    pr_info = PRInfo(
        title="change",
        description="",
        base_branch="main",
        head_branch="feature",
        url="https://github.com/example/project/pull/1",
        number=1,
        owner="example",
        repo="project",
    )
    task = asyncio.create_task(
        poster.post_if_current(store, job.id, github, pr_info, ReviewResult(), HEAD)
    )
    await gate.reached()
    if cut == "status":
        gate.release.set()
        await asyncio.wait_for(in_status.wait(), 5)
    task.cancel()
    await asyncio.sleep(0.05)
    gate.release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 5)
    assert store.get(row.id).state == "posted"
    assert recorded == [row.id]


async def test_finish_waits_for_its_step_through_repeated_cancels() -> None:
    entered, release, done = threading.Event(), threading.Event(), threading.Event()

    def step() -> None:
        entered.set()
        assert release.wait(5)
        done.set()

    task = asyncio.create_task(finish(step))
    assert await asyncio.to_thread(entered.wait, 5)
    for _ in range(2):
        task.cancel()
        await asyncio.sleep(0.02)
        assert not task.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 5)
    assert done.is_set()


async def test_finish_passes_on_what_the_step_returns_or_raises() -> None:
    assert await finish(max, 1, 2) == 2
    with pytest.raises(ZeroDivisionError):
        await finish(divmod, 1, 0)


# ── sign-in ─────────────────────────────────────────────────────────────


def dashboard(db: AppDatabase) -> FastAPI:
    app = FastAPI()
    app.add_middleware(AuthMiddleware, db=db)
    app.include_router(create_auth_router(db))
    return app


@pytest.mark.parametrize("provider", ["password", "iap"])
async def test_slow_sign_in_read_does_not_hold_other_requests(db, monkeypatch, provider) -> None:
    monkeypatch.setenv("AUTH_PROVIDER", provider)
    cookies, headers = {}, {}
    if provider == "iap":
        monkeypatch.setenv("AUTH_IAP_AUDIENCE", "/projects/1/global/backendServices/1")
        monkeypatch.setattr("mira.dashboard.iap_auth.start_key_refresh", lambda: None)
        monkeypatch.setattr(
            IapSettings,
            "identity",
            lambda _self, _assertion, *, forwarded: ("1001", "owner@example.com", True),
        )
        headers[ASSERTION_HEADER] = "assertion"
        gate = Gate(monkeypatch, db, "iap_user")
    else:
        user = db.create_user("owner@example.com", "synthetic-password")
        cookies[SESSION_COOKIE] = db.create_session(user.id)
        gate = Gate(monkeypatch, db, "validate_session")
    # Frees the read even if it wrongly blocks the loop, so the test then fails, not hangs.
    timer = threading.Timer(BLOCK, gate.release.set)
    async with AsyncClient(
        transport=ASGITransport(app=dashboard(db)), base_url="http://test", cookies=cookies
    ) as client:
        timer.start()
        with loop_lag() as lag:
            await asyncio.sleep(0.02)
            signing_in = asyncio.create_task(client.get("/api/auth/me", headers=headers))
            await gate.reached()
            other = await client.get("/api/auth/config")
            assert other.status_code == 200
            assert not signing_in.done()
            response = await asyncio.wait_for(signing_in, 5)
    timer.join()
    assert lag[0] < MAX_LAG, f"event loop stalled {lag[0]:.3f}s"
    assert response.status_code == 200
    assert response.json()["username"] == "owner@example.com"


def test_parallel_first_sign_ins_of_one_account_all_succeed(db) -> None:
    """A page's first requests now sign in at the same time, in threads."""
    for account in range(15):
        together = threading.Barrier(6)

        def sign_in(account: int = account, together: threading.Barrier = together) -> Any:
            together.wait(5)
            return db.iap_user(str(account), f"user{account}@example.com", False)

        with ThreadPoolExecutor(6) as pool:
            users = [f.result(10) for f in [pool.submit(sign_in) for _ in range(6)]]
        assert len({user.id for user in users}) == 1


# ── GitHub reads ────────────────────────────────────────────────────────


async def test_github_reads_load_the_certificates_once_and_off_the_loop(monkeypatch) -> None:
    threads: list[int] = []
    create = httpx.create_ssl_context

    def recorded(*args: Any, **kwargs: Any) -> ssl.SSLContext:
        threads.append(threading.get_ident())
        return create(*args, **kwargs)

    monkeypatch.setattr(httpx, "create_ssl_context", recorded)
    monkeypatch.setattr("httpx._transports.default.create_ssl_context", recorded)
    snapshot_module._tls_context.cache_clear()
    reader = SnapshotReader("example", "project", AsyncMock(return_value="synthetic"))
    try:
        for _ in range(3):
            async with await reader._client() as client:
                pool = client._transport._pool
                assert pool._ssl_context is snapshot_module._tls_context()
    finally:
        snapshot_module._tls_context.cache_clear()
    # httpx passes the shared context through its own function, which does no loading.
    assert threads[0] != threading.get_ident()
    context = create()
    assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname
