"""A decision save answers in time, or stores nothing (HAI-16454).

A save told "timed out" must never commit later, wherever it was waiting. A
stored save always answers with its id. A COMMIT whose result is unknown says so.
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import sqlite3
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager, suppress
from urllib.parse import urlsplit, urlunsplit

import pytest

from mira.db import mysql
from mira.db.postgres import pin_socket
from mira.registry import Actor, mcp, save_budget, set_registry
from mira.registry import db as registry_db
from mira.registry import service as registry_service
from mira.registry.agent_network import AgentNetwork
from mira.registry.db import RegistryDB
from mira.registry.save_budget import SaveBudget, SaveTimedOut
from mira.registry.service import Registry
from tests import registry_policy as rp
from tests.server_db import BACKENDS, SERVERS, fresh_database

AGENT = Actor("agent", rp.READER_SUB, model="m")
PERSON = Actor("human", "person@example.com")
TIMED_OUT = "The save timed out. Nothing was saved. Retry."
# ``bind_record`` takes this lock in every write (``ownership_transaction``).
OWNERSHIP_LOCK = 1282_5023


class Setup:
    def __init__(self, backend: str, reg: Registry, target: dict) -> None:
        self.backend, self.reg, self.target = backend, reg, target

    def rows(self) -> dict[str, int]:
        """The row count of every registry table, read on a separate connection."""
        with self.reg.db.reader(pooled=False) as reader:
            if self.backend == "sqlite":
                sql = "SELECT name FROM sqlite_master WHERE type = 'table'"
            else:
                schema = "'public'" if self.backend == "postgres" else "DATABASE()"
                sql = (
                    "SELECT table_name FROM information_schema.tables "
                    f"WHERE table_schema = {schema}"
                )
            names = sorted(r[0] for r in reader.execute(sql) if r[0].startswith("registry_"))
            return {n: reader.execute(f"SELECT COUNT(*) FROM {n}")[0][0] for n in names}

    def titles(self) -> list[str]:
        with self.reg.db.reader(pooled=False) as reader:
            return [r[0] for r in reader.execute("SELECT title FROM registry_decisions")]

    def settings(self) -> list[tuple]:
        db = self.reg.db
        if self.backend == "sqlite":
            return db.execute("PRAGMA busy_timeout")
        if self.backend == "postgres":
            return db.execute("SELECT current_setting('statement_timeout')")
        return db.execute(
            "SELECT @@innodb_lock_wait_timeout, @@lock_wait_timeout, @@max_execution_time"
        )


@pytest.fixture(scope="module")
def targets(tmp_path_factory) -> Iterator[Callable[[str], tuple[dict, list[str]]]]:
    """One migrated database per backend, and its tables that start out empty."""
    made: dict[str, tuple[dict, list[str]]] = {}
    with ExitStack() as stack:

        def target(backend: str) -> tuple[dict, list[str]]:
            if backend not in made:
                where = (
                    {"path": str(tmp_path_factory.mktemp("save") / "registry.db")}
                    if backend == "sqlite"
                    else {"url": stack.enter_context(fresh_database(backend))}
                )
                reg = Registry(RegistryDB(**where))
                counts = Setup(backend, reg, where).rows()
                reg.db.close()
                made[backend] = where, [name for name, count in counts.items() if not count]
            return made[backend]

        yield target


@pytest.fixture
def setup(request, targets) -> Iterator[Setup]:
    where, empty = targets(request.param)
    with ExitStack() as stack:
        reg = Registry(RegistryDB(**where))
        stack.callback(reg.db.close)
        with reg.db.transaction():
            for name in empty:
                reg.db.execute(f"DELETE FROM {name}")
        set_registry(reg)
        stack.callback(set_registry, None)
        stack.enter_context(rp.policy())
        yield Setup(request.param, reg, where)


every_backend = pytest.mark.parametrize("setup", BACKENDS, indirect=True)
servers = pytest.mark.parametrize("setup", SERVERS, indirect=True)


@pytest.fixture(autouse=True)
def written_lines() -> Iterator[None]:
    """No line of one test is left for the next."""
    yield
    assert save_budget.flush(5)


@pytest.fixture
def short_commit(monkeypatch) -> None:
    for module in (save_budget, registry_service, registry_db):
        monkeypatch.setattr(module, "COMMIT_SECONDS", 1.0)


@pytest.fixture
def short(monkeypatch) -> None:
    monkeypatch.setattr(save_budget, "RECORD_SECONDS", 0.6)
    for module in (save_budget, registry_service, registry_db):
        monkeypatch.setattr(module, "COMMIT_SECONDS", 1.0)


def _fields(title: str = "Use one queue", **extra) -> dict:
    return {
        "title": title,
        "session": "s1",
        "branch": "b",
        "repo": "acme/widgets",
        "concepts": ["queue"],
        "anchors": [{"repo": "acme/widgets", "path": "src/queue.py"}],
        **extra,
    }


async def _call(name: str, args: dict, actor: Actor = AGENT) -> dict:
    message = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": name, "arguments": args},
    }
    reply = await mcp.handle_message(message, actor, {})
    assert reply is not None
    return reply["result"]


async def _save(args: dict | None = None, actor: Actor = AGENT) -> dict:
    return await _call("put_decision", args or _fields(), actor)


def _text(result: dict) -> str:
    return result["content"][0]["text"]


def _lines(capsys) -> list[dict]:
    assert save_budget.flush(5)
    found = [
        line for line in capsys.readouterr().out.splitlines() if save_budget.SAVE_EVENT in line
    ]
    return [json.loads(line) for line in found]


@contextmanager
def _thread(target) -> Iterator[None]:
    """Run ``target(held, release)`` until the block ends."""
    held, release = threading.Event(), threading.Event()
    thread = threading.Thread(target=target, args=(held, release))
    thread.start()
    assert held.wait(10)
    try:
        yield
    finally:
        release.set()
        thread.join(10)
        assert not thread.is_alive()


def _settle() -> None:
    """Wait for every save worker to finish what it was doing."""
    pool = registry_service._decision_db_executor
    barrier = threading.Barrier(pool._max_workers + 1)
    for _ in range(pool._max_workers):
        pool.submit(barrier.wait, 15)
    barrier.wait(15)


def _lock_is_free(reg: Registry, seconds: float) -> bool:
    """Whether a save lets go of the shared connection within ``seconds``."""
    if not reg.db._lock.acquire(timeout=seconds):
        return False
    reg.db._lock.release()
    return True


async def _times_out(capsys) -> dict:
    began = time.monotonic()
    result = await _save()
    assert time.monotonic() - began < 3
    assert result["isError"] is True
    assert _text(result) == TIMED_OUT
    [line] = _lines(capsys)
    assert line["outcome"] == "timed_out"
    return line


# ── a save that timed out never commits ───────────────────────────────


@every_backend
async def test_a_save_still_in_the_queue_never_starts(setup, short, capsys):
    before = setup.rows()
    release = threading.Event()
    pool = registry_service._decision_db_executor
    busy = [pool.submit(release.wait, 20) for _ in range(pool._max_workers)]
    try:
        line = await _times_out(capsys)
    finally:
        release.set()
    assert all(f.result(10) for f in busy)
    _settle()
    assert setup.rows() == before
    assert line["queue_seconds"] >= 0.5
    assert line["connection_seconds"] is None


@every_backend
async def test_a_save_waiting_for_the_connection_stores_nothing(setup, short, capsys):
    before = setup.rows()
    network = AgentNetwork(setup.reg.db)

    def hold(held, release):
        # What other agent-network writes hold, on the connection saves share.
        with network._locked():
            held.set()
            release.wait(20)

    with _thread(hold):
        line = await _times_out(capsys)
        # The worker is free again although the connection is still held.
        _settle()
    assert setup.rows() == before
    assert line["connection_seconds"] >= 0.5


@every_backend
async def test_a_save_waiting_for_a_database_lock_stores_nothing(setup, short, capsys):
    before, normal = setup.rows(), setup.settings()

    def hold(held, release):
        if setup.backend == "sqlite":
            other = sqlite3.connect(setup.target["path"], isolation_level=None)
            other.execute("BEGIN IMMEDIATE")
            held.set()
            release.wait(20)
            other.execute("ROLLBACK")
            other.close()
            return
        from mira.db.postgres import connect

        other = connect(setup.target["url"])
        with other.transaction():
            other.execute("SELECT pg_advisory_xact_lock(%s)", (OWNERSHIP_LOCK,))
            held.set()
            release.wait(20)
        other.close()

    with _thread(hold):
        line = await _times_out(capsys)
        _settle()
        assert setup.settings() == normal
    assert setup.rows() == before
    assert line["db_lock_seconds"] >= 0.4


@every_backend
async def test_a_save_inside_its_transaction_is_rolled_back(setup, short, capsys, monkeypatch):
    before = setup.rows()
    written, release = threading.Event(), threading.Event()
    store = setup.reg._store_new

    def slow(*args):
        stored = store(*args)
        written.set()
        assert release.wait(20)
        return stored

    monkeypatch.setattr(setup.reg, "_store_new", slow)
    try:
        line = await _times_out(capsys)
        assert written.is_set()
    finally:
        release.set()
    _settle()
    assert setup.rows() == before
    assert line["writes_seconds"] >= 0.3
    assert line["commit_seconds"] is None


@every_backend
@pytest.mark.parametrize("quote", ["", "please use one queue for this"])
async def test_a_retry_after_a_timeout_stores_exactly_one_record(
    setup, short, capsys, monkeypatch, quote
):
    fields = _fields(quote=quote) if quote else _fields()
    release = threading.Event()
    store = setup.reg._store_new

    def slow(*args):
        stored = store(*args)
        release.wait(20)
        return stored

    monkeypatch.setattr(setup.reg, "_store_new", slow)
    try:
        assert _text(await _save(fields)) == TIMED_OUT
    finally:
        release.set()
    _settle()
    monkeypatch.undo()
    result = await _save(fields)
    assert result["isError"] is False
    assert "existing" not in result["structuredContent"]
    assert setup.titles() == ["Use one queue"]


# ── the switch before COMMIT ──────────────────────────────────────────


@every_backend
async def test_a_request_that_gives_up_first_wins(setup, short, monkeypatch):
    before = setup.rows()
    claim = SaveBudget.claim

    def late(self):
        time.sleep(1.0)
        claim(self)

    monkeypatch.setattr(SaveBudget, "claim", late)
    assert _text(await _save()) == TIMED_OUT
    _settle()
    assert setup.rows() == before


@every_backend
async def test_a_commit_claimed_in_time_is_a_success_after_the_deadline(setup, capsys, monkeypatch):
    # Only the time to reach the COMMIT is short. The COMMIT keeps its 5 seconds.
    monkeypatch.setattr(save_budget, "RECORD_SECONDS", 0.6)
    claim, late = SaveBudget.claim, []

    def then_slow(self):
        claim(self)
        time.sleep(0.9)
        late.append(time.monotonic() > self.deadline)

    monkeypatch.setattr(SaveBudget, "claim", then_slow)
    result = await _save()
    assert result["isError"] is False
    assert late == [True]
    assert setup.titles() == ["Use one queue"]
    [line] = _lines(capsys)
    assert line["outcome"] == "saved"
    assert line["commit_seconds"] >= 0.8


def test_only_one_side_ever_wins_the_switch():
    for _ in range(300):
        save, barrier, won = SaveBudget(), threading.Barrier(2), []

        def worker(save=save, barrier=barrier, won=won):
            barrier.wait()
            try:
                save.claim()
            except SaveTimedOut:
                return
            won.append("worker")

        def request(save=save, barrier=barrier, won=won):
            barrier.wait()
            if save.abandon():
                won.append("request")

        threads = [threading.Thread(target=t) for t in (worker, request)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert len(won) == 1


# ── a COMMIT whose result is unknown ──────────────────────────────────


class Proxy:
    """Forwards to a database server; once armed it interferes with the next request.

    It cannot read what passes: MySQL connections use TLS by default.
    """

    def __init__(self, url: str) -> None:
        parts = urlsplit(url)
        self.server = (parts.hostname, parts.port)
        self.listener = socket.create_server(("127.0.0.1", 0))
        port = self.listener.getsockname()[1]
        user = parts.netloc.rpartition("@")[0]
        self.url = urlunsplit(parts._replace(netloc=f"{user}@127.0.0.1:{port}"))
        self.mode = ""
        self.seen = 0
        self.silent = False
        self.sockets: list[socket.socket] = [self.listener]
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while True:
            try:
                client, _ = self.listener.accept()
            except OSError:
                return
            if self.silent:
                self.sockets.append(client)
                continue
            server = socket.create_connection(self.server)
            self.sockets += [client, server]
            state = {"mute": False}
            threading.Thread(
                target=self._pump, args=(client, server, state, True), daemon=True
            ).start()
            threading.Thread(
                target=self._pump, args=(server, client, state, False), daemon=True
            ).start()

    def _pump(self, source, target, state, from_client) -> None:
        try:
            while data := source.recv(65536):
                if from_client and self.mode:
                    mode, self.mode = self.mode, ""
                    self.seen += 1
                    if mode == "drop":
                        break
                    state["mute"] = True
                    if mode == "stall before the server":
                        continue
                elif state["mute"]:
                    continue
                target.sendall(data)
        except OSError:
            pass
        for sock in (source, target):
            with suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)

    def go_silent(self) -> None:
        """Drop every connection, and accept new ones without ever answering."""
        self.silent = True
        for sock in self.sockets[1:]:
            with suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)

    def close(self) -> None:
        for sock in self.sockets:
            sock.close()


@pytest.fixture
def proxied(setup) -> Iterator[tuple[Proxy, Registry]]:
    """The registry, on a connection that passes through a proxy."""
    proxy = Proxy(setup.target["url"])
    reg = Registry(RegistryDB(url=proxy.url))
    set_registry(reg)
    try:
        yield proxy, reg
    finally:
        set_registry(setup.reg)
        reg.db.close()
        proxy.close()


def _stall_commit(monkeypatch, proxy: Proxy) -> threading.Event:
    """The next save's COMMIT gets no answer. The event is set once it is claimed."""
    claim, claimed = SaveBudget.claim, threading.Event()

    def then_stall(self):
        monkeypatch.setattr(SaveBudget, "claim", claim)
        claim(self)
        proxy.mode = "stall before the server"
        claimed.set()

    monkeypatch.setattr(SaveBudget, "claim", then_stall)
    return claimed


