"""A project from the owner's pick to the first worker: count what stands in its way.

The replayed project is a CI/CD cleanup: findings, picks, a plan, an epic, five
tickets, then a worker. It must meet no refusal, no added question and no judge run.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from mira.registry import mcp
from mira.registry.decision_evidence import Evidence
from mira.registry.text_checks import submit
from tests.test_registry_text_check import (
    AGENT,
    OWNER,
    READS,
    RULE,
    SESSION,
    complete,
    prompt,
    record,
    reg,  # noqa: F401
    respond,
)
from tests.test_shared_text_checks import CLIENTS, EPIC, TICKETS, Agent
from tests.test_shared_tooling import installed, installer, repo  # noqa: F401

ROOT = Path(__file__).parent.parent
PLAN = "# Faster CI\n\n1. Cache the build.\n2. Run the test parts together."
JOBS = ("lint", "test", "image", "deploy", "docs")
CHILDREN = [
    {"title": f"Speed up the {job} job", "body": f"Cache what the {job} job builds."}
    for job in JOBS
]


def project(agent: Agent) -> dict[str, dict]:
    pick = agent.ask("Which findings should be fixed?", "All of them", "Only the slow tests")
    agent.answer(pick, "All of them")
    offer = agent.offer(PLAN)
    agent.answer(offer, "Create EPIC")
    epic = {"createEpic": {"title": "Faster CI", "description": PLAN, "children": CHILDREN}}
    calls = {"pick": pick, "offer": offer, "epic": agent.post(epic, EPIC)}
    for number, child in enumerate(CHILDREN):
        file = agent.home / f"ticket-{number}.json"
        file.write_text(json.dumps(child))
        calls[f"ticket {number}"] = agent.shell(f'curl -s -X POST "{TICKETS}" -d @{file}')
    calls["worker"] = agent.shell('curl -s -X POST "http://127.0.0.1:$PORT/api/agent/sessions"')
    return calls


@pytest.mark.parametrize("client", CLIENTS)
def test_nothing_stands_between_the_pick_and_the_first_worker(
    client,
    installed,  # noqa: F811
    tmp_path,
):
    agent = Agent(client, installed, tmp_path / "home")
    stops = []
    for name, call in project(agent).items():
        for event in ("PreToolUse", "PostToolUse"):
            done = agent.fire(event, **call)
            # Any output could be a refusal, an added question or a request for a check.
            if done.returncode or done.stdout or done.stderr:
                stops.append((name, event, done.stdout, done.stderr))
    done = agent.fire("Stop")
    assert stops == []
    assert (done.returncode, done.stdout, done.stderr) == (0, "", "")


@pytest.mark.parametrize(
    "path",
    [
        "AGENTS.md",
        *(
            f".claude/skills/{name}/SKILL.md"
            for name in ("create-plan", "linear", "implement-work", "ship-pr", "finalize-pr")
        ),
    ],
)
def test_no_installed_instruction_asks_for_a_check_first(path):
    text = (ROOT / path).read_text()
    for gone in ("Not checked", "Plan check:", "clean check", "File as shown"):
        assert gone not in text
    if "check_text_decisions" in text:
        assert "only when a person asks" in text


def test_the_check_tool_says_that_it_is_optional():
    [tool] = [tool for tool in mcp.TOOLS if tool["name"] == "check_text_decisions"]
    assert "never needed" in tool["description"].lower()


async def test_a_check_someone_asked_for_finishes_for_an_unknown_ticket(reg):  # noqa: F811
    """A ticket filed a moment ago is not imported yet. The comparison still counts."""
    await record(reg)
    args = {"session": SESSION, "text": RULE, "kind": "ticket", "ticket": "ENG-999"}
    evidence, reads = Evidence(SESSION, OWNER.sub, ()), READS
    job = submit(reg, args, AGENT, evidence, reads)
    [item] = job["pending_work"]
    same = dict.fromkeys(prompt(item)["decisions"], {"relation": "none", "confidence": 0.9})
    check = complete(reg, job, [respond(item, same)], access=reads)["decision_check"]
    assert (check["status"], check["complete"]) == ("ran", True)
    assert check["scope"] == {
        "status": "not_run",
        "reason": "ticket_unresolved",
        "tickets": [],
    }
    assert check["contradictions"] == check["notes"] == []
