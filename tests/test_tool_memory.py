"""Each MCP tool call logs its time, response size and memory, naming any new peak."""

import logging

import pytest
from fastapi.responses import JSONResponse

from mira import registry
from mira.registry import Actor, tool_memory
from mira.registry.db import RegistryDB
from mira.registry.mcp import handle_message
from mira.registry.service import Registry

AGENT = Actor("agent", "assistant")


@pytest.fixture
def reg(tmp_path, monkeypatch):
    reg = Registry(RegistryDB(path=str(tmp_path / "registry.db")))
    monkeypatch.setattr(registry, "get_registry", lambda: reg)
    return reg


def _call(name, arguments, msg_id=1):
    return {
        "jsonrpc": "2.0",
        "id": msg_id,
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    }


async def test_a_tool_call_logs_its_name_size_and_memory(reg, caplog):
    caplog.set_level(logging.INFO, logger="mira.registry.tool_memory")
    reply = await handle_message(_call("search_decisions", {"query": "anything"}), AGENT)
    assert reply["result"]["isError"] is False
    [line] = [r.getMessage() for r in caplog.records if r.name == "mira.registry.tool_memory"]
    size = len(JSONResponse(reply).body)
    assert line.startswith("MCP tool search_decisions: ")
    assert f"{size} response bytes" in line
    assert "rss " in line and "peak " in line


async def test_an_error_reply_is_still_measured(reg, caplog):
    caplog.set_level(logging.INFO, logger="mira.registry.tool_memory")
    reply = await handle_message(_call("get_decision_chain", {"id": "dec_missing"}), AGENT)
    assert reply["result"]["isError"] is True
    [line] = [r.getMessage() for r in caplog.records if r.name == "mira.registry.tool_memory"]
    assert line.startswith("MCP tool get_decision_chain: ")


def test_a_new_peak_warns_and_names_the_tools_in_flight(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="mira.registry.tool_memory")
    peak = [100 * 1024 * 1024]
    monkeypatch.setattr(tool_memory, "peak_bytes", lambda: peak[0])
    with tool_memory.measured("get_context"), tool_memory.measured("search_decisions") as call:
        call.response_bytes = 10
        peak[0] = 300 * 1024 * 1024
    first, second = (r for r in caplog.records if r.name == "mira.registry.tool_memory")
    assert first.levelno == logging.WARNING
    message = first.getMessage()
    assert message.startswith("MCP tool search_decisions: 0.")
    assert "10 response bytes" in message
    assert "new process peak (+200 MiB)" in message
    assert message.endswith("in flight: get_context")
    # The outer call saw the same rise, with nothing else left in flight.
    assert second.getMessage().endswith("in flight: none")


def test_a_raising_call_is_logged_and_reraised(caplog):
    caplog.set_level(logging.INFO, logger="mira.registry.tool_memory")
    with pytest.raises(RuntimeError), tool_memory.measured("put_work"):
        raise RuntimeError("boom")
    [line] = [r.getMessage() for r in caplog.records if r.name == "mira.registry.tool_memory"]
    assert "raised RuntimeError" in line


def test_memory_readings_are_positive():
    assert tool_memory.peak_bytes() > 0
    rss = tool_memory.rss_bytes()
    assert rss is None or rss > 0
