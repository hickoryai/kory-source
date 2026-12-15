"""MCP pagination preserves collection fields and delivers complete records."""

import asyncio

import pytest

from mira.registry import freshness, mcp
from mira.registry.model import Actor

ACTOR = Actor("agent", "example-agent")


@pytest.fixture(autouse=True)
def no_registry(monkeypatch):
    monkeypatch.setattr("mira.registry.get_registry", lambda: None)


async def call(name, arguments, *, request_id=1):
    msg = {
        "jsonrpc": "2.0",
        "id": request_id,
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    }
    reply = await mcp.handle_message(msg, ACTOR)
    assert not reply["result"]["isError"], reply
    return reply["result"]["structuredContent"]


async def test_context_cursor_preserves_nested_collections(monkeypatch):
    data = {
        "work": {"id": "eng-1"},
        "decisions": [{"id": "dec_1"}],
        "children": [{"id": "eng-2"}],
        "dependencies": {
            "parent": {"id": "eng-3"},
            "blocks": [{"id": "eng-4"}, {"id": "eng-5"}],
            "blocked_by": [{"id": "eng-6"}],
            "relates": [],
        },
        "evidence": [{"id": "evd_1"}],
        "comments": [{"body": "Check the garden layout."}],
        "documents": [],
    }

    async def work_context(*_):
        return dict(data)

    monkeypatch.setattr(mcp, "_call_tool", work_context)
    monkeypatch.setattr(freshness, "for_context", lambda *_: {"stale": False, "stale_sources": []})

    args = {"work_id": "eng-1", "limit": 2}
    pages = [await call("get_context", args)]
    while pages[-1]["has_more"]:
        assert len(pages) < 4
        pages.append(await call("get_context", {**args, "cursor": pages[-1]["next_cursor"]}))
    assert len(pages) == 4
    assert pages[-1]["next_cursor"] is None
    assert all(page["work"] == data["work"] and page["stale"] is False for page in pages)
    assert all(page["dependencies"]["parent"] == data["dependencies"]["parent"] for page in pages)
    for field in ("decisions", "children", "evidence", "comments", "documents"):
        assert [row for page in pages for row in page[field]] == data[field]
    for field in ("blocks", "blocked_by", "relates"):
        assert [row for page in pages for row in page["dependencies"][field]] == data[
            "dependencies"
        ][field]


async def test_overlapping_reads_all_run_and_large_nonpaged_answer_succeeds(monkeypatch):
    release = asyncio.Event()
    all_running = asyncio.Event()
    running = 0
    answer = {"narrative": "Garden record. " * 80_000}

    async def source_question(*_):
        nonlocal running
        running += 1
        if running == 6:
            all_running.set()
        await release.wait()
        return answer

    monkeypatch.setattr(mcp, "_call_tool", source_question)
    async with asyncio.TaskGroup() as tasks:
        calls = [
            tasks.create_task(call("ask_source_question", {"question": "Garden?"}, request_id=i))
            for i in range(6)
        ]
        await asyncio.wait_for(all_running.wait(), timeout=5)
        release.set()
    assert all(task.result() == answer for task in calls)
