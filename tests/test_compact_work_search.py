"""A work search returns every match with short fields (HAI-15363)."""

from __future__ import annotations

import json
import time

import jwt
import pytest

from mira.registry import Actor, set_registry
from mira.registry.db import RegistryDB
from mira.registry.service import COMPACT_WORK_FIELDS, Registry
from tests import registry_policy as rp

SECRET = "test-secret-of-adequate-length-123"
HUMAN = Actor("human", "importer")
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
    key = f"ENG-{index + 1}"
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


def test_broad_work_search_walk_returns_all_16000_matches(reg, client):
    seed_work(reg, WORK_COUNT)
    tickets = {f"ENG-{i + 1}" for i in range(WORK_COUNT)}
    arguments = {"kind": "work", "query": "garden"}

    for tool in ("search_decisions", "get_live_decisions"):
        seen = set()
        cursor = None
        for _ in range(WORK_COUNT // 200 + 1):
            response, payload = call(client, tool, {**arguments, "cursor": cursor})
            items = payload["items"]
            assert items
            assert all(tuple(item) == COMPACT_WORK_FIELDS for item in items)
            assert all(
                item["team"] == "ENG" and item["status_name"] == "In Review" for item in items
            )
            assert len(response.content) < 1_000_000
            for item in items:
                assert item["ticket"] not in seen
                seen.add(item["ticket"])
            cursor = payload["next_cursor"]
            assert bool(cursor) is payload["has_more"]
            if not cursor:
                break
        assert cursor is None
        assert seen == tickets

    # The full item, body included, is a read by id.
    _, full = call(client, "get_live_decisions", {"ids": [items[0]["id"]]})
    assert full["groups"][0]["representative"]["body"] == BODY


async def test_decision_search_keeps_full_records(reg, client):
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

    _, found = call(client, "search_decisions", {"kind": "decision", "query": "garden"})
    assert [row["id"] for row in found["items"]] == [obj["id"]]
    assert found["items"][0]["body"] == BODY

    _, live = call(client, "get_live_decisions", {"kind": "decision", "query": "garden"})
    assert "items" not in live
    assert live["groups"][0]["representative"]["body"] == BODY
    assert json.dumps(live)
