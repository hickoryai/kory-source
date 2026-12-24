"""Polling loops never take the threads that requests share (HAI-16463).

Open streams and review calls that wait for a seat poll the database for as long
as they wait. While one connection is held, their polls queue for it. A read on
another connection must still find a thread.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from collections.abc import AsyncIterator, Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, contextmanager
from typing import Any

import pytest

from mira.auto_review import runner
from mira.auto_review.store import AutoReviewStore
from mira.registry import Actor, agent_network, agent_stream, mcp_limits, set_registry
from mira.registry.db import RegistryDB
from mira.registry.mcp import handle_message
from mira.registry.service import Registry
from tests import registry_policy as rp
from tests.server_db import BACKENDS, app_database, fresh_database

AGENT = Actor("agent", rp.READER_SUB, model="m")
SHARED_THREADS = 8
STREAMS = 90
SEAT_CALLS = 100


@pytest.fixture(params=BACKENDS)
def reg(request, tmp_path, monkeypatch) -> Iterator[Registry]:
    monkeypatch.setattr(mcp_limits, "heavy_slots", mcp_limits.HeavySlots())

    @contextmanager
    def database():
        if request.param == "sqlite":
            yield RegistryDB(path=str(tmp_path / "registry.db"))
        else:
            with fresh_database(request.param) as url:
                yield RegistryDB(url=url)

    with database() as db, rp.policy():
        registry = Registry(db)
        set_registry(registry)
        try:
            yield registry
        finally:
            set_registry(None)
            db.close()


@pytest.fixture(params=BACKENDS)
def app_db(request, tmp_path) -> Iterator[Any]:
    with app_database(request.param, str(tmp_path / "app.db")) as db:
        yield db


async def _call(name: str, args: dict) -> dict:
    message = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": name, "arguments": args},
    }
    reply = await handle_message(message, AGENT, {})
    assert reply is not None
    return reply["result"]


async def _work(reg: Registry, ticket: str, body: str = "") -> str:
    fields = {"kind": "work", "scope": "org", "title": "Build", "body": body, "ticket": ticket}
    return (await reg.put_object(fields, AGENT, access=rp.reader()))["object"]["id"]


@contextmanager
def _held(lock: Any) -> Iterator[None]:
    """Another thread holds ``lock`` while the block runs."""
    taken, release = threading.Event(), threading.Event()

    def hold() -> None:
        with lock:
            taken.set()
            release.wait(30)

    thread = threading.Thread(target=hold)
    thread.start()
    try:
        assert taken.wait(10)
        yield
    finally:
        release.set()
        thread.join()


class _Socket:
    """An accepted agent stream whose client stays silent."""

    def __init__(self, sub: str, session: str, lease: str) -> None:
        self.headers = {
            "authorization": sub,
            agent_stream.SESSION_HEADER: session,
            agent_stream.LEASE_HEADER: lease,
        }
        self.ready = asyncio.Event()

    async def accept(self) -> None: ...

    async def close(self, **_: Any) -> None: ...

    async def send_json(self, frame: dict) -> None:
        if frame["type"] == "ready":
            self.ready.set()

    async def receive(self) -> dict:
        await asyncio.Event().wait()
        raise AssertionError


def _agent(sub: str) -> Actor:
    return Actor("agent", sub, model="m")


@asynccontextmanager
async def _open_streams(monkeypatch, count: int) -> AsyncIterator[None]:
    """``count`` open agent streams, served by the real handler."""
    monkeypatch.setattr(agent_stream, "verify_agent_stream_header", lambda sub: (_agent(sub), {}))
    net = agent_network.get_network()
    sockets = []
    for number in range(count):
        row = net.register(_agent(f"stream-{number}"), {})
        sockets.append(_Socket(f"stream-{number}", row["session_id"], row["lease"]))
    async with _running(agent_stream.agent_stream(ws) for ws in sockets):
        for ws in sockets:
            await asyncio.wait_for(ws.ready.wait(), 20)
        yield


@asynccontextmanager
async def _waiting_seat_calls(db: Any, count: int) -> AsyncIterator[None]:
    """``count`` calls of one running review that no seat has answered yet."""
    store = AutoReviewStore(db)
    store.enqueue(
        platform="github",
        owner="example-org",
        repo="example-repo",
        pr_number=7,
        head_sha="a" * 40,
        base_sha="c" * 40,
        installation_id=1,
        title="synthetic",
        role="opinion",
    )
    job = store.claim_next("runner", lease_seconds=600, deadline_seconds=600)
    transport = runner.seat_transport(store, job.id)
    async with _running(transport({"body": {"prompt": f"p{i}"}}) for i in range(count)):
        async with asyncio.timeout(20):
            while store.queue_snapshot(time.time()).waiting_calls < count:
                await asyncio.sleep(0.02)
        yield


@asynccontextmanager
async def _running(loops: Iterable[Any]) -> AsyncIterator[None]:
    tasks = [asyncio.create_task(loop) for loop in loops]
    try:
        yield
        assert not any(task.done() for task in tasks)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.fixture
def shared_pool() -> Iterator[ThreadPoolExecutor]:
    """The loop's default pool, at the size a small server has."""
    pool = ThreadPoolExecutor(SHARED_THREADS)
    yield pool
    pool.shutdown(wait=False)


