"""An abandoned transaction cannot keep its locks, and a stuck save names its holder."""

from __future__ import annotations

import asyncio
import importlib
import json
import logging
import threading
import time
from collections.abc import Callable, Iterator
from types import SimpleNamespace

import httpx
import pytest

from mira.db import postgres
from mira.registry import Actor, blockers, save_budget
from mira.registry import linear as lin
from mira.registry.db import RegistryDB
from mira.registry.model import SourceWriteFailed
from mira.registry.repository_scope import _OWNERSHIP_LOCK
from mira.registry.save_budget import SaveTimedOut
from mira.registry.service import Registry
from tests import registry_policy as rp
from tests.server_db import fresh_database
from tests.test_decision_registry import claim
from tests.test_work_edit_and_speed import CTX, PERSON, linear_work

AGENT = Actor("agent", rp.READER_SUB, model="m")


@pytest.fixture
def server(monkeypatch) -> Iterator[SimpleNamespace]:
    """A Postgres registry whose sessions may sit idle in a transaction for 2 s."""
    monkeypatch.setattr(postgres, "IDLE_IN_TRANSACTION_SECONDS", 2)
    with fresh_database("postgres") as url, rp.policy():
        reg = Registry(RegistryDB(url=url))
        try:
            yield SimpleNamespace(url=url, reg=reg)
        finally:
            reg.db.close()


def _save(reg: Registry, title: str) -> dict:
    return asyncio.run(reg.put_object(claim(title=title), AGENT))["object"]


def _wait_for_lines() -> None:
    for thread in threading.enumerate():
        if thread.name == "save-blockers":
            thread.join(10)


def _lines(caplog) -> list[str]:
    _wait_for_lines()
    return [r.getMessage() for r in caplog.records if r.name == blockers.logger.name]


def _pid(conn) -> int:
    return conn.info.backend_pid


def test_every_app_connection_limits_idle_transactions() -> None:
    with fresh_database("postgres") as url:
        for opened in (postgres.connect(url), postgres.connect(url, connect_timeout=5)):
            with opened as conn:
                [limit] = conn.execute("SHOW idle_in_transaction_session_timeout").fetchone()
                assert limit == "1min"


def test_an_abandoned_lock_is_freed_and_the_next_save_is_stored(server, monkeypatch, caplog):
    monkeypatch.setattr(save_budget, "RECORD_SECONDS", 0.5)
    holder = postgres.connect(server.url)
    holder.execute("BEGIN")
    holder.execute("SELECT pg_advisory_xact_lock(%s)", (_OWNERSHIP_LOCK,))
    abandoned = time.monotonic()

    with caplog.at_level(logging.WARNING), pytest.raises(SaveTimedOut):
        _save(server.reg, "private title")
    [line] = _lines(caplog)
    assert f"session={_pid(holder)} " in line
    assert "state=idle in transaction" in line
    assert "private" not in line and str(_OWNERSHIP_LOCK) not in line

    time.sleep(max(0.0, abandoned + 3 - time.monotonic()))
    monkeypatch.setattr(save_budget, "RECORD_SECONDS", 15.0)
    saved = _save(server.reg, "next")
    assert server.reg.get(saved["id"])["title"] == "next"
    holder.close()


def test_a_save_waiting_for_the_shared_connection_names_who_blocks_it(server, monkeypatch, caplog):
    monkeypatch.setattr(save_budget, "RECORD_SECONDS", 0.5)
    holder = postgres.connect(server.url)
    holder.execute("BEGIN")
    holder.execute("LOCK TABLE registry_comments IN ACCESS EXCLUSIVE MODE")
    writer = threading.Thread(target=server.reg.db.execute, args=("DELETE FROM registry_comments",))
    writer.start()
    try:
        time.sleep(0.3)
        with caplog.at_level(logging.WARNING), pytest.raises(SaveTimedOut):
            _save(server.reg, "one")
        [line] = _lines(caplog)
        assert f"session={_pid(holder)} " in line
        assert "registry_comments" not in line
    finally:
        holder.close()
        writer.join(10)


@pytest.mark.parametrize("then", ["read", "transaction"])
def test_a_connection_ended_for_sitting_idle_is_replaced(server, then):
    db = server.reg.db
    with pytest.raises(Exception, match="idle-in-transaction"), db.transaction():
        db.execute("SELECT 1")
        time.sleep(3)
        db.execute("SELECT 1")
    if then == "read":
        assert db.execute("SELECT 1") == [(1,)]
    else:
        with db.transaction():
            assert db.execute("SELECT 1") == [(1,)]


# ── a ticket edit waits for Linear inside its transaction ───────────────


