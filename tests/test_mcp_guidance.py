"""Guidance and safe work writes for a client that has only the MCP tools."""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from contextlib import nullcontext

import jwt
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mira.auto_review.config import set_paused
from mira.core.repository_control import RepositoryKey
from mira.dashboard import api
from mira.dashboard.db import AppDatabase
from mira.registry import Actor, guidance, install, mcp_limits, set_registry
from mira.registry.db import RegistryDB
from mira.registry.mcp import TOOLS
from mira.registry.provenance import ProvenanceStore
from mira.registry.review_decisions import _load_package
from mira.registry.service import Registry
from tests import registry_policy as rp
from tests.server_db import BACKENDS, fresh_database

SECRET = "test-secret-of-adequate-length-123"
IMPORTER = Actor("human", "importer")
REPO = rp.manifest()["repositories"][0]["full_name"]
OUTSIDE = "example/unlisted"


@pytest.fixture
def reg(tmp_path, monkeypatch):
    registry = Registry(RegistryDB(path=str(tmp_path / "registry.db")))
    set_registry(registry)
    monkeypatch.setenv("REGISTRY_JWT_SECRET", SECRET)
    monkeypatch.delenv("KORY_SOURCE_AUTO_REVIEW", raising=False)
    with rp.policy():
        yield registry
    set_registry(None)


@pytest.fixture
def app_db(tmp_path, monkeypatch):
    db = AppDatabase(str(tmp_path / "app.db"), admin_password="fixture")
    monkeypatch.setattr(api, "_app_db", db)
    return db


@pytest.fixture
def client(reg):
    app = FastAPI()
    install(app)
    http = TestClient(app)

    def rpc(method, params=None, *, sub=rp.READER_SUB, **claims):
        body = {"kind": "agent", "sub": sub, "model": "m", "exp": int(time.time() + 600), **claims}
        token = jwt.encode(body, SECRET, algorithm="HS256")
        response = http.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert response.status_code == 200, response.text
        return response.json()["result"]

    return rpc


@pytest.fixture
def tool(client):
    def call(name, arguments, **caller):
        result = client("tools/call", {"name": name, "arguments": arguments}, **caller)
        assert result["isError"] is False, result
        assert json.loads(result["content"][0]["text"]) == result["structuredContent"]
        return result["structuredContent"]

    return call


@pytest.fixture
def refused(client):
    def call(name, arguments, **caller):
        result = client("tools/call", {"name": name, "arguments": arguments}, **caller)
        assert result["isError"] is True, result
        return result["content"][0]["text"]

    return call


def mirror(reg, ticket, corpus=rp.CORPUS_TAG, **fields):
    item = {
        "kind": "work",
        "source_id": f"issue-{ticket}",
        "source_version": 1,
        "ticket": ticket,
        "title": f"Mirrored {ticket}",
        **fields,
    }
    [out] = reg.import_items("linear", [item], IMPORTER, corpus=corpus)
    return out["object_id"]


# ── the package ─────────────────────────────────────────────────────────


def test_the_reviewer_prompt_is_unchanged_by_sharing_the_approval_rule():
    prompt = _load_package()[0]
    # Changes only when the v1 prompt does. Last: only a protected or prohibited change blocks.
    assert hashlib.sha256(prompt.encode()).hexdigest() == (
        "e850e1017bd4d9a7f5f530f8d8ff07673610f8cabb99424be979b931a06b1b79"
    )


def test_instructions_cover_the_workflow_without_reviewer_commands(client):
    text = client("initialize")["instructions"]
    for name in (
        "get_context",
        "search_decisions",
        "get_live_decisions",
        "put_decision",
        "put_work",
        "link_work",
    ):
        assert name in text
    assert "supplies no human approval" in text
    assert "{{" not in text
    for reviewer_only in ("submit_decisions", "frozen", "verdict", "expected_head_sha"):
        assert reviewer_only not in text
    # Clients cut longer server instructions.
    assert len(text) <= 2048


def test_tool_descriptions_open_with_the_packaged_guidance(client):
    listed = {t["name"]: t["description"] for t in client("tools/list")["tools"]}
    assert guidance.operations().keys() <= {t["name"] for t in TOOLS}
    for name, use in guidance.operations().items():
        assert listed[name].startswith(use)
        assert len(listed[name]) <= 2048


# ── the tools-only workflow ─────────────────────────────────────────────


