"""The seat worker's answer route keeps its database work off the event loop.

Store setup, the work read and the answer transaction each run whole in a
worker thread. A slow database, a held connection lock or a slow client must
not stall other requests, and a cancelled request must not leave a
transaction or lock behind.
"""

from __future__ import annotations

import asyncio
import gc
import threading
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from mira.auto_review.routes import router as auto_review_router
from mira.auto_review.runner import start_auto_review
from mira.auto_review.store import AutoReviewStore
from mira.dashboard.auth import AuthMiddleware
from mira.dashboard.db import AppDatabase
from tests.server_db import BACKENDS, app_database

TOKEN = "synthetic-seat-token"
OWNER = {"Authorization": f"Bearer {TOKEN}", "X-Kory-Source-Worker": "seat-a"}
ANSWER = {"text": '{"comments": []}', "actual_model": "example-model"}
# Loop stalls above this fail a test. Each blocked database step lasts far longer.
MAX_LAG = 0.15
BLOCK = 0.5


@pytest.fixture(params=BACKENDS)
def db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> Iterator[AppDatabase]:
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    monkeypatch.delenv("KORY_SOURCE_AUTO_REVIEW", raising=False)
    monkeypatch.setenv("KORY_SOURCE_AUTO_REVIEW_TOKEN", TOKEN)
    with app_database(request.param, "") as database:
        monkeypatch.setattr("mira.dashboard.api._app_db", database)
        yield database


def _api(database: AppDatabase) -> FastAPI:
    app = FastAPI()
    app.add_middleware(AuthMiddleware, db=database)
    app.include_router(auto_review_router)
    return app


def _connection_lock(database: AppDatabase) -> threading.Lock:
    """The lock every auto review transaction takes on this backend."""
    return database._sqlite_lock if database._backend == "sqlite" else database._pg_lock


def _claimed_work(store: AutoReviewStore, number: int = 7, held: tuple[str, ...] = ()) -> str:
    row, inserted = store.enqueue(
        platform="github",
        owner="example-org",
        repo="example-repo",
        pr_number=number,
        head_sha=f"{number:x}".rjust(40, "a"),
        base_sha="c" * 40,
        installation_id=1,
        title="synthetic",
        role="opinion",
    )
    assert inserted
    job = store.claim_next("runner", lease_seconds=60, deadline_seconds=60)
    assert job is not None and job.id == row.id
    work_id = store.create_work(job.id, prompt="review this", model="", timeout_seconds=1800)
    claimed = store.claim_work("seat-a", held)
    assert claimed is not None and claimed.id == work_id
    return work_id


@contextmanager
def _no_gc_pause() -> Iterator[None]:
    """Hold off automatic garbage collection while the block is timed.

    A full collection stops every thread. Late in the suite it can take longer
    than ``MAX_LAG``, which reads as a stalled loop when no route blocked it.
    """
    enabled = gc.isenabled()
    gc.disable()
    try:
        yield
    finally:
        if enabled:
            gc.enable()


@contextmanager
def _loop_lag() -> Iterator[list[float]]:
    """Record the longest gap between event loop ticks while the block runs."""
    worst = [0.0]
    stop = asyncio.Event()

    async def beat() -> None:
        last = time.monotonic()
        while not stop.is_set():
            await asyncio.sleep(0.01)
            now = time.monotonic()
            worst[0] = max(worst[0], now - last)
            last = now

    task = asyncio.get_running_loop().create_task(beat())
    try:
        with _no_gc_pause():
            yield worst
    finally:
        stop.set()
        task.cancel()


async def _wait_for(event: threading.Event, timeout: float = 5.0) -> None:
    assert await asyncio.to_thread(event.wait, timeout), "timed out waiting for a worker thread"


