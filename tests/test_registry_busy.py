"""A write that another transaction holds up never holds up anybody else (HAI-16517).

One import can keep a transaction open for many minutes. These tests hold such a
transaction in a second connection, as another process would, and use the
registry the way a server does.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mira import poll_threads
from mira.registry import (
    Actor,
    agent_network,
    agent_stream,
    busy,
    install,
    observe_github,
    set_registry,
)
from mira.registry.agent_network import AgentNetwork
from mira.registry.busy import RegistryBusy
from mira.registry.db import RegistryDB
from mira.registry.mcp import handle_message
from mira.registry.provenance import ProvenanceStore, SourceRevision
from mira.registry.service import Registry
from tests import registry_policy as rp
from tests.server_db import SERVERS, fresh_database
from tests.test_decision_registry import claim

AGENT = Actor("agent", rp.READER_SUB, model="m")
SENDER = Actor("agent", "sender", model="m")
IMPORTER = Actor("agent", "importer", model="m")
# The lock every write took, alone, before writers shared one.
FORMER_OWNERSHIP_LOCK = 1282_5022
# Much shorter than any import here is held; much longer than a free answer takes.
PROMPT = 4.0
# No judge runs here, so a record's conflict check may still be open when it merges.
MERGED = {"merged", "merged_with_conflict"}


@pytest.fixture
def server(request, monkeypatch) -> Iterator[SimpleNamespace]:
    """A server's registry, and a second connection such as an import job has."""
    with fresh_database(request.param) as url, rp.policy():
        reg = Registry(RegistryDB(url=url))
        reg.db.limit_lock_waits(busy.LOCK_WAIT_SECONDS)
        job = Registry(RegistryDB(url=url, migrate_schema=False))
        set_registry(reg)
        net = agent_network.get_network()
        monkeypatch.setattr(net, "members", lambda: set())
        net.set_org_allows_all(True, by="admin")
        monkeypatch.setattr(agent_stream, "POLL_SECONDS", 0.05)
        monkeypatch.setattr(
            agent_stream, "verify_agent_stream_header", lambda sub: (Actor("agent", sub, "m"), {})
        )
        try:
            yield SimpleNamespace(url=url, kind=request.param, reg=reg, job=job, net=net)
        finally:
            set_registry(None)
            net.close_streams()
            net.close_renewals()
            job.db.close()
            reg.db.close()


postgres = pytest.mark.parametrize("server", SERVERS[:1], indirect=True)
servers = pytest.mark.parametrize("server", SERVERS, indirect=True)


@contextmanager
def _open_transaction(db: RegistryDB, write: Callable[[], Any]) -> Iterator[Callable[[], None]]:
    """``write``, in a transaction that stays open until the yielded call or the end."""
    held, release = threading.Event(), threading.Event()
    failed: list[Exception] = []

    def run() -> None:
        try:
            with db.transaction():
                write()
                held.set()
                release.wait(60)
        except Exception as exc:  # noqa: BLE001
            failed.append(exc)
            held.set()

    thread = threading.Thread(target=run)
    thread.start()

    def commit() -> None:
        release.set()
        thread.join(20)

    try:
        assert held.wait(20) and not failed, failed
        yield commit
    finally:
        commit()
        assert not failed, failed


def _background(fn: Callable[[], Any]) -> tuple[threading.Thread, dict]:
    outcome: dict = {}

    def run() -> None:
        try:
            outcome["value"] = fn()
        except Exception as exc:  # noqa: BLE001
            outcome["error"] = exc

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, outcome


async def _soon(fn: Callable[..., Any], *args: Any) -> Any:
    return await asyncio.wait_for(asyncio.to_thread(fn, *args), PROMPT)


async def _call(name: str, args: dict) -> dict:
    message = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": name, "arguments": args},
    }
    reply = await asyncio.wait_for(handle_message(message, AGENT, {}), PROMPT)
    assert reply is not None
    return reply["result"]