@servers
async def test_a_stalled_commit_ends_its_own_limit_after_the_claim(
    setup, proxied, short_commit, capsys, monkeypatch
):
    proxy, _ = proxied
    _stall_commit(monkeypatch, proxy)
    began = time.monotonic()
    result = await _save()
    # Not the 15 seconds the save still had to reach its COMMIT.
    assert 0.9 < time.monotonic() - began < 5
    assert "Could not confirm this save" in _text(result)
    [line] = _lines(capsys)
    assert line["outcome"] == "unconfirmed"
    assert (await _save(_fields("Another decision")))["isError"] is False


@servers
async def test_a_caller_that_leaves_during_the_commit_does_not_keep_the_connection(
    setup, proxied, short_commit, monkeypatch
):
    proxy, reg = proxied
    claimed = _stall_commit(monkeypatch, proxy)
    task = asyncio.create_task(reg.put_object(_fields(), AGENT))
    assert await asyncio.to_thread(claimed.wait, 10)
    while not proxy.seen:
        await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    began = time.monotonic()
    assert (await _save(_fields("Another decision")))["isError"] is False
    assert time.monotonic() - began < 5
    assert setup.titles() == ["Another decision"]


@servers
@pytest.mark.parametrize("tool", ["put_decision", "put_work"])
async def test_a_server_that_accepts_and_says_nothing_does_not_keep_the_worker(
    setup, proxied, monkeypatch, tool
):
    proxy, reg = proxied
    work = {"ticket": "ABC-1", "title": "Build the queue", "repo": "acme/widgets"}
    # An existing work item is read outside a transaction.
    assert (await _call("put_work", work))["isError"] is False
    proxy.go_silent()
    with monkeypatch.context() as patch:
        patch.setattr(save_budget, "RECORD_SECONDS", 0.6)
        result = await _call(tool, work if tool == "put_work" else _fields())
    assert _text(result) == TIMED_OUT
    # The shortest time a reconnect gets is 2 seconds; the proxy stays silent.
    assert await asyncio.to_thread(_lock_is_free, reg, 6)
    proxy.silent = False
    assert (await _save(_fields("Another decision")))["isError"] is False


