"""With Jev off or unreachable, every MCP decision tool answers as it does without Jev.

No real credentials or network calls.
"""

from __future__ import annotations

import itertools
import json
import re
import threading
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Any

import httpx
import pytest

from mira.registry import (
    agent_network,
    jev,
    jev_records,
    mcp,
    process_map_tools,
    questions,
    roadmap_feed,
    roadmap_tools,
    set_registry,
    ticket_tools,
    workstations,
)
from mira.registry import service as registry_service
from mira.registry.conflicts import requester_judge
from mira.registry.db import RegistryDB
from mira.registry.decision_evidence import Evidence
from mira.registry.model import Actor
from mira.registry.service import Registry
from tests import decision_search_corpus as corpus
from tests import registry_policy as rp
from tests.test_source_questions import snapshot

REPO = "example/widget"
SESSION = "example-session"
QUERY = "merge upstream commit"
AGENT = Actor("agent", rp.READER_SUB, "example-model", owner=corpus.PERSON)
PERSON = Actor("human", "reviewer@example.com")
OPERATOR = Actor("agent", rp.OPERATOR)

# Tools that neither read nor write decisions, by the module that serves them.
OTHER_TOOLS = {
    *agent_network.TOOL_NAMES,
    *workstations.TOOL_NAMES,
    *ticket_tools.TOOL_NAMES,
    *process_map_tools.TOOL_NAMES,
    *roadmap_tools.TOOL_NAMES,
    *roadmap_feed.TOOL_NAMES,
    "request_review",
    "get_review_status",
}

STATES = ["off", "refused", "timeout", "http_error", "bad_reply", "busy"]
OUTCOMES = {"refused": "error", "http_error": "error", "bad_reply": "error"}


def _post(state: str) -> Callable[..., httpx.Response]:
    def post(url: str, **kwargs: Any) -> httpx.Response:
        request = httpx.Request("POST", url)
        if state == "refused":
            raise httpx.ConnectError("example", request=request)
        if state == "timeout":
            raise httpx.ReadTimeout("example", request=request)
        if state == "http_error":
            return httpx.Response(503, request=request)
        if state == "bad_reply":
            return httpx.Response(200, request=request, json={"answers": {}})
        raise AssertionError("Jev was called")

    return post


def _comparable(answer: Any) -> Any:
    """``answer`` with its random parts replaced: text check and evidence ids, and a signed token."""
    text = re.sub(r"\b(txt|ev)_[0-9a-f]{24,32}\b", r"\1_example", json.dumps(answer))
    return json.loads(re.sub(r'("judgment_token": )"[^"]+"', r'\1"example"', text))