def _item(source_id: str, version: int = 1) -> dict:
    return {
        "source_id": source_id,
        "source_version": version,
        "kind": "decision",
        "title": f"Synthetic rule {source_id}",
        "body": f"version {version}",
    }


def _save(reg: Registry, source_id: str, version: int = 1) -> str:
    [result] = reg.import_items("synthetic", [_item(source_id, version)], IMPORTER)
    return result["outcome"]


def _import(reg: Registry) -> None:
    """What a transcript import writes first: its source, then its records."""
    ProvenanceStore(reg).record_revision(
        SourceRevision("synthetic", "transcript", "long", "a long synthetic transcript"),
        corpus=(rp.CORPUS, "1"),
    )
    _save(reg, "from-the-import")


class _Client:
    """The far side of an agent stream."""

    def __init__(self, sub: str, session: str, lease: str) -> None:
        self.headers = {
            "authorization": sub,
            agent_stream.SESSION_HEADER: session,
            agent_stream.LEASE_HEADER: lease,
        }
        self.frames: asyncio.Queue[dict] = asyncio.Queue()
        self.asks: asyncio.Queue[str] = asyncio.Queue()
        self.closed: dict = {}
        self.session = session

    async def accept(self) -> None: ...

    async def close(self, **reason: Any) -> None:
        self.closed = reason

    async def send_json(self, frame: dict) -> None:
        self.frames.put_nowait(frame)

    async def receive(self) -> dict:
        return {"type": "websocket.receive", "text": await self.asks.get()}

    async def next(self, kind: str) -> dict:
        async with asyncio.timeout(PROMPT):
            while True:
                frame = await self.frames.get()
                if frame["type"] == kind:
                    return frame


@contextmanager
def _stream(net: AgentNetwork, sub: str) -> Iterator[_Client]:
    row = net.register(Actor("agent", sub, "m"), {})
    client = _Client(sub, row["session_id"], row["lease"])
    task = asyncio.get_running_loop().create_task(agent_stream.agent_stream(client))  # type: ignore[arg-type]
    try:
        yield client
        assert not task.done(), client.closed
    finally:
        task.cancel()


def _message(net: AgentNetwork, session: str, body: str) -> None:
    net.send(SENDER, {"to": session, "body": body, "message_id": body})


# ── a long import ─────────────────────────────────────────────────────


@postgres
@pytest.mark.parametrize("release", ["this", "former"])
async def test_a_long_import_holds_up_nobody(server, release):
    """Also not an import that an older release started and this one finds running."""
    from mira.registry.workstations import Workstations

    def write() -> None:
        if release == "former":
            server.job.db.execute("SELECT pg_advisory_xact_lock(?)", (FORMER_OWNERSHIP_LOCK,))
        _import(server.job)

    work = {"kind": "work", "scope": "org", "title": "Build", "ticket": "ENG-1"}
    await server.reg.put_object(work, AGENT, access=rp.reader())
    boxes: Workstations = server.net.for_streams().workstations
    person = Actor("human", "o@example.com", owner="o@example.com")
    box = boxes.register(person, {"name": "bench"})
    opened = boxes.connect(person, box["workstation_id"], box["secret"])
    with _stream(server.net, "listener") as client:
        await client.next("ready")
        with _open_transaction(server.job.db, write):
            assert (await _soon(server.net.register, AGENT, {"task": "new"}))["epoch"] == 1
            await _soon(_message, server.net, client.session, "hello")
            assert (await client.next("message"))["message"]["body"] == "hello"
            seen = await _soon(boxes.checkin, box["workstation_id"], opened["connection_id"], {})
            assert seen["association"]
            assert (await _soon(_save, server.reg, "a-save")) == "created"
            assert not (await _call("get_context", {"ticket": "ENG-1"}))["isError"]