def test_a_tools_only_client_records_and_links_work_without_linear(reg, tool):
    rp.install(rp.manifest(linear_teams=[]))
    context = tool("get_context", {"repo": REPO, "paths": ["src/a.py"]})
    assert context["items"] == []
    assert context["guidance"]["ticket_integration"] == "none"

    assert tool("search_decisions", {"work": True, "query": "garden"})["items"] == []
    work = tool("put_work", {"ticket": "ENG-7", "title": "Water the garden", "repo": REPO})
    assert work["id"] == "eng-7"
    assert "existing" not in work
    decision = tool(
        "put_decision",
        {"title": "Water at dawn", "session": "s-1", "branch": "b", "repo": REPO},
    )["object"]
    link = {"work_id": "ENG-7", "target_id": decision["id"], "type": "records"}
    assert tool("link_work", link) == tool("link_work", link)
    updated = tool("put_work", {"id": "ENG-7", "delivery_state": "active"})
    assert (updated["id"], updated["delivery_state"]) == ("eng-7", "active")

    found = tool("search_decisions", {"work": True, "query": "garden"})["items"]
    assert [row["id"] for row in found] == ["eng-7"]
    for ticket in ("ENG-7", "eng-7"):
        read = tool("get_context", {"ticket": ticket})
        assert read["work"]["delivery_state"] == "active"
        assert [row["id"] for row in read["decisions"]] == [decision["id"]]
        assert read["guidance"]["repo"] == REPO


def test_repeating_a_create_returns_the_stored_work_and_changes_nothing(reg, tool):
    first = tool("put_work", {"ticket": "ENG-7", "title": "First", "repo": REPO})
    again = tool("put_work", {"ticket": "eng-7", "title": "Second", "repo": REPO})
    assert again["existing"] is True
    assert (again["id"], again["title"]) == (first["id"], "First")
    assert reg.db.execute("SELECT COUNT(*) FROM registry_work") == [(1,)]


@pytest.mark.parametrize("backend", BACKENDS)
def test_losing_a_create_race_returns_the_winner(backend, tmp_path, monkeypatch):
    database = fresh_database(backend) if backend != "sqlite" else nullcontext("")
    with database as url:
        path = str(tmp_path / "race.db")
        reg = Registry(RegistryDB(url=url) if url else RegistryDB(path=path))
        create = {"kind": "work", "ticket": "ENG-7", "title": "Won", "repo": REPO}
        winner = asyncio.run(reg.put_object(create, IMPORTER))["object"]
        real, missed = reg._resolved, []

        def read_before_the_winner_wrote(object_id):
            if not missed:
                missed.append(object_id)
                return None
            return real(object_id)

        monkeypatch.setattr(reg, "_resolved", read_before_the_winner_wrote)
        result = asyncio.run(reg.put_object({**create, "title": "Lost"}, IMPORTER))
        assert missed == ["eng-7"]
        assert result["existing"] is True
        assert (result["object"]["id"], result["object"]["title"]) == (winner["id"], "Won")
        reg.db.close()


def test_work_is_not_stored_without_its_writer(reg, monkeypatch):
    def fail(*_args, **_kwargs):
        raise RuntimeError("provenance store failed")

    monkeypatch.setattr(ProvenanceStore, "record_attributions", fail)
    with pytest.raises(RuntimeError):
        asyncio.run(reg.put_work({"ticket": "ENG-7", "title": "Half", "repo": REPO}, IMPORTER))
    assert reg.db.execute("SELECT COUNT(*) FROM registry_work") == [(0,)]


def test_an_update_naming_two_tickets_is_refused(reg, tool, refused):
    tool("put_work", {"ticket": "ENG-7", "title": "Seven", "repo": REPO})
    mirror(reg, "HAI-8")
    # The answer is the same for hidden, absent and visible tickets.
    texts = {
        refused("put_work", {"id": "ENG-7", "ticket": ticket, "title": "X"}, sub="outsider")
        for ticket in ("HAI-8", "ENG-404")
    }
    assert texts == {"id and ticket name different work; pass only the one you mean"}
    assert tool("put_work", {"id": "ENG-7", "ticket": "eng-7", "plan": "P"})["plan"] == "P"


# ── Linear stays authoritative ──────────────────────────────────────────


def test_a_reader_can_repeat_a_create_for_a_mirrored_ticket_but_not_edit_it(reg, tool, refused):
    mirror(reg, "HAI-1")
    again = tool("put_work", {"ticket": "HAI-1", "title": "Copy", "repo": REPO})
    assert (again["existing"], again["title"]) == (True, "Mirrored HAI-1")
    assert "Linear is authoritative for title" in refused(
        "put_work", {"id": "HAI-1", "title": "Renamed"}
    )
    assert tool("put_work", {"id": "HAI-1", "plan": "Local plan"})["plan"] == "Local plan"


