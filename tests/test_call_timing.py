"""One ``mcp_call`` line for each slow or refused MCP call (HAI-16463)."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from threading import BoundedSemaphore

import pytest

from mira.registry import (
    Actor,
    call_timing,
    mcp,
    mcp_limits,
    questions,
    save_budget,
    set_registry,
)
from mira.registry.db import RegistryDB
from mira.registry.mcp import handle_message
from mira.registry.service import Registry
from tests import registry_policy as rp

AGENT = Actor("agent", rp.READER_SUB, model="m")
REPO = rp.manifest()["repositories"][0]["full_name"]


@pytest.fixture
def reg(tmp_path, monkeypatch) -> Iterator[Registry]:
    monkeypatch.setattr(mcp_limits, "heavy_slots", mcp_limits.HeavySlots())
    registry = Registry(RegistryDB(path=str(tmp_path / "registry.db")))
    set_registry(registry)
    with rp.policy():
        yield registry
    set_registry(None)
    registry.db.close()
    assert save_budget.flush(5)


@pytest.fixture
def every_call(monkeypatch) -> None:
    """Treat every call as slow."""
    monkeypatch.setattr(call_timing, "SLOW_SECONDS", -1.0)


async def _call(name: str, args: dict) -> dict:
    params = {"name": name, "arguments": args}
    message = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}
    reply = await handle_message(message, AGENT, {})
    assert reply is not None
    return reply["result"]


def _lines(capsys) -> list[dict]:
    assert save_budget.flush(5)
    out = capsys.readouterr().out.splitlines()
    return [json.loads(line) for line in out if call_timing.CALL_EVENT in line]


async def _records(reg: Registry) -> str:
    work = {"kind": "work", "scope": "org", "title": "Secret work", "ticket": "ENG-1"}
    await reg.put_object(work, AGENT, access=rp.reader())
    decision = {
        "title": "Secret title",
        "body": "secret body",
        "session": "s1",
        "branch": "b",
        "repo": REPO,
    }
    made = await reg.put_object({"kind": "decision", **decision}, AGENT, access=rp.reader())
    return made["object"]["id"]


async def test_each_slow_operation_writes_one_line_without_wording(reg, every_call, capsys):
    decision = await _records(reg)
    calls = [
        ("get_context", {"ticket": "ENG-1"}, "ok"),
        ("get_context", {"repo": REPO, "paths": ["secret.py"]}, "ok"),
        ("get_context", {"ticket": "ENG-404"}, "error"),
        ("get_live_decisions", {"query": "secret title", "repo": REPO}, "ok"),
        ("get_live_decisions", {"ids": [decision]}, "ok"),
        ("get_decision_chain", {"id": decision}, "ok"),
        ("session_conflicts", {"session": "s1"}, "ok"),
        ("list_missing_plain_summaries", {}, "error"),
        ("check_text_decisions", {"text": "Secret plan", "session": "s1"}, None),
        ("ask_source_question", {"question": "why secret?", "repo": REPO, "paths": ["a"]}, "ok"),
    ]
    _lines(capsys)
    for name, args, outcome in calls:
        reply = await _call(name, args)
        [line] = _lines(capsys)
        assert tuple(line) == call_timing.CALL_FIELDS
        assert line["tool"] == name
        assert line["outcome"] == ("error" if reply["isError"] else "ok")
        assert outcome in (None, line["outcome"]), (name, reply)
        assert line["reply_bytes"] > 0
        written = json.dumps(line).lower()
        assert not [w for w in ("secret", "dec_", "eng-", REPO.lower(), "s1") if w in written]
        steps = [line[f"{step}_seconds"] for step in call_timing.STEPS]
        assert all(s is None or s >= 0 for s in steps)
        assert sum(s or 0 for s in steps) <= line["total_seconds"] + 0.02


async def test_a_quick_call_writes_no_line(reg, capsys):
    await _records(reg)
    assert not (await _call("get_context", {"ticket": "ENG-1"}))["isError"]
    assert _lines(capsys) == []


async def test_the_save_log_switch_stops_the_line(reg, every_call, capsys, monkeypatch):
    monkeypatch.setenv(save_budget.LOG_SWITCH, "off")
    await _call("get_context", {"ticket": "ENG-1"})
    assert _lines(capsys) == []


async def test_the_line_names_a_thread_wait(reg, every_call, capsys):
    await _records(reg)
    pool, release = ThreadPoolExecutor(1), threading.Event()
    asyncio.get_running_loop().set_default_executor(pool)
    pool.submit(release.wait, 10)
    asyncio.get_running_loop().call_later(0.4, release.set)
    await _call("get_context", {"ticket": "ENG-1"})
    [line] = _lines(capsys)
    assert line["thread_wait_seconds"] >= 0.3
    assert line["thread_wait_seconds"] > line["total_seconds"] / 2


async def test_the_line_names_a_connection_wait(reg, every_call, capsys):
    await _records(reg)
    held, release = threading.Event(), threading.Event()

    def hold() -> None:
        with reg.db._lock:
            held.set()
            release.wait(10)

    thread = threading.Thread(target=hold)
    thread.start()
    assert held.wait(5)
    asyncio.get_running_loop().call_later(0.4, release.set)
    await _call("session_conflicts", {"session": "s1"})
    thread.join()
    [line] = _lines(capsys)
    assert line["connection_wait_seconds"] >= 0.3
    assert line["database_seconds"] < 0.3


async def test_the_line_names_database_and_reply_time(reg, every_call, capsys, monkeypatch):
    await _records(reg)
    run, shape = RegistryDB._run_locked, mcp._shape

    def slow_reply(*args):
        time.sleep(0.2)
        return shape(*args)

    class Slow:
        """A connection whose every statement takes a while."""

        def __init__(self, conn):
            self.conn = conn

        def execute(self, *args):
            time.sleep(0.02)
            return self.conn.execute(*args)

    def slow_run(self, sql, params):
        conn, self._conn = self._conn, Slow(self._conn)
        try:
            return run(self, sql, params)
        finally:
            self._conn = conn

    monkeypatch.setattr(mcp, "_shape", slow_reply)
    monkeypatch.setattr(RegistryDB, "_run_locked", slow_run)
    await _call("get_context", {"ticket": "ENG-1"})
    [line] = _lines(capsys)
    assert line["database_seconds"] >= 0.04
    assert 0.2 <= line["reply_seconds"] < 0.2 + line["total_seconds"] / 2


async def test_each_refusal_writes_one_busy_line(reg, capsys, monkeypatch):
    decision = await _records(reg)
    monkeypatch.setattr(mcp, "_ID_READ_SLOT_WAIT_SECONDS", 0.05)
    monkeypatch.setattr(mcp, "_id_read_slots", BoundedSemaphore(1))
    monkeypatch.setattr(questions, "_question_slots", BoundedSemaphore(1))
    assert mcp._id_read_slots.acquire() and questions._question_slots.acquire()

    reply = await _call("get_live_decisions", {"ids": [decision]})
    assert reply["isError"]
    [line] = _lines(capsys)
    assert (line["tool"], line["outcome"]) == ("get_live_decisions", "busy")

    await _call("ask_source_question", {"question": "why?", "repo": REPO, "paths": ["a.py"]})
    [line] = _lines(capsys)
    assert (line["tool"], line["outcome"]) == ("ask_source_question", "busy")

    monkeypatch.setenv(mcp_limits.MAX_HEAVY_CALLS_ENV, "2")
    mcp_limits.heavy_slots.in_flight = 2
    reply = await _call("get_context", {"ticket": "ENG-1"})
    assert reply["isError"]
    [line] = _lines(capsys)
    assert (line["tool"], line["outcome"], line["heavy_calls"]) == ("get_context", "busy", 2)
    assert line["reply_bytes"] is None
