"""A release must not cut off, drop or duplicate automatic reviews."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Iterator
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from mira.auto_review import runner
from mira.auto_review.runner import AutoReviewExecutor
from mira.auto_review.store import AutoReviewStore
from tests.server_db import BACKENDS, app_database

HEAD = "a" * 40


@pytest.fixture(params=BACKENDS)
def store(tmp_path, monkeypatch, request) -> Iterator[AutoReviewStore]:
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    monkeypatch.setattr(runner, "POLL_SECONDS", 0.02)
    monkeypatch.setattr(runner, "RUNNER_BEAT_SECONDS", 0.05, raising=False)
    with app_database(request.param, "") as database:
        yield AutoReviewStore(database)


@pytest.fixture
def reviews(monkeypatch) -> SimpleNamespace:
    """Reviews that run until ``finish`` is set. ``started`` maps head to executor."""
    state = SimpleNamespace(started={}, finish=asyncio.Event())

    async def execute(store, job, reader_factory, **_kwargs):
        state.started[job.pr_number] = job.lease_owner
        await state.finish.wait()
        assert store.begin_post(job.id, lease_owner=job.lease_owner)
        store.mark_posted(job.id, "1", confidence=5, lease_owner=job.lease_owner)

    monkeypatch.setattr(runner, "execute_request", execute)
    return state


def push(store: AutoReviewStore, number: int):
    row, _ = store.enqueue(
        platform="github",
        owner="example",
        repo="project",
        pr_number=number,
        head_sha=HEAD,
        base_sha="c" * 40,
        installation_id=1,
    )
    return row


def executor(store: AutoReviewStore, release: str) -> AutoReviewExecutor:
    made = AutoReviewExecutor(store, AsyncMock())
    made.release = release
    return made


async def until(check, seconds: float = 5.0) -> None:
    async with asyncio.timeout(seconds):
        while not check():
            await asyncio.sleep(0.01)


def seen(store: AutoReviewStore, worker: str, **columns: float) -> None:
    with store._cursor() as cur:
        for name, value in columns.items():
            cur.execute(
                f"UPDATE auto_review_runners SET {name} = ? WHERE id = ?",  # noqa: S608
                (value, worker),
            )


async def test_replaced_executor_stops_claiming_and_finishes_its_review(store, reviews) -> None:
    old, new = executor(store, "v1"), executor(store, "v2")
    first = push(store, 1)
    await old.start()
    try:
        await until(lambda: 1 in reviews.started)
        await new.start()
        await asyncio.sleep(0.3)  # many polls of both
        for number in range(2, 8):
            push(store, number)
        old.wake()
        await until(lambda: len(reviews.started) == 7)
        assert {reviews.started[n] for n in range(2, 8)} == {new.worker_id}
        assert store.get(first.id).lease_owner == old.worker_id
        reviews.finish.set()
        await until(lambda: store.get(first.id).state == "posted")
        assert reviews.started[1] == old.worker_id

        # The newest stops, so the older one takes over.
        await new.stop()
        push(store, 9)
        await until(lambda: reviews.started.get(9) == old.worker_id)
    finally:
        await asyncio.gather(old.stop(), new.stop())


def test_older_executor_resumes_when_the_newest_goes_silent(store) -> None:
    old = store.register_runner("old", "v1")
    store.register_runner("new", "v2", old + 5)
    assert (store.runner_replaced("old"), store.runner_replaced("new")) == (True, False)
    seen(store, "new", seen_at=old - 120)
    assert store.runner_replaced("old") is False


def test_copies_of_one_release_all_claim(store) -> None:
    start = store.register_runner("a", "v1")
    store.register_runner("b", "v1", start + 5)
    assert not store.runner_replaced("a")
    assert not store.runner_replaced("b")


def test_equal_start_times_leave_exactly_one_release_claiming(store) -> None:
    start = store.register_runner("a", "v2")
    store.register_runner("b", "v1", start)
    assert (store.runner_replaced("a"), store.runner_replaced("b")) == (True, False)


def test_host_clocks_do_not_decide_which_release_is_newer(store, monkeypatch) -> None:
    before = time.time()
    monkeypatch.setattr(time, "time", lambda: before + 7200)
    old = store.register_runner("old", "v1")
    monkeypatch.setattr(time, "time", lambda: before - 7200)
    new = store.register_runner("new", "v2")
    assert abs(old - before) < 60
    assert new >= old
    if new == old:
        store.remove_runner("new")
        store.register_runner("new", "v2", old + 1)
    assert (store.runner_replaced("old"), store.runner_replaced("new")) == (True, False)
    # A later heartbeat keeps the start time.
    assert store.register_runner("old", "v1", old) == pytest.approx(old, abs=1e-3)
    # So does a row that was removed while its executor was frozen.
    store.remove_runner("old")
    assert store.register_runner("old", "v1", old) == pytest.approx(old, abs=1e-3)


async def test_three_releases_do_not_skip_a_review_or_move_it(store, reviews, caplog) -> None:
    caplog.set_level(logging.INFO, logger=runner.__name__)
    cut = push(store, 1)
    for release in ("v1", "v2", "v3", "v4"):
        reviews.started.clear()
        current = executor(store, release)
        await current.start()
        await until(lambda: 1 in reviews.started)
        await current.stop()
        row = store.get(cut.id)
        assert (row.state, row.error_code, row.interrupt_count) == ("queued", "", 0)
        assert row.created_at == cut.created_at
    lines = [r.getMessage() for r in caplog.records if "requeued at shutdown" in r.getMessage()]
    assert len(lines) == 4
    assert all(
        line.startswith(f"auto review requeued at shutdown request={cut.id} ran") for line in lines
    )
    push(store, 2)
    # Newest first, as before: the cut review kept its earlier place.
    order = [store.claim_next("w", lease_seconds=30, deadline_seconds=30).pr_number for _ in "ab"]
    assert order == [2, 1]


async def test_shutdown_while_posting_does_not_count(store, monkeypatch, caplog) -> None:
    caplog.set_level(logging.INFO, logger=runner.__name__)
    posting = asyncio.Event()

    async def execute(store, job, reader_factory, **_kwargs):
        assert store.begin_post(job.id, lease_owner=job.lease_owner)
        posting.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(runner, "execute_request", execute)
    row = push(store, 1)
    current = AutoReviewExecutor(store, AsyncMock())
    await current.start()
    await asyncio.wait_for(posting.wait(), 5)
    await current.stop()
    assert store.get(row.id).posted_review_id == "pending"
    assert store.interrupt_expired(now=time.time() + 3600) == 1
    after = store.get(row.id)
    assert (after.state, after.interrupt_count, after.verify_pending_post) == ("queued", 0, 1)
    assert "requeued at shutdown" not in caplog.text


async def test_stuck_cleanup_and_failed_row_delete_do_not_stop_the_requeue(
    store, monkeypatch
) -> None:
    running, release = asyncio.Event(), asyncio.Event()

    async def execute(store, job, reader_factory, **_kwargs):
        running.set()
        while not release.is_set():
            try:
                await release.wait()
            except asyncio.CancelledError:
                continue

    order = []

    def remove(worker):
        order.append(store.get(row.id).state)
        raise RuntimeError("database gone")

    monkeypatch.setattr(runner, "execute_request", execute)
    monkeypatch.setattr(runner, "STOP_CLEANUP_SECONDS", 0.1)
    monkeypatch.setattr(runner, "STOP_EXIT_SECONDS", 0.1)
    monkeypatch.setattr(store, "remove_runner", remove)
    row = push(store, 1)
    current = executor(store, "v1")
    await current.start()
    await asyncio.wait_for(running.wait(), 5)
    try:
        await asyncio.wait_for(current.stop(), 3)
        assert order == ["queued"]
        assert store.get(row.id).interrupt_count == 0
    finally:
        release.set()
        await asyncio.gather(*current._tasks, return_exceptions=True)


async def test_failed_heartbeat_does_not_end_the_claim_loop(store, reviews, monkeypatch) -> None:
    def fail(*_args):
        raise RuntimeError("database gone")

    monkeypatch.setattr(store, "register_runner", fail)
    current = executor(store, "v1")
    await current.start()
    try:
        for number in (1, 2):
            push(store, number)
            await until(lambda number=number: number in reviews.started)
    finally:
        await current.stop()


def test_shutdown_fits_the_time_the_platform_gives() -> None:
    from mira.cli import SHUTDOWN_CONNECTION_SECONDS

    waits = SHUTDOWN_CONNECTION_SECONDS + runner.STOP_CLEANUP_SECONDS + runner.STOP_EXIT_SECONDS
    assert waits <= 8  # Cloud Run kills the process 10 seconds after the signal.


async def test_open_dashboard_stream_does_not_block_the_review_shutdown(monkeypatch) -> None:
    import httpx
    import uvicorn
    from click.testing import CliRunner
    from fastapi import FastAPI

    from mira import cli
    from mira.dashboard.routers.core import router

    options = {}
    monkeypatch.setattr(uvicorn, "run", lambda app, **kwargs: options.update(kwargs))
    monkeypatch.setattr("mira.platforms.server.create_app", lambda **_kwargs: None)
    monkeypatch.setattr(cli, "SHUTDOWN_CONNECTION_SECONDS", 1, raising=False)
    result = await asyncio.to_thread(
        CliRunner().invoke,
        cli.main,
        ["serve", "--gitlab-token", "t", "--gitlab-webhook-secret", "s"],
    )
    assert options, result.output

    stopped = asyncio.Event()

    async def lifespan(_app):
        yield
        stopped.set()

    app = FastAPI(lifespan=contextlib.asynccontextmanager(lifespan))
    app.include_router(router)
    server = uvicorn.Server(uvicorn.Config(app, **{**options, "host": "127.0.0.1", "port": 0}))
    serving = asyncio.create_task(server.serve())
    try:
        await until(lambda: server.started)
        port = server.servers[0].sockets[0].getsockname()[1]
        async with (
            httpx.AsyncClient() as client,
            client.stream("GET", f"http://127.0.0.1:{port}/api/events") as stream,
        ):
            body = stream.aiter_bytes()  # Kept, or the connection closes itself.
            await anext(body)
            server.should_exit = True
            await asyncio.wait_for(stopped.wait(), 5)
    finally:
        server.force_exit = True
        await asyncio.wait_for(serving, 5)