async def test_a_read_finds_a_thread_while_stream_polls_wait(reg, shared_pool, monkeypatch):
    asyncio.get_running_loop().set_default_executor(shared_pool)
    monkeypatch.setattr(agent_stream, "POLL_SECONDS", 0.05)
    await _work(reg, "ENG-1")
    async with _open_streams(monkeypatch, SHARED_THREADS * 2):
        with _held(reg.db._lock):
            await asyncio.sleep(0.3)  # every stream is now due for a poll
            read = await asyncio.wait_for(_call("get_context", {"ticket": "ENG-1"}), 5)
    assert not read["isError"]


async def test_a_read_finds_a_thread_while_review_calls_wait(reg, app_db, shared_pool, monkeypatch):
    asyncio.get_running_loop().set_default_executor(shared_pool)
    monkeypatch.setattr(runner, "WORK_POLL_SECONDS", 0.05)
    await _work(reg, "ENG-1")
    async with _waiting_seat_calls(app_db, SHARED_THREADS * 2):
        lock = app_db._sqlite_lock if app_db._backend == "sqlite" else app_db._pg_lock
        with _held(lock):
            await asyncio.sleep(0.3)
            read = await asyncio.wait_for(_call("get_context", {"ticket": "ENG-1"}), 5)
    assert not read["isError"]


async def test_a_large_ticket_read_is_quick_beside_a_busy_server(
    tmp_path, shared_pool, monkeypatch
):
    """50 KB, 90 streams and 100 waiting calls, on a database that needs 10 ms a statement."""
    asyncio.get_running_loop().set_default_executor(shared_pool)
    with (
        app_database("sqlite", str(tmp_path / "app.db")) as app_db,
        rp.policy(),
    ):
        reg = Registry(RegistryDB(path=str(tmp_path / "registry.db")))
        set_registry(reg)
        try:
            await _work(reg, "ENG-1", body="synthetic words " * 1600)
            quiet = await _call("get_context", {"ticket": "ENG-1", "detail": "full"})
            async with (
                _open_streams(monkeypatch, STREAMS),
                _waiting_seat_calls(app_db, SEAT_CALLS),
            ):
                _slow_statements(monkeypatch, 0.01)
                await asyncio.sleep(1.5)  # one round of polls
                started = time.monotonic()
                read = await _call("get_context", {"ticket": "ENG-1", "detail": "full"})
                seconds = time.monotonic() - started
        finally:
            set_registry(None)
            reg.db.close()
    assert len(json.dumps(read)) > 50_000
    assert read == quiet
    assert seconds < 3.0


def _slow_statements(monkeypatch, seconds: float) -> None:
    run, get_work = RegistryDB._run_locked, AutoReviewStore.get_work

    def slow_run(self, sql, params):
        with self._locked():
            time.sleep(seconds)
            return run(self, sql, params)

    def slow_get(self, work_id):
        time.sleep(seconds)
        return get_work(self, work_id)

    locked = agent_network.AgentNetwork._locked

    @contextmanager
    def slow_locked(self):
        with locked(self):
            time.sleep(3 * seconds)  # a server's BEGIN, advisory lock and COMMIT
            yield

    monkeypatch.setattr(agent_network.AgentNetwork, "_locked", slow_locked)
    monkeypatch.setattr(RegistryDB, "_run_locked", slow_run)
    monkeypatch.setattr(AutoReviewStore, "get_work", slow_get)