def test_a_moved_ticket_key_still_names_its_work(reg, tool):
    mirror(reg, "HAI-1")
    mirror(reg, "OPS-9", source_id="issue-HAI-1", source_version=2)
    again = tool("put_work", {"ticket": "HAI-1", "title": "New", "repo": REPO})
    assert (again["existing"], again["id"]) == (True, "ops-9")


# ── what a caller may not reach ─────────────────────────────────────────


def test_hidden_work_is_not_found_on_every_operation(reg, tool, refused):
    hidden = mirror(reg, "HAI-1", body="secret plan")
    mine = tool("put_work", {"ticket": "ENG-7", "title": "Mine", "repo": REPO}, sub="outsider")

    def check(**caller):
        assert tool("search_decisions", {"work": True, "query": "Mirrored"}, **caller) == {
            "items": [],
            "has_more": False,
        }
        assert hidden not in json.dumps(tool("get_live_decisions", {"ids": [hidden]}, **caller))
        texts = [
            refused("get_context", {"ticket": "HAI-1"}, **caller),
            refused("get_context", {"work_id": hidden}, **caller),
            refused("put_work", {"ticket": "HAI-1", "title": "X", "repo": REPO}, **caller),
            refused("put_work", {"id": hidden, "plan": "X"}, **caller),
        ]
        for source, target in ((mine["id"], hidden), (hidden, mine["id"])):
            link = {"work_id": source, "target_id": target, "type": "relates"}
            texts.append(refused("link_work", link, **caller))
        assert all(text.startswith("no ") and "Mirrored" not in text for text in texts), texts
        # The same words as a ticket nobody has.
        assert texts[0].replace("HAI-1", "HAI-404") == refused(
            "get_context", {"ticket": "HAI-404"}, **caller
        )

    check(sub="outsider")
    assert reg.relationships(hidden) == []
    # Listed until now: the same token stops working when the policy drops it.
    assert tool("get_context", {"ticket": "HAI-1"})["work"]["id"] == hidden
    rp.install(rp.manifest(readers=[]))
    check()


def test_a_hidden_parent_is_not_named(reg, tool, refused):
    child = tool("put_work", {"ticket": "ENG-7", "title": "Child", "repo": REPO})["id"]
    other = tool("put_work", {"ticket": "ENG-8", "title": "Other", "repo": REPO})["id"]
    parent = mirror(reg, "HAI-1")
    tool("link_work", {"work_id": parent, "target_id": child, "type": "parent_of"})
    link = {"work_id": other, "target_id": child, "type": "parent_of"}
    assert refused("link_work", link) == "eng-7 already has parent hai-1"
    assert refused("link_work", link, sub="outsider") == "eng-7 already has a parent"


def test_a_disabled_repository_takes_no_writes_and_gives_no_guidance(reg, app_db, tool, refused):
    app_db.register_repo(*REPO.split("/"), 41)
    tool("put_work", {"ticket": "ENG-7", "title": "Mine", "repo": REPO})
    with app_db.repository_transaction() as execute:
        app_db.write_repository_control(
            execute, RepositoryKey("github", *REPO.split("/")), False, 1
        )
    assert "guidance" not in tool("get_context", {"repo": REPO, "paths": ["a.py"]})
    assert refused("put_work", {"id": "ENG-7", "plan": "X"}).startswith("no registry object")
    assert refused("get_context", {"ticket": "ENG-7"}) == "no work for ticket ENG-7"
    assert (
        refused("put_work", {"ticket": "ENG-8", "title": "New", "repo": REPO})
        == "no such repository"
    )


# ── the get_context summary ─────────────────────────────────────────────


def summary(tool, repo=REPO, **caller):
    args = {"repo": repo, "paths": ["src/a.py"], **caller.pop("args", {})}
    return tool("get_context", args, **caller)["guidance"]


def test_review_coverage_follows_the_stored_installation(reg, app_db, tool, monkeypatch):
    owner, name = REPO.split("/")
    assert summary(tool)["review_coverage"] == "unknown"
    app_db.register_repo(owner, name, 0)
    assert summary(tool)["review_coverage"] == "unknown"
    app_db.register_repo(owner, name, 41)
    assert summary(tool)["review_coverage"] == "active"
    assert summary(tool, REPO.upper())["review_coverage"] == "active"
    assert summary(tool, args={"platform": "gitlab"})["review_coverage"] == "unknown"

    monkeypatch.setenv("KORY_SOURCE_AUTO_REVIEW", "1")
    set_paused(app_db, True)
    assert summary(tool)["review_coverage"] == "inactive"
    set_paused(app_db, False)
    assert summary(tool)["review_coverage"] == "active"
    app_db.add_pending_uninstall(41, owner)
    assert summary(tool)["review_coverage"] == "inactive"
    # The same name on a second platform: which one is meant is not known.
    app_db.register_repo(owner, name, 0, platform="gitlab")
    assert summary(tool)["review_coverage"] == "unknown"