@postgres
@pytest.mark.parametrize("held", ["row", "unique_key", "record_lock"])
async def test_a_save_that_needs_what_an_import_holds_waits_alone(server, held):
    _save(server.reg, "shared")
    work = {"kind": "work", "scope": "org", "title": "Build", "ticket": "ENG-1"}
    await server.reg.put_object(work, AGENT, access=rp.reader())
    shared = server.reg.by_source("synthetic", "shared")["id"]

    def write() -> None:
        if held == "row":
            server.job.db.execute(
                "UPDATE registry_decisions SET rationale = 'imported' WHERE id = ?", (shared,)
            )
        elif held == "unique_key":
            _save(server.job, "new")
        else:
            server.job._lock_row(shared)

    needs = ("new", 1) if held == "unique_key" else ("shared", 2)
    with _open_transaction(server.job.db, write) as commit:
        saving, saved = _background(lambda: _save(server.reg, *needs))
        for turn in range(3):
            assert (await _soon(server.net.register, AGENT, {"task": str(turn)}))["epoch"] == 1
            assert not (await _call("get_context", {"ticket": "ENG-1"}))["isError"]
        assert saving.is_alive()
        commit()
        await asyncio.to_thread(saving.join, 10)
    # Another importer's row is this item already; otherwise the save landed on top.
    assert saved == {"value": "unchanged" if held == "unique_key" else "updated"}
    stored = server.reg.by_source("synthetic", needs[0])
    assert stored["source_version"] == needs[1]


@postgres
def test_two_writers_that_need_each_others_rows_both_finish(server):
    """The server gives way before the database has to end one of them."""
    ids = dict.fromkeys(("p", "q"))
    for name in ids:
        _save(server.reg, name)
        ids[name] = server.reg.by_source("synthetic", name)["id"]
    met = threading.Barrier(2, timeout=10)
    attempts = {"job": 0, "server": 0}

    def write(who: str, reg: Registry, column: str, *order: str) -> None:
        attempts[who] += 1
        with reg.db.transaction():
            for turn, name in enumerate(order):
                reg.db.execute(
                    f"UPDATE registry_decisions SET {column} = ? WHERE id = ?", (who, ids[name])
                )
                if turn == 0 and attempts[who] == 1:
                    met.wait()

    job, one = _background(lambda: write("job", server.job, "rationale", "p", "q"))
    ours, two = _background(
        lambda: busy.call(server.reg.db, write, "server", server.reg, "typed_by", "q", "p")
    )
    job.join(20)
    ours.join(20)
    assert one == {"value": None} and two == {"value": None}
    assert attempts["job"] == 1 and attempts["server"] > 1
    rows = server.reg.db.execute(
        "SELECT rationale, typed_by FROM registry_decisions WHERE source_system = 'synthetic'"
    )
    assert rows == [("job", "server")] * 2


@servers
def test_a_webhook_write_that_is_held_up_is_saved_later(server, monkeypatch):
    """GitHub sends the event once, so no time limit of a request applies to it."""
    monkeypatch.setattr(busy, "REQUEST_SECONDS", 0.2)
    seen: list[str] = []

    @busy.retried(0.2)
    def on_push(self: Any, repo: str, branch: str) -> list[str]:
        with self._object_lock("the-record"):
            seen.append(branch)
        return seen

    monkeypatch.setattr(Registry, "on_push", on_push)
    payload = {"ref": "refs/heads/topic", "repository": {"full_name": "example/app"}}
    with _open_transaction(server.job.db, lambda: server.job._lock_row("the-record")) as commit:
        event, outcome = _background(lambda: observe_github("push", payload, server.reg))
        time.sleep(2)
        assert event.is_alive() and seen == []
        commit()
        event.join(15)
    assert outcome == {"value": ["topic"]} and seen == ["topic"]


