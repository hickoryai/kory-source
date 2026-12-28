"""A person confirms or retires many records in one action (HAI-15194, HAI-15354).

Every person, session, and source here is synthetic.
"""

from __future__ import annotations

import asyncio

import pytest

from mira.registry import Actor, Forbidden, RegistryError, set_registry
from mira.registry.access import AccessContext
from mira.registry.db import RegistryDB
from mira.registry.service import Registry
from tests import registry_policy as rp

REPO = "example/widget"
AGENT = Actor("agent", "agent-session-1", "model-x")
HUMAN = Actor("human", "reviewer@example.test")
LINEAR_READER = AccessContext(principal="reader", legacy_sources=frozenset({"linear"}))


@pytest.fixture
def reg(tmp_path):
    registry = Registry(RegistryDB(path=str(tmp_path / "r.db")), judge=None, clock=lambda: 1e9)
    set_registry(registry)
    yield registry
    set_registry(None)


def propose(reg: Registry, title: str) -> dict:
    fields = {
        "kind": "decision",
        "title": title,
        "body": f"{title}.",
        "repo": REPO,
        "session": "sess-1",
        "branch": "feat/triage",
    }
    return asyncio.run(reg.put_object(fields, AGENT))["object"]


def imported(reg: Registry, sid: str) -> dict:
    item = {"source_id": sid, "source_version": 1, "kind": "decision", "title": sid}
    reg.import_items("linear", [item], AGENT)
    return reg.by_source("linear", sid)


def audit(reg: Registry, object_id: str) -> tuple[list[str], list[tuple[str, str]]]:
    """The object's lifecycle versions and the people attributed to them."""
    versions = [
        r[0]
        for r in reg.db.execute(
            "SELECT approval_status FROM registry_decision_versions WHERE object_id = ? "
            "ORDER BY revision",
            (object_id,),
        )
    ]
    people = [
        (r[0], r[1])
        for r in reg.db.execute(
            "SELECT role, original_identity FROM registry_attributions "
            "WHERE object_id = ? AND role IN ('approver', 'reviewer')",
            (object_id,),
        )
    ]
    return versions, people


def test_bulk_confirm_audits_each_record_and_reports_each_failure(reg):
    a, b = propose(reg, "Ship weekly"), propose(reg, "Cache the list")
    done = propose(reg, "Already retired")
    reg.retire(done["id"], HUMAN, access=rp.page_admin())
    before = {o: audit(reg, o)[0] for o in (a["id"], b["id"])}

    results = reg.batch_decision(
        [a["id"], "missing-id", done["id"], b["id"], a["id"]], "confirm", HUMAN
    )

    assert [(r["id"], r["ok"]) for r in results] == [
        (a["id"], True),
        ("missing-id", False),
        (done["id"], False),
        (b["id"], True),
    ]
    assert results[1]["error"] == "not found"
    assert "not recorded" in results[2]["error"]
    for obj in (a, b):
        current = reg.get(obj["id"])
        assert (current["status"], current["decided_by"]) == ("recorded", HUMAN.sub)
        # Confirming moves the record from the agent to the person, and nothing else.
        assert (current["author_kind"], current["author"], current["authority_tier"]) == (
            "human",
            HUMAN.sub,
            "explicit_human",
        )
        versions, people = audit(reg, obj["id"])
        assert versions == [*before[obj["id"]], "recorded"]
        assert people == [("approver", HUMAN.sub)]


def test_old_action_names_are_still_accepted(reg):
    a, b = propose(reg, "Ship weekly"), propose(reg, "Cache the list")
    [ok] = reg.batch_decision([a["id"]], "approve", HUMAN)
    assert ok["ok"] and reg.get(a["id"])["author_kind"] == "human"
    [ok] = reg.batch_decision([b["id"]], "reject", HUMAN, "old name", access=rp.page_admin())
    assert ok["ok"] and reg.get(b["id"])["status"] == "retired"