@pytest.mark.parametrize("setup", SERVERS[:1], indirect=True)
async def test_a_postgres_commit_has_its_own_limit(setup, monkeypatch):
    claim, seen = SaveBudget.claim, []

    def look(self):
        seen.extend(setup.reg.db._conn.execute("SHOW statement_timeout").fetchone())
        claim(self)

    monkeypatch.setattr(SaveBudget, "claim", look)
    assert (await _save())["isError"] is False
    assert seen == ["5s"]


@pytest.mark.parametrize("setup", SERVERS[1:], indirect=True)
async def test_mysql_session_settings_survive_a_save_and_a_lookup(setup):
    with setup.reg.db._conn.raw.cursor() as cur:
        cur.execute(
            "SET SESSION innodb_lock_wait_timeout = 41, SESSION lock_wait_timeout = 42, "
            "SESSION max_execution_time = 43000"
        )
    work = {"ticket": "ABC-1", "title": "Build the queue", "repo": "acme/widgets"}
    for name, args in (("put_decision", _fields()), ("put_work", work), ("put_work", work)):
        assert (await _call(name, args))["isError"] is False
        assert setup.settings() == [(41, 42, 43000)]


@pytest.fixture
def unanswering() -> Iterator[tuple[str, int]]:
    """An address that drops every connection attempt: its accept queue is full."""
    with ExitStack() as stack:
        server = stack.enter_context(socket.socket())
        server.bind(("127.0.0.1", 0))
        server.listen(0)
        for _ in range(4):
            client = stack.enter_context(socket.socket())
            client.setblocking(False)
            client.connect_ex(server.getsockname())
        yield server.getsockname()


