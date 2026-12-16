"""MCP answers have a size limit, and heavy reads share a few slots with fast refusal."""

import asyncio
import threading

import pytest

from mira import registry
from mira.registry import Actor, mcp, mcp_limits
from mira.registry.db import RegistryDB
from mira.registry.mcp import TOOLS, handle_message
from mira.registry.service import Registry

AGENT = Actor("agent", "assistant")


@pytest.fixture
def reg(tmp_path, monkeypatch):
    reg = Registry(RegistryDB(path=str(tmp_path / "registry.db")))
    monkeypatch.setattr(registry, "get_registry", lambda: reg)
    monkeypatch.setattr(mcp_limits, "heavy_slots", mcp_limits.HeavySlots())
    return reg


def _call(name, arguments, msg_id=1):
    return {
        "jsonrpc": "2.0",
        "id": msg_id,
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    }


def _text(reply):
    return reply["result"]["content"][0]["text"]


def test_every_heavy_tool_is_a_real_tool_and_writes_are_never_heavy():
    names = {t["name"] for t in TOOLS}
    assert names >= mcp_limits.HEAVY_TOOLS
    assert not {n for n in names if n.startswith(("put_", "link_", "resolve_", "save_"))} & (
        mcp_limits.HEAVY_TOOLS
    )


def test_limits_default_and_read_the_environment(monkeypatch):
    monkeypatch.delenv(mcp_limits.MAX_RESPONSE_BYTES_ENV, raising=False)
    monkeypatch.delenv(mcp_limits.MAX_HEAVY_CALLS_ENV, raising=False)
    assert mcp_limits.max_response_bytes() == 1_000_000
    assert mcp_limits.max_heavy_calls() == 4
    monkeypatch.setenv(mcp_limits.MAX_RESPONSE_BYTES_ENV, "2048")
    monkeypatch.setenv(mcp_limits.MAX_HEAVY_CALLS_ENV, "9")
    assert mcp_limits.max_response_bytes() == 2048
    assert mcp_limits.max_heavy_calls() == 9
    for bad in ("0", "-1", "lots"):
        monkeypatch.setenv(mcp_limits.MAX_HEAVY_CALLS_ENV, bad)
        assert mcp_limits.max_heavy_calls() == 4


async def test_an_answer_over_the_limit_is_an_error_that_says_how_to_narrow(reg, monkeypatch):
    big = {"items": [{"id": f"dec_{i}", "note": "x" * 1000} for i in range(50)]}
    monkeypatch.setattr(mcp, "_decision_search", lambda *a, **k: big)
    # The text alone fits, but the serialized answer also includes structuredContent.
    monkeypatch.setenv(mcp_limits.MAX_RESPONSE_BYTES_ENV, "80000")
    reply = await handle_message(_call("search_decisions", {"kind": "work", "query": "x"}), AGENT)
    assert reply["result"]["isError"] is True
    assert "structuredContent" not in reply["result"]
    text = _text(reply)
    assert "over the 80000-byte limit" in text
    assert "Narrow the query" in text and "next_cursor" in text
    monkeypatch.setenv(mcp_limits.MAX_RESPONSE_BYTES_ENV, "1000000")
    reply = await handle_message(_call("search_decisions", {"kind": "work", "query": "x"}), AGENT)
    assert reply["result"]["isError"] is False


async def test_the_size_limit_covers_writes_too(reg, monkeypatch):
    monkeypatch.setenv(mcp_limits.MAX_RESPONSE_BYTES_ENV, "10")
    reply = await handle_message(_call("conflict_prompt_counts", {}), AGENT)
    assert reply["result"]["isError"] is True
    assert "conflict_prompt_counts answer is" in _text(reply)


async def test_concurrent_work_searches_stay_within_the_heavy_slots(reg, monkeypatch):
    """A load of concurrent searches: at most the slot count run, the rest are refused
    at once, other tools keep answering, and the slots free when the calls end."""
    monkeypatch.setenv(mcp_limits.MAX_HEAVY_CALLS_ENV, "4")
    release = threading.Event()
    running = []
    peak = [0]
    lock = threading.Lock()

    def slow_search(*args, **kwargs):
        with lock:
            running.append(1)
            peak[0] = max(peak[0], len(running))
        release.wait(10)
        with lock:
            running.pop()
        return {"items": []}

    monkeypatch.setattr(mcp, "_decision_search", slow_search)
    calls = [
        asyncio.create_task(handle_message(_call("search_decisions", {"kind": "work"}, i), AGENT))
        for i in range(12)
    ]
    try:
        for _ in range(200):
            await asyncio.sleep(0.01)
            if sum(t.done() for t in calls) == 8 and len(running) == 4:
                break
        refused = [t.result() for t in calls if t.done()]
        assert len(refused) == 8
        assert all(r["result"]["isError"] for r in refused)
        assert all("Kory Source is busy" in _text(r) for r in refused)
        assert mcp_limits.heavy_slots.in_flight == 4
        # A light tool still answers while every heavy slot is taken.
        light = await handle_message(_call("conflict_prompt_counts", {}, 99), AGENT)
        assert light["result"]["isError"] is False
    finally:
        release.set()
        done = await asyncio.gather(*calls)
    assert sum(not r["result"]["isError"] for r in done) == 4
    assert peak[0] == 4
    assert mcp_limits.heavy_slots.in_flight == 0
    again = await handle_message(_call("search_decisions", {"kind": "work"}, 100), AGENT)
    assert again["result"]["isError"] is False


async def test_a_failing_heavy_call_frees_its_slot(reg, monkeypatch):
    monkeypatch.setenv(mcp_limits.MAX_HEAVY_CALLS_ENV, "1")

    def boom(*args, **kwargs):
        raise RuntimeError("database gone")

    monkeypatch.setattr(mcp, "_decision_search", boom)
    with pytest.raises(RuntimeError):
        await handle_message(_call("search_decisions", {"kind": "work"}), AGENT)
    assert mcp_limits.heavy_slots.in_flight == 0


async def test_cancelling_the_caller_keeps_its_slot_until_the_read_finishes(reg, monkeypatch):
    monkeypatch.setenv(mcp_limits.MAX_HEAVY_CALLS_ENV, "1")
    started = asyncio.Event()
    finish = asyncio.Event()

    async def slow_read(*args):
        started.set()
        await finish.wait()
        return {"items": []}

    monkeypatch.setattr(mcp, "_call_tool", slow_read)
    caller = asyncio.create_task(
        handle_message(_call("get_context", {"repo": "acme/widgets", "paths": []}), AGENT)
    )
    await asyncio.wait_for(started.wait(), timeout=5)
    caller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await caller
    try:
        reply = await handle_message(
            _call("get_context", {"repo": "acme/widgets", "paths": []}), AGENT
        )
        assert "Kory Source is busy" in _text(reply)
    finally:
        finish.set()

    async with asyncio.timeout(5):
        while mcp_limits.heavy_slots.in_flight:
            await asyncio.sleep(0)
    reply = await handle_message(_call("get_context", {"repo": "acme/widgets", "paths": []}), AGENT)
    assert reply["result"]["isError"] is False