@servers
async def test_a_merge_held_up_halfway_still_reaches_every_ticket(server):
    """The records changed before the held one keep their tickets' follow-up."""

    async def put(branch: str, ticket: str) -> str:
        fields = claim(repo="example/app", branch=branch, ticket=ticket, title=f"{branch} {ticket}")
        return (await server.reg.put_object(fields, AGENT))["object"]["id"]

    for ticket in ("ABC-1", "ABC-2"):
        await put("topic", ticket)
    followers = {await put(f"later-{ticket}", ticket) for ticket in ("ABC-1", "ABC-2")}
    built = [obj["id"] for obj in server.reg._on_branch("example/app", "topic")]
    assert len(built) == 2
    payload = {
        "action": "closed",
        "repository": {"full_name": "example/app"},
        "pull_request": {
            "merged": True,
            "merged_at": "2099-01-01T00:00:00Z",
            "html_url": "https://github.com/example/app/pull/1",
            "merge_commit_sha": "a" * 40,
            "head": {"ref": "topic"},
        },
    }

    def write_last() -> None:
        # Not the record's own lock, which its writer asks for first.
        server.job.db.execute(
            "UPDATE registry_decisions SET updated_at = updated_at + 1 WHERE id = ?", (built[-1],)
        )

    with _open_transaction(server.job.db, write_last) as commit:
        event, outcome = _background(lambda: observe_github("pull_request", payload, server.reg))
        await asyncio.sleep(2)
        assert event.is_alive()
        assert server.reg.get(built[0])["realization"] in MERGED
        commit()
        await asyncio.to_thread(event.join, 15)
    assert set(outcome["value"]) == {*built, *followers}
    assert {server.reg.get(i)["realization"] for i in followers} <= MERGED


def _batch(*names: str) -> list[dict]:
    """Imported decisions, each linked to the first."""
    return [
        {
            "source_id": name,
            "source_version": 1,
            "kind": "decision",
            "title": f"Decision {name}",
            "body": f"Keep {name}.",
            "repo": "example/app",
            "links": [{"type": "derived_from", "target_source_id": names[0]}] if i else [],
        }
        for i, name in enumerate(names)
    ]


def _wait_at_most(monkeypatch, seconds: float) -> None:
    patience = busy.patience
    monkeypatch.setattr(busy, "patience", lambda _: patience(seconds))


@contextmanager
def _last_item_held(server, items: list[dict]) -> Iterator[Callable[[], None]]:
    """The last item is stored already, and an import holds its row."""
    [last] = server.reg.import_items("notes", [{**items[-1], "links": []}], IMPORTER)
    items[-1].update(source_version=2, title="A newer title")

    def hold() -> None:
        server.job.db.execute(
            "UPDATE registry_decisions SET updated_at = updated_at + 1 WHERE id = ?",
            (last["object_id"],),
        )

    with _open_transaction(server.job.db, hold) as commit:
        yield commit


@servers
def test_each_item_of_a_long_batch_can_wait_for_a_lock(server, monkeypatch):
    """The time that the earlier items took does not count against the last one."""
    items = _batch("a", "b", "c", "d")
    upsert, tries, left = server.reg._upsert_import, [], []
    with _last_item_held(server, items) as commit:

        def slow(source: str, item: dict, *args: Any) -> Any:
            if item is not items[-1]:
                time.sleep(0.7)
            else:
                left.append(busy._until.get() - time.monotonic())
                if tries:
                    commit()
                tries.append(1)
            return upsert(source, item, *args)

        monkeypatch.setattr(server.reg, "_upsert_import", slow)
        results = server.reg.import_items("notes", items, IMPORTER)
    assert len(tries) == 2
    assert left[0] > busy.REQUEST_SECONDS - 1  # the others took over two seconds
    assert [r["outcome"] for r in results] == ["created"] * 3 + ["updated"]
    assert {r["sync_status"] for r in results} == {"synced"}


@servers
def test_a_batch_that_gives_up_links_what_it_stored(server, monkeypatch):
    _wait_at_most(monkeypatch, 0.2)
    items = _batch("a", "b", "c")
    with _last_item_held(server, items), pytest.raises(RegistryBusy):
        server.reg.import_items("notes", items, IMPORTER)
    stored = server.reg.by_source("notes", "b", "decision")
    assert stored["sync_status"] == "synced"
    assert len(server.reg.relationships(stored["id"], direction="out")) == 1
    again = server.reg.import_items("notes", items, IMPORTER)
    assert [r["outcome"] for r in again] == ["unchanged", "unchanged", "updated"]