def _resolve_to(monkeypatch, *addresses: tuple[str, int]) -> None:
    found = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", address) for address in addresses]
    monkeypatch.setattr(socket, "getaddrinfo", lambda *_, **__: found)


@pytest.mark.parametrize("setup", SERVERS[1:], indirect=True)
def test_a_mysql_address_that_never_answers_leaves_time_for_the_next(
    setup, unanswering, monkeypatch
):
    parts = urlsplit(setup.target["url"])
    _resolve_to(monkeypatch, unanswering, (parts.hostname, parts.port))
    began = time.monotonic()
    conn = mysql.connect(setup.target["url"], connect_timeout=4)
    try:
        assert 1.5 < time.monotonic() - began < 4
        assert conn.execute("SELECT 1").fetchone()[0] == 1
    finally:
        conn.close()


def test_mysql_addresses_that_never_answer_share_one_limit(unanswering, monkeypatch):
    pymysql = pytest.importorskip("pymysql")
    _resolve_to(monkeypatch, unanswering, unanswering, unanswering)
    began = time.monotonic()
    with pytest.raises(pymysql.err.OperationalError, match="Can't connect"):
        mysql.connect("mysql://root@db.example.com/registry", connect_timeout=1)
    assert 0.8 < time.monotonic() - began < 2