async def _every_answer(path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, list]:
    """Each decision tool's answers in one fixed session on a new registry.

    A tool that refuses raises, so two equal refusals cannot pass for coverage.
    """
    count, ticks = itertools.count(1), itertools.count(1_800_000_000)
    monkeypatch.setattr(registry_service, "new_id", lambda prefix: f"{prefix}{next(count):012x}")
    reg = Registry(RegistryDB(path=str(path)), clock=lambda: float(next(ticks)))
    # Production's judge: a write leaves its conflict check to the background.
    reg.judge = requester_judge()
    set_registry(reg)
    answers: dict[str, list] = {}

    async def call(name: str, _actor: Actor = AGENT, _evidence: Any = None, **args: Any) -> Any:
        answer = await mcp.call_tool(name, args, _actor, _evidence)
        answers.setdefault(name, []).append(_comparable(answer))
        return answer

    try:
        ids = corpus.seed(reg, fillers=0)
        merge, release = ids["merge"], ids["release"]
        write = {"repo": REPO, "session": SESSION, "branch": "feature"}

        for extra in ({}, {"detail": "full"}, {"intent": "I am about to squash vendor changes."}):
            await call("search_decisions", query=QUERY, **extra)
            await call("get_live_decisions", query=QUERY, **extra)
        await call("search_decisions", query="Can I flatten vendor changes?")
        page = await call("search_decisions", query=QUERY, limit=1)
        assert page["next_cursor"]
        while page["next_cursor"]:
            page = await call("search_decisions", query=QUERY, limit=1, cursor=page["next_cursor"])

        saved = await call(
            "put_decision",
            title="Squash upstream merge commits.",
            plain_title="Squash upstream merges",
            plain_summary="Upstream merges are squashed.",
            concepts=["merging"],
            anchors=[{"repo": REPO, "path": "a.py"}],
            **write,
        )
        new = saved["object"]["id"]
        await call("link_anchor", id=new, repo=REPO, path="b.py")
        await call("get_context", repo=REPO, paths=["a.py"])
        # An agent's record never replaces a person's: this opens a conflict.
        await call("supersede_decision", new_id=new, old_id=merge)
        conflicts = await call("session_conflicts", session=SESSION)
        assert conflicts["conflicts"]
        await call("resolve_conflict", PERSON, id=new, choice="keep")
        await call("conflict_prompt_counts")
        await call("get_decision_chain", id=merge)

        live = await call("get_live_decisions", ids=[merge, release])
        revisions = {
            m["id"]: m["comparison_revision"] for g in live["groups"] for m in g["members"]
        }
        pair = {
            "first_id": merge,
            "first_revision": revisions[merge],
            "second_id": release,
            "second_revision": revisions[release],
        }
        await call(
            "save_pair_comparison", **pair, subject_id=merge, verdict="none", reason="Example."
        )
        assert (await call("get_pair_comparisons", pairs=[pair]))["items"]

        await call("put_work", title="Example work", ticket="ENG-7", scope="repo", repo=REPO)
        await call("put_work", title="Example part", ticket="ENG-8", scope="repo", repo=REPO)
        await call("link_work", work_id="eng-7", target_id="eng-8", type="parent_of")
        await call("get_context", ticket="ENG-7")
        await call(
            "put_evidence",
            decision_ids=[new],
            tested_revision="abc1234",
            method="pytest",
            result="pass",
            repo=REPO,
            session=SESSION,
        )

        chain = Evidence(SESSION, corpus.PERSON, ())
        text = "Squash every upstream merge."
        check = await call("check_text_decisions", AGENT, chain, text=text, session=SESSION)
        assert check["pending_work"]
        await call("complete_text_decision_check", AGENT, chain, job_id=check["id"])

        await call("ask_source_question", question="Who may merge upstream commits?")
        asked = await call(
            "ask_source_question",
            question="Who may merge upstream commits?",
            repo=REPO,
            paths=["a.py"],
            judge=True,
        )
        assert asked["judge_task"]["decisions"]
        explained = await call(
            "explain_pr_decisions", repo=rp.manifest()["repositories"][0]["full_name"], pr_number=7
        )
        assert explained["pr"]["head_sha"] == "head7"

        missing = await reg.put_object({"title": "Example rule with no summary.", **write}, AGENT)
        bare = missing["object"]["id"]
        listed = await call("list_missing_plain_summaries", OPERATOR)
        assert bare in {row["id"] for row in listed["items"]}
        await call(
            "set_decision_plain_summary",
            OPERATOR,
            decision_id=bare,
            plain_title="Example rule",
            plain_summary="An example rule.",
        )

        # The background conflict check is where Jev screens candidates. Its
        # verdicts are what session_conflicts and put_decision report later.
        obj = reg.get(bare)
        found = await reg._conflict_candidates_async(obj, rp.reader(), partial(_direct))
        answers["conflict candidates"] = [_comparable(found)]
        jev_records.flush()
        answers["recorded outcomes"] = sorted(
            reg.db.execute("SELECT DISTINCT mode, outcome FROM registry_jev_calls")
        )
        return answers
    finally:
        set_registry(None)
        reg.db.close()


async def _direct(fn: Callable[..., Any], *args: Any) -> Any:
    return fn(*args)


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    monkeypatch.setenv("REGISTRY_IMPORT_OPERATOR", rp.OPERATOR)
    monkeypatch.setenv("MIRA_REGISTRY_WORKER_CONFLICT_CHECKS", "1")
    monkeypatch.setattr(
        questions, "QuestionService", partial(questions.QuestionService, snapshot=snapshot())
    )
    with rp.policy():
        yield


@pytest.mark.parametrize("state", STATES)
async def test_every_decision_tool_answers_as_without_jev(monkeypatch, tmp_path, state):
    with monkeypatch.context() as bare:
        # The answer of a service that has no Jev at all.
        for name in ("search", "read", "conflict", "judged"):
            bare.setattr(jev_records, name, lambda *a: None)
        bare.setattr(jev, "key", lambda: "")
        bare.setattr(jev, "_post", _post("none"))
        expected = await _every_answer(tmp_path / "without.db", bare)
    assert expected.pop("recorded outcomes") == []

    monkeypatch.setattr(jev, "_post", _post(state))
    if state != "off":
        monkeypatch.setattr(jev, "key", lambda: "example")
    if state == "busy":
        slots = threading.BoundedSemaphore(1)
        slots.acquire()
        monkeypatch.setattr(jev, "_slots", slots)
    actual = await _every_answer(tmp_path / "with.db", monkeypatch)

    # Jev was really asked for both a search and a conflict check, and failed.
    outcome = OUTCOMES.get(state, state)
    asked = [] if state == "off" else [("conflict", outcome), ("search", outcome)]
    assert actual.pop("recorded outcomes") == asked
    assert actual.keys() == expected.keys()
    for name in expected:
        assert actual[name] == expected[name], name
    assert "jev" not in json.dumps(actual)


async def test_every_decision_tool_is_in_the_sweep(monkeypatch, tmp_path):
    """A new tool must join the sweep above, or be listed as not a decision tool."""
    swept = await _every_answer(tmp_path / "tools.db", monkeypatch)
    tools = {tool["name"] for tool in mcp.TOOLS}
    assert tools >= OTHER_TOOLS
    assert swept.keys() - {"conflict candidates", "recorded outcomes"} == tools - OTHER_TOOLS