@servers
def test_a_request_gives_up_in_time_and_says_so(server):
    with _open_transaction(
        server.job.db,
        lambda: server.job.db.execute("SELECT pg_advisory_xact_lock(?)", (agent_network.LOCK_KEY,)),
    ):
        started = time.monotonic()
        with pytest.raises(RegistryBusy, match="Try again"):
            server.net.register(AGENT, {})
        assert time.monotonic() - started < agent_network.WRITE_SECONDS + PROMPT
    assert server.net.register(AGENT, {})["epoch"] == 1


def test_an_http_request_that_gave_up_is_told_when_to_come_back():
    app = FastAPI()
    install(app)

    @app.get("/busy")
    def give_up() -> None:
        raise RegistryBusy()

    reply = TestClient(app).get("/busy")
    assert (reply.status_code, reply.headers["Retry-After"]) == (503, "5")
    assert "Try again" in reply.json()["detail"]


@postgres
def test_a_refused_lock_does_not_count_as_a_lost_connection(server):
    from mira.db.postgres import is_lost_connection

    before = server.reg.db._conn
    with (
        _open_transaction(server.job.db, lambda: server.job._lock_row("x")),
        busy.patience(0),
        pytest.raises(RegistryBusy) as refused,
    ):
        server.reg.db.execute("SELECT pg_advisory_xact_lock(hashtext(?))", ("x",))
    assert server.reg.db._conn is before
    assert not is_lost_connection(refused.value.__cause__)


@servers
def test_the_limit_outlives_a_save_and_a_lost_connection(server):
    """A save sets its own limits, and a new connection starts with none."""
    from mira.registry.save_budget import SaveBudget

    db = server.reg.db
    with db.save_limits(SaveBudget()), db.transaction():
        db.execute("SELECT 1")
    db._discard()
    assert db.execute("SELECT 1") == [(1,)]
    with (
        _open_transaction(server.job.db, lambda: server.job._lock_row("x")),
        busy.patience(0),
        pytest.raises(RegistryBusy),
        server.reg._object_lock("x"),
    ):
        pytest.fail("the lock was held")


# ── opening the registry ──────────────────────────────────────────────


@postgres
def test_a_process_that_starts_during_an_import_holds_up_no_write(server):
    """Even ``CREATE INDEX IF NOT EXISTS`` waits for the import, and writers then wait for it."""

    def write() -> None:
        _save(server.job, "one")
        server.job.db.execute(
            "INSERT INTO registry_relationships (id, source_id, target_id, type) "
            "VALUES ('rel_import', 'a', 'b', 'relates')"
        )

    with _open_transaction(server.job.db, write):
        opening, opened = _background(lambda: RegistryDB(url=server.url).close())
        time.sleep(0.5)
        writing, written = _background(
            lambda: server.reg.db.execute_rowcount(
                "INSERT INTO registry_relationships (id, source_id, target_id, type) "
                "VALUES ('rel_other', 'c', 'd', 'relates')"
            )
        )
        writing.join(PROMPT)
        opening.join(PROMPT)
        assert (opened, written) == ({"value": None}, {"value": 1})


# ── open streams ──────────────────────────────────────────────────────


@servers
async def test_streams_answer_while_the_shared_connection_is_held(server):
    other = AgentNetwork(server.job.db, members=lambda: set())
    with _stream(server.net, "listener") as client:
        await client.next("ready")
        with _open_transaction(server.reg.db, lambda: None):
            await _soon(_message, other, client.session, "hello")
            assert (await client.next("message"))["message"]["body"] == "hello"


@servers
async def test_a_stream_outlives_polls_that_find_the_database_busy(server):
    with _stream(server.net, "listener") as client:
        await client.next("ready")
        await _soon(_message, server.net, client.session, "before")
        await client.next("message")
        with _open_transaction(
            server.job.db,
            lambda: server.job.db.execute(
                "SELECT pg_advisory_xact_lock(?)", (agent_network.LOCK_KEY,)
            ),
        ):
            await asyncio.sleep(1.5)
            client.asks.put_nowait('{"type": "ping"}')
            await client.next("pong")
            assert client.closed == {}
        await asyncio.to_thread(_message, server.net, client.session, "after")
        assert (await client.next("message"))["message"]["body"] == "after"


