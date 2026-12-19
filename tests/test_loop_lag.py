"""Event-loop stall probe and its stack-sampling watchdog."""

from __future__ import annotations

import asyncio
import logging
import re
import sys
import threading
import time

import pytest

from mira import loop_lag

SECRET = "s3cr3t-token-value"


def _stall_records(caplog) -> list[logging.LogRecord]:
    return [r for r in caplog.records if "Event loop stalled" in r.getMessage()]


def _blocked_on_purpose(seconds: float, token: str) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        _ = token  # a local value that must never reach the log
        time.sleep(0.005)


async def test_a_stall_logs_one_sanitized_loop_stack_and_the_recovery_line(caplog, monkeypatch):
    monkeypatch.setattr(loop_lag.tool_memory, "in_flight", lambda: ["ask_source_question"])
    caplog.set_level(logging.WARNING, logger="mira.loop_lag")
    probe = asyncio.ensure_future(loop_lag.watch(interval=0.01, warn=0.1))
    await asyncio.sleep(0.05)
    _blocked_on_purpose(0.5, SECRET)
    await asyncio.sleep(0.05)
    probe.cancel()
    with pytest.raises(asyncio.CancelledError):
        await probe

    [stall] = _stall_records(caplog)
    message = stall.getMessage()
    assert "MCP tools in flight: ask_source_question" in message
    assert f"{__name__}:_blocked_on_purpose:" in message
    assert SECRET not in message
    entries = message.split("loop stack: ", 1)[1].split(" > ")
    assert 0 < len(entries) <= loop_lag.MAX_STACK_FRAMES
    assert all(re.fullmatch(r"[A-Za-z0-9_.<>]+:[A-Za-z0-9_.<>]+:\d+", e) for e in entries)

    # The recovery wording is unchanged.
    [recovered] = [r for r in caplog.records if "Event loop blocked" in r.getMessage()]
    assert recovered.getMessage().startswith("Event loop blocked ")
    assert recovered.getMessage().endswith("; MCP tools in flight: ask_source_question")


async def test_each_stall_is_sampled_once(caplog, monkeypatch):
    monkeypatch.setattr(loop_lag.tool_memory, "in_flight", list)
    caplog.set_level(logging.WARNING, logger="mira.loop_lag")
    probe = asyncio.ensure_future(loop_lag.watch(interval=0.01, warn=0.05))
    await asyncio.sleep(0.03)
    time.sleep(0.4)  # long enough for many watchdog polls
    await asyncio.sleep(0.05)
    time.sleep(0.2)  # a second, separate stall
    await asyncio.sleep(0.05)
    probe.cancel()
    with pytest.raises(asyncio.CancelledError):
        await probe

    stalls = _stall_records(caplog)
    assert len(stalls) == 2
    assert all("MCP tools in flight: none" in r.getMessage() for r in stalls)


async def test_a_healthy_loop_logs_nothing(caplog):
    caplog.set_level(logging.WARNING, logger="mira.loop_lag")
    probe = asyncio.ensure_future(loop_lag.watch(interval=0.01, warn=0.2))
    await asyncio.sleep(0.15)
    probe.cancel()
    with pytest.raises(asyncio.CancelledError):
        await probe
    assert not [r for r in caplog.records if r.name == "mira.loop_lag"]


async def test_cancelling_the_probe_stops_the_watchdog_thread():
    probe = asyncio.ensure_future(loop_lag.watch(interval=0.01, warn=0.1))
    await asyncio.sleep(0.03)
    assert any(t.name == "loop-lag-watchdog" for t in threading.enumerate())
    probe.cancel()
    with pytest.raises(asyncio.CancelledError):
        await probe
    assert not any(t.name == "loop-lag-watchdog" for t in threading.enumerate())


def test_the_check_respects_the_current_threshold_and_samples_once(caplog, monkeypatch):
    monkeypatch.setattr(loop_lag.tool_memory, "in_flight", list)
    caplog.set_level(logging.WARNING, logger="mira.loop_lag")
    dog = loop_lag._StallWatchdog(threading.get_ident(), interval=0.25, warn=1.0)

    assert dog.check(100.0) is False  # no heartbeat yet
    dog.beat(100.0)
    assert dog.check(100.25 + 0.99) is False  # under the threshold
    assert dog.check(100.25 + 1.0) is True
    assert dog.check(100.25 + 5.0) is False  # same stall
    dog.beat(110.0)
    assert dog.check(110.25 + 1.5) is True  # a new stall
    assert len(_stall_records(caplog)) == 2


def test_a_registry_race_does_not_lose_the_sample(caplog, monkeypatch):
    def racing():
        raise RuntimeError("dictionary changed size during iteration")

    monkeypatch.setattr(loop_lag.tool_memory, "in_flight", racing)
    caplog.set_level(logging.WARNING, logger="mira.loop_lag")
    dog = loop_lag._StallWatchdog(threading.get_ident(), interval=0.0, warn=0.0)
    dog.beat(0.0)
    assert dog.check(1.0) is True
    [stall] = _stall_records(caplog)
    assert "MCP tools in flight: unavailable" in stall.getMessage()


def test_the_stack_is_bounded_and_outermost_first():
    def inner(depth: int):
        if depth:
            return inner(depth - 1)
        return loop_lag.loop_stack(sys._getframe(), limit=5)

    def framework(depth, handler):
        if depth:
            return framework(depth - 1, handler)
        return handler()

    # Both application callers sit outside the inner sample. The request
    # handler immediately follows it, with a deep framework stack above.
    namespace = {"__name__": "mira.example", "inner": inner, "framework": framework}
    exec(
        "def request_handler():\n    return inner(2)\n"
        "def entry():\n    return framework(20, request_handler)",
        namespace,
    )
    stack = namespace["entry"]()
    assert len(stack) == 5
    assert stack[0].startswith("mira.example:entry:")
    assert stack[1].startswith("mira.example:request_handler:")
    assert ":test_the_stack_is_bounded_and_outermost_first.<locals>.inner:" in stack[-1]
    assert all(entry.rsplit(":", 1)[1].isdigit() for entry in stack)
    assert loop_lag.loop_stack(None) == []


def test_names_are_sanitized_and_truncated():
    assert loop_lag._safe_name("/home/user/app.py") == "_home_user_app.py"
    assert loop_lag._safe_name("a b=c'd") == "a_b_c_d"
    assert loop_lag._safe_name("x" * 500) == "x" * loop_lag.MAX_NAME_CHARS
    assert loop_lag._safe_name(None) == "?"
    assert loop_lag._safe_name("") == "?"
    assert loop_lag._safe_name("Outer.<locals>.inner") == "Outer.<locals>.inner"