def test_bulk_retire_audits_each_record_with_its_reason(reg):
    a, b = propose(reg, "Ship weekly"), propose(reg, "Cache the list")
    results = reg.batch_decision(
        [a["id"], b["id"]], "retire", HUMAN, "stale history", access=rp.page_admin()
    )
    assert all(r["ok"] and r["status"] == "retired" for r in results)
    for obj in (a, b):
        current = reg.get(obj["id"])
        assert (current["status"], current["status_reason"]) == ("retired", "stale history")
        assert audit(reg, obj["id"])[1] == [("reviewer", HUMAN.sub)]


def test_only_a_person_may_triage(reg):
    obj = propose(reg, "Ship weekly")
    with pytest.raises(Forbidden):
        reg.batch_decision([obj["id"]], "confirm", AGENT)
    assert reg.get(obj["id"])["author_kind"] == "agent"


def test_bad_requests_change_nothing(reg):
    obj = propose(reg, "Ship weekly")
    with pytest.raises(RegistryError, match="action"):
        reg.batch_decision([obj["id"]], "publish", HUMAN)
    with pytest.raises(RegistryError, match="no records"):
        reg.batch_decision([], "confirm", HUMAN)
    assert reg.get(obj["id"])["status"] == "recorded"


def test_one_call_decides_more_than_five_hundred_records(reg):
    ids = [propose(reg, f"Record {n}")["id"] for n in range(520)]
    results = reg.batch_decision(ids, "retire", HUMAN, "bulk triage", access=rp.page_admin())
    assert len(results) == 520
    assert all(r["ok"] for r in results)
    rejected = reg.db.execute(
        "SELECT COUNT(*) FROM registry_decisions WHERE status = 'retired' "
        "AND status_reason = 'bulk triage'"
    )
    assert rejected[0][0] == 520


def test_hidden_imports_read_as_missing_and_readers_can_triage_them(reg):
    hidden = imported(reg, "EX-1#d1")
    [outcome] = reg.batch_decision([hidden["id"]], "retire", HUMAN, access=rp.page_admin())
    assert outcome == {"id": hidden["id"], "ok": False, "error": "not found"}
    assert reg.get(hidden["id"])["status"] == "recorded"

    [outcome] = reg.batch_decision(
        [hidden["id"]], "retire", HUMAN, access=rp.page_admin(LINEAR_READER)
    )
    assert outcome["ok"] is True
    assert reg.get(hidden["id"])["status"] == "retired"


def _client(admin: bool):
    from fastapi import FastAPI, Request
    from fastapi.testclient import TestClient

    from mira.registry import install

    app = FastAPI()

    @app.middleware("http")
    async def user(request: Request, call_next):
        request.state.user = type("U", (), {"username": "person", "is_admin": admin})()
        return await call_next(request)

    install(app)
    return TestClient(app)


def test_batch_route_requires_an_admin(reg):
    obj = propose(reg, "Ship weekly")
    res = _client(admin=False).post(
        "/api/registry/objects/batch-decision", json={"ids": [obj["id"]], "action": "confirm"}
    )
    assert res.status_code == 403
    assert reg.get(obj["id"])["author_kind"] == "agent"


def test_batch_route_decides_each_record_for_an_admin(reg):
    a, b = propose(reg, "Ship weekly"), propose(reg, "Cache the list")
    hidden = imported(reg, "EX-2#d1")
    res = _client(admin=True).post(
        "/api/registry/objects/batch-decision",
        json={"ids": [a["id"], hidden["id"], b["id"]], "action": "confirm"},
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert (body["succeeded"], body["failed"]) == (2, 1)
    assert body["results"][1] == {"id": hidden["id"], "ok": False, "error": "not found"}
    assert reg.get(a["id"])["decided_by"] == "person"
    assert reg.get(hidden["id"])["author_kind"] == "agent"
    bad = _client(admin=True).post(
        "/api/registry/objects/batch-decision", json={"ids": [a["id"]], "action": "publish"}
    )
    assert bad.status_code == 400