async def test_a_sqlite_commit_waits_for_a_reader_only_within_its_limit(tmp_path, short_commit):
    path = str(tmp_path / "registry.db")
    reg = Registry(RegistryDB(path=path))
    reg.db.execute("PRAGMA journal_mode=DELETE")
    normal = reg.db.execute("PRAGMA busy_timeout")
    set_registry(reg)
    reader = sqlite3.connect(path, isolation_level=None)
    try:
        reader.execute("BEGIN")
        reader.execute("SELECT COUNT(*) FROM registry_decisions").fetchone()
        began = time.monotonic()
        assert "Could not confirm this save" in _text(await _save())
        assert await asyncio.to_thread(_lock_is_free, reg, 5)
        assert time.monotonic() - began < 5
        assert reg.db.execute("PRAGMA busy_timeout") == normal
        reader.execute("ROLLBACK")
        assert reg.db.execute("SELECT COUNT(*) FROM registry_decisions") == [(0,)]
    finally:
        reader.close()
        set_registry(None)
        reg.db.close()


def test_a_cut_never_reaches_a_socket_that_reused_the_descriptor():
    class Connection:
        def __init__(self, sock: socket.socket) -> None:
            self.fileno = sock.fileno

    ours, server = socket.socketpair()
    save = SaveBudget()
    save.hold(pin_socket(Connection(ours)))
    number = ours.fileno()
    ours.close()
    other, peer = socket.socketpair()
    try:
        # Force the reuse the system could make at any moment.
        if other.fileno() != number:
            os.dup2(other.fileno(), number)
        save.cut()
        assert server.recv(1) == b""
        other.sendall(b"x")
        assert peer.recv(1) == b"x"
        assert save.release() is True
    finally:
        if other.fileno() != number:
            os.close(number)
        for sock in (other, peer, server):
            sock.close()