def _linear_edit(reg: Registry, delays: dict[str, float]) -> tuple[dict, list[str], Callable]:
    """A ticket copied from Linear, the calls made to it, and an edit of its text."""
    work = linear_work(reg, "LIN-1")
    sent: list[str] = []
    issue = {"id": "uuid-LIN-1", "title": work["title"], "description": work["body"]}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        kind = "write" if body["query"].lstrip().startswith("mutation") else "read"
        sent.append(kind)
        time.sleep(delays.get(kind, 0))
        if kind == "read":
            return httpx.Response(200, json={"data": {"issue": issue}})
        issue["description"] = body["variables"]["input"]["description"]
        return httpx.Response(
            200, json={"data": {"issueUpdate": {"success": True, "issue": issue}}}
        )

    writer = lin.LinearIssueWriter(
        "lin_test_key", http=httpx.Client(transport=httpx.MockTransport(handler))
    )

    def edit() -> dict:
        return reg.edit_work_text(
            work["id"],
            title=work["title"],
            text="New text",
            base_title=work["title"],
            base_text=work["body"],
            actor=PERSON,
            access=CTX,
            linear=writer,
        )

    return work, sent, edit


def test_the_linear_limits_add_up_to_less_than_the_idle_limit():
    assert lin.EDIT_READ_SECONDS + lin.EDIT_WRITE_SECONDS <= 50
    assert postgres.IDLE_IN_TRANSACTION_SECONDS >= 60


@pytest.fixture
def short_linear(monkeypatch) -> None:
    """Both limits together stay under the 2 s these sessions may sit idle."""
    # The first check of a process imports graphql, which can take the 0.2 s between the
    # slowest answer and its limit.
    lin.assert_read_only_graphql("query { viewer { id } }")
    monkeypatch.setattr(lin, "EDIT_READ_SECONDS", 0.8)
    monkeypatch.setattr(lin, "EDIT_WRITE_SECONDS", 0.8)


def test_the_slowest_linear_edit_that_passes_keeps_its_history(server, short_linear):
    # The first read in a process loads this library, which can outlast the short limit.
    importlib.import_module("graphql")
    work, sent, edit = _linear_edit(server.reg, {"read": 0.6, "write": 0.6})
    assert edit()["body"] == "New text"
    assert sent == ["read", "write"]
    assert len(server.reg.work_edits(work["id"])) == 1


@pytest.mark.parametrize("slow", ["read", "write"])
def test_a_linear_call_that_would_outlast_the_session_is_given_up(server, short_linear, slow):
    work, sent, edit = _linear_edit(server.reg, {slow: 4})
    started = time.monotonic()
    with pytest.raises(SourceWriteFailed, match="did not answer in time"):
        edit()
    assert time.monotonic() - started < 2
    assert sent == (["read"] if slow == "read" else ["read", "write"])
    # The transaction was still alive: nothing was ended, and the next write works.
    assert server.reg.get(work["id"])["body"] == work["body"]
    assert _save(server.reg, "next")["title"] == "next"


# ── one time limit, one lookup ──────────────────────────────────────────


def test_connecting_and_setting_the_limit_share_the_callers_time(monkeypatch):
    psycopg = pytest.importorskip("psycopg")
    given: list[float] = []

    def slow_connect(*args, **kwargs):
        time.sleep(1.5)
        return SimpleNamespace(close=lambda: None)

    monkeypatch.setattr(psycopg, "connect", slow_connect)
    monkeypatch.setattr(postgres, "_limit_idle_transactions", lambda conn, left: given.append(left))
    postgres.connect("postgresql://db.invalid/x", connect_timeout=5)
    postgres.connect("postgresql://db.invalid/x", timeout=1)
    postgres.connect("postgresql://db.invalid/x")
    assert 3.0 < given[0] <= 3.5 and given[1] == 1.0 and given[2] is None


def test_saves_that_time_out_together_look_for_the_holder_once(monkeypatch, caplog):
    release = threading.Event()
    looked: list[int] = []

    def slow_log(db, lock_wait):
        looked.append(1)
        release.wait(10)

    monkeypatch.setattr(blockers, "_log", slow_log)
    db = SimpleNamespace(postgres=True)
    with caplog.at_level(logging.WARNING):
        first = blockers.log_later(db, None)
        assert blockers.log_later(db, None) is None
    release.set()
    first.join(10)
    assert looked == [1]
    assert "another save is reading it" in caplog.text
    blockers.log_later(db, None).join(10)
    assert looked == [1, 1]


def test_a_thread_that_cannot_start_leaves_the_save_its_answer(monkeypatch):
    def refuse(self):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(threading.Thread, "start", refuse)
    db = SimpleNamespace(postgres=True)
    assert blockers.log_later(db, None) is None
    assert blockers.log_later(db, None) is None
    assert not blockers._looking.locked()
