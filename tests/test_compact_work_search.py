"""A work search returns every match with short fields (HAI-15363)."""

from __future__ import annotations

import json
import time

import jwt
import pytest

from mira.registry import Actor, set_registry
from mira.registry.db import RegistryDB
from mira.registry.mcp_limits import MAX_RESPONSE_BYTES_ENV
from mira.registry.service import COMPACT_WORK_FIELDS, Registry
from tests import registry_policy as rp

SECRET = "test-secret-of-adequate-length-123"
HUMAN = Actor("human", "importer")
# Cloud Run's maximum HTTP/1 response size.
RESPONSE_LIMIT = 32 * 1024 * 1024
WORK_COUNT = 16_000
BODY = "A long ticket description. " * 120


@pytest.fixture
def reg(tmp_path):
    registry = Registry(RegistryDB(path=str(tmp_path / "registry.db")))
    set_registry(registry)
    with rp.policy():
        yield registry
    set_registry(None)


@pytest.fixture
def client(reg, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from mira.registry import install

    monkeypatch.setenv("REGISTRY_JWT_SECRET", SECRET)
    app = FastAPI()
    install(app)
    return TestClient(app)


def request_tool(client, name: str, arguments: dict):
    tok = jwt.encode(
        {"kind": "agent", "sub": rp.READER_SUB, "model": "m", "exp": int(time.time() + 600)},
        SECRET,
        algorithm="HS256",
    )
    response = client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        },
        headers={"Authorization": f"Bearer {tok}"},
    )
    assert response.status_code == 200
    return response


def call(client, name: str, arguments: dict):
    response = request_tool(client, name, arguments)
    result = response.json()["result"]
    assert result["isError"] is False, result
    return response, result["structuredContent"]


def work(index: int) -> dict:
    key = f"HAI-{index + 1}"
    return {
        "source_id": f"lin-{key}",
        "source_version": 1,
        "kind": "work",
        "ticket": key,
        "title": f"Garden ticket {index}",
        "body": BODY,
        "status_name": "In Review",
        "source_url": f"https://linear.example/issue/{key}",
    }


def seed_work(reg: Registry, count: int) -> None:
    """Write mirrored work rows directly, in one transaction.

    ``import_items`` reads each row back by source id, which is too slow for
    16,000 rows in a unit test; the search under test reads the same columns.
    """
    with reg.db.transaction():
        for index in range(count):
            item = work(index)
            obj = reg._blank("work", HUMAN, object_id=item["ticket"].lower())
            obj.update(
                source_system="linear",
                source_id=item["source_id"],
                source_version=item["source_version"],
                scope="org",
                basis="migration",
                corpus_id=rp.CORPUS_TAG[0],
                policy_version=rp.CORPUS_TAG[1],
                ticket=item["ticket"],
                title=item["title"],
                body=item["body"],
                status_name=item["status_name"],
                source_url=item["source_url"],
            )
            reg._write(obj, insert=True)


def test_work_search_returns_all_16000_matches_with_short_fields_under_raised_cap(
    reg, client, monkeypatch
):
    seed_work(reg, WORK_COUNT)
    tickets = {f"HAI-{i + 1}" for i in range(WORK_COUNT)}
    tools = ("search_decisions", "get_live_decisions")
    arguments = {"kind": "work", "query": "garden"}

    monkeypatch.delenv(MAX_RESPONSE_BYTES_ENV, raising=False)
    for tool in tools:
        response = request_tool(client, tool, arguments)
        result = response.json()["result"]
        assert result["isError"] is True
        assert "Narrow the query" in result["content"][0]["text"]

    monkeypatch.setenv(MAX_RESPONSE_BYTES_ENV, str(RESPONSE_LIMIT))
    for tool in tools:
        response, payload = call(client, tool, arguments)
        assert payload["has_more"] is False
        items = payload["items"]
        assert len(items) == WORK_COUNT
        assert {item["ticket"] for item in items} == tickets
        assert all(tuple(item) == COMPACT_WORK_FIELDS for item in items)
        assert items[0]["team"] == "HAI"
        assert items[0]["status_name"] == "In Review"
        assert len(response.content) < RESPONSE_LIMIT, len(response.content)

    # The full item, body included, is a read by id.
    first = items[0]
    _, full = call(client, "get_live_decisions", {"ids": [first["id"]]})
    assert full["groups"][0]["representative"]["body"] == BODY


async def test_decision_search_is_short_and_full_on_request(reg, client):
    obj = (
        await reg.put_object(
            {
                "kind": "decision",
                "title": "Garden irrigation",
                "body": BODY,
                "repo": "example/garden",
                "session": "s",
                "branch": "b",
            },
            HUMAN,
        )
    )["object"]
    # An agent's wording of the person's decision, so this agent reads it (``wording``).
    reg.db.execute(
        "UPDATE registry_decisions SET wording_source = 'bot_steering' WHERE id = ?", (obj["id"],)
    )
    reg.import_items("linear", [work(0)], HUMAN, corpus=rp.CORPUS_TAG)

    # Decision searches are short by default; detail=full returns the whole record.
    _, short = call(client, "search_decisions", {"kind": "decision", "query": "garden"})
    assert [row["id"] for row in short["items"]] == [obj["id"]]
    assert "body" not in short["items"][0]

    full = {"kind": "decision", "query": "garden", "detail": "full"}
    _, found = call(client, "search_decisions", full)
    assert [row["id"] for row in found["items"]] == [obj["id"]]
    assert found["items"][0]["body"] == BODY

    _, live = call(client, "get_live_decisions", full)
    assert "items" not in live
    assert live["groups"][0]["representative"]["body"] == BODY
    assert json.dumps(live)