@servers
@pytest.mark.parametrize("quote", ["", "please use one queue for this"])
@pytest.mark.parametrize(
    ("mode", "stored"),
    [("stall after the server", True), ("stall before the server", False), ("drop", False)],
)
async def test_an_unknown_commit_says_so_and_frees_the_connection(
    setup, short_commit, capsys, monkeypatch, mode, stored, quote
):
    proxy = Proxy(setup.target["url"])
    reg = Registry(RegistryDB(url=proxy.url))
    set_registry(reg)
    fields = _fields(quote=quote) if quote else _fields()
    try:
        normal = Setup(setup.backend, reg, {}).settings()
        claim = SaveBudget.claim

        def then_interfere(self):
            claim(self)
            proxy.mode = mode  # The next bytes sent are the COMMIT.

        with monkeypatch.context() as patch:
            patch.setattr(SaveBudget, "claim", then_interfere)
            result = await _save(fields)
        assert proxy.seen == 1
        assert result["isError"] is True
        text = _text(result)
        [line] = _lines(capsys)
        assert line["outcome"] == "unconfirmed"

        # The text names the record and never advises a blind retry.
        found = text.split("Read ")[1].split(" ")[0]
        assert text == (
            f"Could not confirm this save. Read {found} first. If it is there, it is saved. "
            "If not, read it again in a minute before sending it again."
        )
        assert "Nothing was saved" not in text and "Retry" not in text

        # Another tool writes at once, on a new connection with normal settings.
        work = await _call(
            "put_work", {"ticket": "ABC-1", "title": "Other work", "repo": "acme/widgets"}
        )
        assert work["isError"] is False
        evidence_for = await _save(_fields("Another decision"))
        assert evidence_for["isError"] is False
        evidence = await _call(
            "put_evidence",
            {
                "decision_ids": [evidence_for["structuredContent"]["object"]["id"]],
                "result": "pass",
                "tested_revision": "abc",
                "method": "test",
            },
        )
        assert evidence["isError"] is False, evidence
        assert Setup(setup.backend, reg, {}).settings() == normal

        # Reading the id tells the truth.
        read = await _call("get_live_decisions", {"ids": [found]})
        assert (found in _text(read) and not read["isError"]) is stored
        assert setup.titles().count("Use one queue") == int(stored)

        if quote:
            again = await _save(fields)
            assert again["isError"] is False
            assert again["structuredContent"].get("existing", False) is stored
            if stored:
                assert again["structuredContent"]["object"]["id"] == found
            assert setup.titles().count("Use one queue") == 1
    finally:
        set_registry(setup.reg)
        reg.db.close()
        proxy.close()


# ── a stored save is always a success ─────────────────────────────────