def test_setup_is_unknown_to_a_caller_who_may_not_read_it(reg, app_db, tool):
    app_db.register_repo(*REPO.split("/"), 41)
    app_db.register_repo(*OUTSIDE.split("/"), 41)
    told = summary(tool, repos=[REPO])
    assert told["review_coverage"] == "active"
    assert {"ask_source_question", "explain_pr_decisions"} <= told["operations"].keys()
    for guided in (
        summary(tool, sub="outsider"),
        summary(tool, OUTSIDE),
        summary(tool, repos=["example/other"]),
    ):
        assert guided["review_coverage"] == guided["ticket_integration"] == "unknown"
        assert not {"ask_source_question", "explain_pr_decisions"} & guided["operations"].keys()
        assert {"put_decision", "put_work", "link_work"} <= guided["operations"].keys()


def test_ticket_integration_needs_an_import_that_ran(reg, tool):
    assert summary(tool)["ticket_integration"] == "unknown"
    reg.db.execute(
        "INSERT INTO registry_sync_state (source_system, stream, after_cursor, updated_at) "
        "VALUES ('linear', 'issues', '', ?)",
        (time.time(),),
    )
    assert summary(tool)["ticket_integration"] == "linear"


def test_a_failed_setup_read_is_unknown_and_keeps_the_answer(reg, app_db, tool, monkeypatch):
    def fail(*_args, **_kwargs):
        raise OSError("down")

    app_db.register_repo(*REPO.split("/"), 41)
    monkeypatch.setattr(app_db, "get_repo", fail)
    monkeypatch.setattr(guidance, "_ticket_integration", fail)
    guided = summary(tool)
    assert guided["review_coverage"] == guided["ticket_integration"] == "unknown"


def test_failed_guidance_keeps_the_finished_answer(reg, tool, refused, monkeypatch, caplog):
    def fail(*_args, **_kwargs):
        raise OSError("private detail")

    mirror(reg, "HAI-1")
    calls = [
        {"repo": REPO, "paths": ["src/a.py"]},
        {"repo": REPO, "ticket": "HAI-1"},
        {"repo": REPO, "ticket": "HAI-1", "detail": "full"},
    ]
    expected = [tool("get_context", args) for args in calls]
    for answer in expected:
        del answer["guidance"]

    monkeypatch.setattr(guidance, "_readable_policy", fail)
    for args, answer in zip(calls, expected, strict=True):
        caplog.clear()
        assert tool("get_context", args) == answer
        [warning] = [r for r in caplog.records if "guidance omitted" in r.getMessage()]
        assert warning.levelname == "WARNING"
        assert "OSError" in caplog.text
        assert "private detail" not in caplog.text and REPO not in caplog.text
    # A caller who may not read the work is still refused.
    hidden = {"repo": REPO, "ticket": "HAI-1"}
    assert refused("get_context", hidden, sub="outsider") == "no work for ticket HAI-1"


def test_answers_without_a_repository_are_unchanged(reg, tool):
    mirror(reg, "HAI-1")
    assert set(tool("get_context", {"concepts": ["Water"]})) == {"items", "stale", "stale_sources"}
    short = tool("get_context", {"ticket": "HAI-1"})
    full = tool("get_context", {"ticket": "HAI-1", "detail": "full"})
    assert "guidance" not in short and "guidance" not in full
    # Naming the repository adds one key and changes nothing else.
    for detail, plain in (("short", short), ("full", full)):
        guided = tool("get_context", {"ticket": "HAI-1", "repo": REPO, "detail": detail})
        assert guided.pop("guidance")["package"] == "v1"
        assert guided.keys() == plain.keys()
        assert guided["work"] == plain["work"]


def test_guidance_never_pushes_an_answer_over_the_size_limit(reg, client, tool, monkeypatch):
    args = {"repo": REPO, "paths": ["src/a.py"]}
    assert "guidance" in tool("get_context", args)
    monkeypatch.setenv(mcp_limits.MAX_RESPONSE_BYTES_ENV, "2000")
    small = tool("get_context", args)
    assert "guidance" not in small and small["items"] == []