async def test_held_connection_lock_does_not_stall_the_loop(db: AppDatabase) -> None:
    """Store setup, the work read and the answer wait in a thread on a held lock."""
    work_id = _claimed_work(AutoReviewStore(db))
    lock = _connection_lock(db)
    async with AsyncClient(transport=ASGITransport(app=_api(db)), base_url="http://test") as client:
        assert lock.acquire(timeout=5)
        released = False
        try:
            with _loop_lag() as lag:
                answer = asyncio.create_task(
                    client.post(f"/api/auto-review/work/{work_id}", headers=OWNER, json=ANSWER)
                )
                await asyncio.sleep(BLOCK)
                assert not answer.done()
                # A request that needs no database still answers meanwhile.
                denied = await client.post(f"/api/auto-review/work/{work_id}", json=ANSWER)
                assert denied.status_code == 401
                assert not answer.done()
                lock.release()
                released = True
                response = await asyncio.wait_for(answer, 10)
            assert lag[0] < MAX_LAG, f"event loop stalled {lag[0]:.3f}s"
        finally:
            if not released:
                lock.release()
    assert response.status_code == 200
    assert response.json() == {"work_id": work_id, "state": "answered"}
    assert AutoReviewStore(db).get_work(work_id).state == "answered"


async def test_slow_database_runs_each_transaction_whole_in_one_thread(
    db: AppDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every cursor opens, commits and closes in one thread that is not the loop."""
    work_id = _claimed_work(AutoReviewStore(db))
    loop_thread = threading.get_ident()
    spans: list[tuple[int, int]] = []
    original = AutoReviewStore._cursor

    @contextmanager
    def slow_cursor(self: AutoReviewStore) -> Iterator[Any]:
        opened = threading.get_ident()
        with original(self) as cur:
            time.sleep(0.05)  # a slow connection on every statement batch
            yield cur
        spans.append((opened, threading.get_ident()))

    monkeypatch.setattr(AutoReviewStore, "_cursor", slow_cursor)
    async with AsyncClient(transport=ASGITransport(app=_api(db)), base_url="http://test") as client:
        with _loop_lag() as lag:
            answer = await client.post(
                f"/api/auto-review/work/{work_id}", headers=OWNER, json=ANSWER
            )
            closed = await client.post(
                f"/api/auto-review/work/{work_id}", headers=OWNER, json={"state": "closed"}
            )
            missing = await client.post(
                "/api/auto-review/work/aw_missing", headers=OWNER, json=ANSWER
            )
        assert lag[0] < MAX_LAG, f"event loop stalled {lag[0]:.3f}s"
    assert answer.status_code == 200
    assert closed.status_code == 409
    assert missing.status_code == 404
    # Store setup, the work read and the answer for each of three requests.
    assert len(spans) >= 8
    for opened, finished in spans:
        assert opened == finished
        assert opened != loop_thread


async def test_slow_client_body_holds_no_transaction(db: AppDatabase) -> None:
    """The body is read between transactions, so other answers proceed."""
    store = AutoReviewStore(db)
    slow_id = _claimed_work(store, number=7)
    fast_id = _claimed_work(store, number=8, held=(slow_id,))
    lock = _connection_lock(db)
    started = asyncio.Event()
    finish = asyncio.Event()

    async def trickle() -> AsyncIterator[bytes]:
        yield b'{"text": "{\\"comments\\": []}", '
        started.set()
        await finish.wait()
        yield b'"actual_model": "example-model"}'

    async with AsyncClient(transport=ASGITransport(app=_api(db)), base_url="http://test") as client:
        slow = asyncio.create_task(
            client.post(
                f"/api/auto-review/work/{slow_id}",
                headers={**OWNER, "Content-Type": "application/json"},
                content=trickle(),
            )
        )
        await asyncio.wait_for(started.wait(), 5)
        # No transaction is open while the slow body is still arriving.
        assert lock.acquire(blocking=False)
        lock.release()
        fast = await asyncio.wait_for(
            client.post(f"/api/auto-review/work/{fast_id}", headers=OWNER, json=ANSWER), 5
        )
        assert fast.status_code == 200
        assert not slow.done()
        assert store.get_work(slow_id).state == "pending"
        finish.set()
        response = await asyncio.wait_for(slow, 5)
    assert response.status_code == 200
    assert store.get_work(slow_id).state == "answered"


async def test_cancelled_answer_finishes_its_transaction_and_frees_the_lock(
    db: AppDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cancellation stops the wait; the thread still commits once and unlocks."""
    store = AutoReviewStore(db)
    work_id = _claimed_work(store)
    lock = _connection_lock(db)
    entered = threading.Event()
    finished = threading.Event()
    results: list[tuple[bool, int]] = []
    original = AutoReviewStore.answer_work

    def tracked(self: AutoReviewStore, *args: Any, **kwargs: Any) -> bool:
        entered.set()
        try:
            accepted = original(self, *args, **kwargs)
            results.append((accepted, threading.get_ident()))
            return accepted
        finally:
            finished.set()

    monkeypatch.setattr(AutoReviewStore, "answer_work", tracked)
    body_read = asyncio.Event()
    send_rest = asyncio.Event()

    async def gated() -> AsyncIterator[bytes]:
        yield b'{"text": "{\\"comments\\": []}", '
        body_read.set()
        await send_rest.wait()
        yield b'"actual_model": "example-model"}'

    async with AsyncClient(transport=ASGITransport(app=_api(db)), base_url="http://test") as client:
        answer = asyncio.create_task(
            client.post(
                f"/api/auto-review/work/{work_id}",
                headers={**OWNER, "Content-Type": "application/json"},
                content=gated(),
            )
        )
        await asyncio.wait_for(body_read.wait(), 5)
        assert lock.acquire(timeout=5)
        released = False
        try:
            send_rest.set()
            await _wait_for(entered)
            await asyncio.sleep(0.05)
            assert not finished.is_set()  # blocked on the held lock
            with _no_gc_pause():
                answer.cancel()
                cancelled_at = time.monotonic()
                with pytest.raises(asyncio.CancelledError):
                    await answer
                waited = time.monotonic() - cancelled_at
            assert waited < MAX_LAG
            assert not finished.is_set()
            lock.release()
            released = True
        finally:
            if not released:
                lock.release()
        await _wait_for(finished)
        # The thread that opened the transaction committed it and let go of the lock.
        assert results and results[0][0] is True
        assert results[0][1] != threading.get_ident()
        assert lock.acquire(timeout=1)
        lock.release()
        assert store.get_work(work_id).state == "answered"
        retry = await client.post(f"/api/auto-review/work/{work_id}", headers=OWNER, json=ANSWER)
    assert retry.status_code == 409
    assert len(results) == 2 and results[1][0] is False


async def test_startup_waits_for_a_held_lock_off_the_loop(db: AppDatabase) -> None:
    """Executor startup creates the tables in a worker thread."""
    lock = _connection_lock(db)
    assert lock.acquire(timeout=5)
    # A timer frees the lock even if startup wrongly blocks the loop.
    timer = threading.Timer(BLOCK, lock.release)
    timer.start()
    with _loop_lag() as lag:
        await asyncio.sleep(0.02)
        await start_auto_review(None)
        await asyncio.sleep(0.02)
    timer.join()
    assert lag[0] < MAX_LAG, f"event loop stalled {lag[0]:.3f}s"


@pytest.mark.parametrize("step", ["insert", "read"])
async def test_review_seat_cancellation_expires_work_off_loop(step):
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from mira.auto_review.runner import seat_transport

    entered, resume = threading.Event(), threading.Event()
    main = threading.get_ident()
    store = MagicMock()

    def wait(value):
        assert threading.get_ident() != main
        entered.set()
        assert resume.wait(5)
        return value

    store.create_work.return_value = "seat"
    store.get.return_value = SimpleNamespace(state="running")
    if step == "insert":
        store.create_work.side_effect = lambda *a, **kw: wait("seat")
    else:
        store.get_work.side_effect = lambda work_id: wait(None)

    task = asyncio.create_task(seat_transport(store, "request")({"body": {"prompt": "check"}}))
    try:
        await _wait_for(entered)
        task.cancel()
    finally:
        resume.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    store.expire_work.assert_called_once_with("seat")