@every_backend
async def test_a_slow_reply_after_the_commit_names_only_the_id(setup, capsys, monkeypatch):
    monkeypatch.setattr(mcp, "REPLY_SECONDS", 0.2)
    present = mcp._present

    def slow(payload, actor):
        time.sleep(0.6)
        return present(payload, actor)

    monkeypatch.setattr(mcp, "_present", slow)
    result = await _save(_fields("private wording here"), PERSON)
    assert result["isError"] is False
    body = result["structuredContent"]
    assert set(body) <= {"object", "conflict_check", "conflict_check_reason"}
    assert set(body["object"]) == {"id"}
    assert "private wording" not in json.dumps(result)
    assert setup.titles() == ["private wording here"]
    work = await _call(
        "put_work",
        {"ticket": "ABC-2", "title": "private wording here", "repo": "acme/widgets"},
        PERSON,
    )
    assert work["structuredContent"] == {"id": "abc-2"}
    [line] = _lines(capsys)
    assert (line["outcome"], line["reply_seconds"] >= 0.2) == ("saved", True)


@every_backend
@pytest.mark.parametrize("failure", ["_present", "check"])
async def test_a_failure_after_the_commit_is_still_a_success(setup, capsys, monkeypatch, failure):
    def fail(*args, **kwargs):
        raise RuntimeError("private wording here")

    if failure == "_present":
        monkeypatch.setattr(mcp, "_present", fail)
    else:
        monkeypatch.setattr(setup.reg, "_lexical_conflict_candidates", fail)
    result = await _save()
    assert result["isError"] is False
    assert result["structuredContent"]["object"]["id"].startswith("dec_")
    assert result["structuredContent"]["conflict_check"] in ("done", "pending")
    assert setup.titles() == ["Use one queue"]
    assert [line["outcome"] for line in _lines(capsys)] == ["saved"]


async def test_a_reply_over_the_size_limit_still_names_the_stored_record(tmp_path, monkeypatch):
    reg = Registry(RegistryDB(path=str(tmp_path / "registry.db")))
    set_registry(reg)
    monkeypatch.setenv("MIRA_MCP_MAX_RESPONSE_BYTES", "1500")
    try:
        result = await _save(_fields(body="long " * 1000))
    finally:
        set_registry(None)
        reg.db.close()
    assert result["isError"] is False
    assert set(result["structuredContent"]["object"]) == {"id"}


# ── normal saves, their limits and their line ─────────────────────────


@every_backend
async def test_normal_replies_and_connection_settings_are_unchanged(setup, capsys):
    normal = setup.settings()
    result = await _save()
    body = result["structuredContent"]
    assert set(body) == {"object", "conflict_check", "conflicts", "judgments", "ignored_fields"}
    stored = setup.reg.get(body["object"]["id"])
    assert set(stored) <= set(body["object"]) | {"typed_by"}
    assert body["object"]["title"] == "Use one queue"
    work = await _call(
        "put_work", {"ticket": "ABC-3", "title": "Build the queue", "repo": "acme/widgets"}
    )
    assert set(setup.reg.get("abc-3")) <= set(work["structuredContent"]) | {"typed_by"}
    again = await _call(
        "put_work", {"ticket": "ABC-3", "title": "Build the queue", "repo": "acme/widgets"}
    )
    assert again["structuredContent"]["existing"] is True
    assert setup.settings() == normal
    # One line per put_decision, none for other tools.
    assert len(_lines(capsys)) == 1


@every_backend
async def test_each_outcome_writes_one_line_without_wording(setup, capsys, monkeypatch):
    fields = _fields("Secret title", quote="secret words of mine", body="secret body")

    async def outcome(args) -> str:
        await _save(args)
        [line] = _lines(capsys)
        assert tuple(line) == save_budget.SAVE_FIELDS
        assert "secret" not in json.dumps(line).lower() and "dec_" not in json.dumps(line)
        numbers = [v for k, v in line.items() if k.endswith("_seconds") and v is not None]
        assert all(v >= 0 for v in numbers)
        steps = sum(line[f"{s}_seconds"] or 0 for s in save_budget.STEPS)
        assert steps <= line["total_seconds"] + 0.02
        return line["outcome"]

    assert await outcome(fields) == "saved"
    assert await outcome(fields) == "existing"
    assert await outcome({**fields, "title": ""}) == "refused"

    def broken(*args):
        raise RuntimeError("secret")

    monkeypatch.setattr(setup.reg, "_store_new", broken)
    with pytest.raises(RuntimeError):
        await _save(_fields("Secret two"))
    assert [line["outcome"] for line in _lines(capsys)] == ["error"]