def _lock_table(db: RegistryDB, table: str) -> None:
    db.execute(f"LOCK TABLE {table} IN ACCESS EXCLUSIVE MODE")


@postgres
def test_a_workstation_poll_gives_up_at_once_after_its_cleanup(server):
    """Also when a later statement of the poll, not the clean-up, meets the held lock."""
    net = server.net.for_streams()
    boxes = net.workstations
    person = Actor("human", "o@example.com", owner="o@example.com")
    box = boxes.register(person, {"name": "bench"})
    opened = boxes.connect(person, box["workstation_id"], box["secret"])
    with _open_transaction(
        server.job.db, lambda: _lock_table(server.job.db, "registry_workstations")
    ):
        boxes.expire_stale()  # does not need the locked table
        started = time.monotonic()
        with pytest.raises(RegistryBusy):
            boxes.stream_poll(box["workstation_id"], opened["connection_id"], set())
        assert time.monotonic() - started < PROMPT
        # The other open streams do not queue for the same lock.
        started = time.monotonic()
        with pytest.raises(RegistryBusy):
            boxes.stream_poll(box["workstation_id"], opened["connection_id"], set())
        assert time.monotonic() - started < busy.LOCK_WAIT_SECONDS / 2


@postgres
async def test_an_agent_stream_gives_up_its_lease_check_at_once(server, monkeypatch):
    """The check between two messages of a batch meets a held lock."""
    monkeypatch.setattr(agent_stream, "POLL_SECONDS", 2.0)  # no other poll is due
    with _stream(server.net, "listener") as client, ExitStack() as held:
        _message(server.net, client.session, "one")
        _message(server.net, client.session, "two")
        send = client.send_json

        async def send_json(frame: dict) -> None:
            await send(frame)
            if frame["type"] == "message" and frame["message"]["body"] == "one":
                held.enter_context(
                    _open_transaction(
                        server.job.db,
                        lambda: _lock_table(server.job.db, "registry_agent_sessions"),
                    )
                )
                # A waiting client frame pauses the delivery.
                client.asks.put_nowait('{"type": "ping"}')
                await asyncio.sleep(0.05)

        monkeypatch.setattr(client, "send_json", send_json)
        assert (await client.next("message"))["message"]["body"] == "one"
        await client.next("pong")
        client.asks.put_nowait('{"type": "ping"}')
        await client.next("pong")
        assert client.frames.empty()
        held.close()
        assert (await client.next("message"))["message"]["body"] == "two"


async def test_slow_stream_polls_are_logged_with_counts_and_times_only(monkeypatch, caplog):
    monkeypatch.setattr(poll_threads, "SLOW_POLL_SECONDS", 0.2)
    monkeypatch.setattr(poll_threads, "SLOW_LOG_SECONDS", 0.3)
    monkeypatch.setattr(poll_threads, "_slow_polls", poll_threads._SlowPolls())
    stuck = threading.Event()
    with caplog.at_level(logging.WARNING, "mira.poll_threads"):
        await poll_threads.stream_poll(lambda session: None, "a-session")
        assert caplog.messages == []
        # Both threads are stuck and a third poll waits for one of them.
        polls = [
            asyncio.create_task(poll_threads.stream_poll(lambda s: stuck.wait(20), "a-session"))
            for _ in range(3)
        ]
        await asyncio.sleep(0.8)
        stuck.set()
        await asyncio.gather(*polls)
        logged = list(caplog.messages)
        await asyncio.sleep(0.5)
    # It repeats while they are stuck, though no new poll can start, and then stops.
    assert 2 <= len(logged) <= 3 and caplog.messages == logged
    assert logged[0].startswith("Stream polls are slow: 3 of 3 open polls")
    assert "a-session" not in "".join(logged)