async def test_a_blocked_stdout_delays_no_reply(tmp_path, monkeypatch):
    blocked, release, written = threading.Event(), threading.Event(), []

    class Pipe:
        def write(self, text):
            written.append(text)

        def flush(self):
            blocked.set()
            assert release.wait(20)

    reg = Registry(RegistryDB(path=str(tmp_path / "registry.db")))
    set_registry(reg)
    try:
        with monkeypatch.context() as patch:
            patch.setattr(sys, "stdout", Pipe())
            try:
                assert (await _save())["isError"] is False
                assert await asyncio.to_thread(blocked.wait, 10)
                assert (await _save(_fields("Another decision")))["isError"] is False
                assert (await _call("get_live_decisions", {}))["isError"] is False
                assert len(written) == 1
            finally:
                release.set()
                assert save_budget.flush(5)
        assert [json.loads(line)["outcome"] for line in written] == ["saved", "saved"]
    finally:
        set_registry(None)
        reg.db.close()


async def test_the_line_names_the_trace(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(save_budget.datadog, "correlation", lambda: {"dd.trace_id": "77"})
    save_budget.emit(SaveBudget())
    [line] = _lines(capsys)
    assert line["trace_id"] == "77"


@pytest.mark.parametrize(
    ("value", "written"),
    [(None, 1), ("", 1), ("on", 1), ("off", 0), ("0", 0), (" False ", 0), ("no", 0)],
)
def test_the_line_is_on_unless_the_switch_turns_it_off(capsys, monkeypatch, value, written):
    if value is None:
        monkeypatch.delenv(save_budget.LOG_SWITCH, raising=False)
    else:
        monkeypatch.setenv(save_budget.LOG_SWITCH, value)
    save_budget.emit(SaveBudget())
    assert len(_lines(capsys)) == written


def test_the_limits_leave_time_before_a_thirty_second_gateway():
    worst = (
        save_budget.RECORD_SECONDS
        + save_budget.COMMIT_SECONDS
        + max(registry_service._WRITE_CHECK_SECONDS, save_budget.READ_BACK_SECONDS)
        + save_budget.REPLY_SECONDS
    )
    assert worst <= 25


async def test_a_cancelled_caller_leaves_nothing_behind(tmp_path, monkeypatch):
    reg = Registry(RegistryDB(path=str(tmp_path / "registry.db")))
    release = threading.Event()
    store = reg._store_new

    def slow(*args):
        stored = store(*args)
        release.wait(20)
        return stored

    monkeypatch.setattr(reg, "_store_new", slow)
    task = asyncio.create_task(reg.put_object(_fields(), AGENT))
    await asyncio.sleep(0.2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    release.set()
    _settle()
    assert reg.db.execute("SELECT COUNT(*) FROM registry_decisions") == [(0,)]
    reg.db.close()


@every_backend
async def test_two_writes_of_one_filed_ticket_store_one_record(setup):
    issue = {
        "id": "uuid-HAI-1",
        "identifier": "HAI-1",
        "title": "Add the report",
        "description": "Send it.",
        "url": "https://linear.app/example/issue/HAI-1",
        "createdAt": "2026-12-01T00:00:00.123Z",
        "updatedAt": "2026-12-01T00:00:00.123Z",
        "team": {"id": "team-HAI", "key": "HAI"},
        "state": {"name": "Todo", "type": "unstarted"},
        "parent": {"id": "uuid-not-stored"},
    }
    answers = await asyncio.gather(*(_call("put_work", {"linear_issue": issue}) for _ in range(4)))
    assert not any(answer["isError"] for answer in answers), answers
    works = [answer["structuredContent"] for answer in answers]
    assert {work["id"] for work in works} == {"hai-1"}
    assert sorted(work.get("existing", False) for work in works) == [False, True, True, True]
    assert works[0]["sync_status"] == "pending_links"
    assert setup.rows()["registry_work"] == 1
