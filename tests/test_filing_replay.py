"""A project from the owner's pick to the first worker: count what stands in its way.

The replayed project is a CI/CD cleanup: findings, picks, a plan, an epic, five
tickets, then a worker. It must meet no refusal, no added question and no judge run.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from mira.config import MiraConfig
from mira.core import attention
from mira.core.engine import ReviewEngine
from mira.llm.prompts.review import build_conversation_prompt, build_review_prompt
from mira.models import FileChangeType, FileDiff, HunkInfo, Severity
from mira.registry import mcp
from mira.registry.decision_evidence import Evidence
from mira.registry.guidance import review_instructions
from mira.registry.review_decisions import format_decisions, required_comments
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
from tests.test_shared_text_checks_on import ASKED_ABOUT_THE_CHECK, NOT_MARKED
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


@pytest.mark.parametrize("client", CLIENTS)
def test_an_asked_for_ticket_files_when_the_check_could_not_mark_it(
    client,
    installed,  # noqa: F811
    tmp_path,
):
    """A person got the card below for a ticket they had asked for. They do not want it."""
    agent = Agent(client, installed, tmp_path / "home")
    title, body = CHILDREN[0]["title"], CHILDREN[0]["body"]
    agent.check(f"{title}\n\n{body}", NOT_MARKED)
    card = f"### Not checked: {title}\n{body}\n\n{ASKED_ABOUT_THE_CHECK}"
    for call in (agent.post(CHILDREN[0]), agent.ask(card, "Do not file", "File as shown")):
        for event in ("PreToolUse", "PostToolUse"):
            done = agent.fire(event, **call)
            # Nothing refuses the filing, and nothing asks for such a card.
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
        # The default needs the check, and says that nothing waits for it.
        assert "only when a person asks" in text or "Do not wait for a check" in text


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
    # Not complete, and still a full comparison with no finding, so it holds no ticket.
    assert (check["status"], check["checked"], check["total"]) == ("not_run", 1, 1)
    assert check["scope"] == {
        "status": "not_run",
        "reason": "ticket_unresolved",
        "tickets": [],
    }
    assert check["contradictions"] == check["notes"] == []


# --- The review of a pull request with a detail that no decision covers --------

DIFF = """\
diff --git a/app/save.py b/app/save.py
--- a/app/save.py
+++ b/app/save.py
@@ -1,2 +1,3 @@
 import time
+RETRIES = 3
 # end
"""
UNDECIDED = {
    "path": "app/save.py",
    "line": 2,
    "severity": "blocker",
    "category": "maintainability",
    "title": "No recorded decision covers the number of retries",
    "body": "Ask the owner how often to retry. Do not merge before they answer.",
    "confidence": 0.95,
    "existing_code": "RETRIES = 3",
    "decision_required": True,
}


async def review(*comments: dict) -> list:
    answer = {
        "comments": list(comments),
        "key_issues": [{"issue": c["title"], "path": c["path"], "line": 2} for c in comments],
        "summary": "",
        "metadata": {"reviewed_files": 1},
    }
    llm = MagicMock()
    llm.review = llm.complete = AsyncMock(return_value=json.dumps(answer))
    llm.complete_with_tools = AsyncMock(return_value=json.dumps(answer))
    llm.walkthrough = AsyncMock(return_value="{}")
    llm.count_tokens = MagicMock(return_value=100)
    llm.usage = {}
    config = MiraConfig()
    config.review.self_critique = False
    result = await ReviewEngine(config=config, llm=llm, registry_context=False).review_diff(DIFF)
    return result.comments


async def test_replay_a_detail_no_decision_covers_is_a_note():
    """Workers once waited all night on questions like this one."""
    [found] = await review(UNDECIDED)
    assert found.severity < Severity.WARNING and not found.decision_required
    first = found.body.splitlines()[0]
    assert first.startswith("HUMAN ATTENTION:") and "safest reading" in first
    assert "assumption in the pull request description" in found.agent_prompt
    assert "Do not ask anyone" in found.agent_prompt
    assert "Ask the owner" not in found.body and "Do not merge" not in found.body


async def test_the_note_keeps_the_facts_and_drops_the_request_to_wait():
    quoted = "The parser reads `HUMAN ATTENTION:` markers."
    body = f"The save is tried three times. {quoted} Ask the owner how often. Hold the merge until then."
    [found] = await review({**UNDECIDED, "body": f"HUMAN ATTENTION: Ask the owner now. {body}"})
    assert "The save is tried three times." in found.body
    assert "Ask the owner" not in found.body and "Hold the merge" not in found.body
    assert quoted in found.body and found.body.count("HUMAN ATTENTION:") == 2


@pytest.mark.parametrize(
    ("category", "note"),
    [("maintainability", True), ("other", True), (" Security ", False), ("bug", False)],
)
async def test_a_request_for_a_decision_under_any_title_is_a_note(category, note):
    asks = {**UNDECIDED, "title": "How many retries?", "category": category, "agent_prompt": "Fix."}
    found = await review(asks)
    assert found and all((c.severity < Severity.WARNING) is note for c in found)
    assert all((c.agent_prompt == "Fix.") is not note for c in found)
    assert not any(c.decision_required for c in found)


async def test_replay_with_the_checks_on_it_still_blocks(monkeypatch):
    monkeypatch.setenv("KORY_SOURCE_DECISION_CHECKS", "on")
    found = await review(UNDECIDED)  # Each pass of the reviewer keeps its own.
    assert found
    assert all(c.severity == Severity.BLOCKER and c.decision_required for c in found)


@pytest.mark.parametrize(
    "change",
    [
        {"title": "The retry loop never ends", "decision_required": False},
        {"title": "No recorded decision covers open access", "category": "security"},
        {"title": "Restore records not covered by any decision", "decision_required": False},
        {"title": "Missing owner decision crashes the save", "decision_required": False},
    ],
)
async def test_a_real_defect_never_becomes_a_note(change):
    [found] = await review({**UNDECIDED, "body": "It never ends.", **change})
    assert found.severity >= Severity.WARNING
    assert "HUMAN ATTENTION" not in found.body


@pytest.mark.parametrize(
    "fact",
    [
        "The job deletes the row before the export is confirmed.",
        "The endpoint requires admin approval.",
        "Get requests are retried three times.",
        "Stop events are emitted for approval workflows.",
        "Stop retrying failed requests for owner approval.",
    ],
)
@pytest.mark.parametrize(
    "request_",
    [
        "`HUMAN ATTENTION:` Ask the owner now.",
        "- HUMAN ATTENTION: HUMAN ATTENTION: Ask the owner now.",
        "Do not merge this yet.",
        "Do not proceed without approval.",
        "Hold this work pending a decision.",
        "Stop until a person approves.",
        "Hold all work on this PR until a ruling exists.",
        "Do not ship this feature without approval.",
        "Do not start the migration without sign-off.",
        "Do not continue with this migration until the owner approves.",
        "The owner must decide first.",
        "Wait until a person approves it.",
    ],
)
async def test_a_note_drops_only_the_request(fact, request_):
    [found] = await review({**UNDECIDED, "body": f"{request_}\n{fact}"})
    assert fact in found.body
    asked = ("owner", "merge", "approves", "proceed", "pending")
    assert not [word for word in asked if word in found.body.replace(fact, "")]
    assert request_ not in found.body


def test_a_long_sentence_that_is_no_hold_is_read_fast():
    words = "hold " + "on this " * 5000
    started = time.perf_counter()
    assert not attention._HOLDS.search(words + "retry.")
    assert time.perf_counter() - started < 5  # The nested pattern never came back.
    assert attention._HOLDS.search(words + "until a ruling exists.")


def test_new_behavior_no_decision_covers_is_a_note_that_says_go_on():
    row = {
        "verdict": "extrapolated-without-approval",
        "behavior": "A failed save is tried three times.",
        "approval": "none",
        "requested": False,
        "file_anchor": "app/save.py:2",
    }
    payload = {"mode": "review", "registry": "ok", "rows": [row]}
    section, blockers = format_decisions(payload)
    assert required_comments(payload) == [] and blockers == ""
    assert "does not block" in section and "write it as an assumption" in section


def test_no_text_sends_an_agent_to_a_person_for_a_missing_decision():
    hunk = HunkInfo(1, 2, 1, 3, "+RETRIES = 3")
    files = [FileDiff(path="a.py", change_type=FileChangeType.MODIFIED, hunks=[hunk])]
    texts = [
        build_review_prompt(files, MiraConfig())[0]["content"],
        str(build_conversation_prompt("Why three?", DIFF)),
        (ROOT / "AGENTS.md").read_text(),
        (ROOT / ".claude/skills/implement-work/SKILL.md").read_text(),
    ]
    for text in texts:
        plain = " ".join(text.split())
        assert "safest reading" in plain and "ask its human" not in plain
    # A rule that exists already is not such a detail.
    reply = " ".join(
        (ROOT / "src/mira/llm/prompts/templates/thread_reply.jinja2").read_text().split()
    )
    for plain in (" ".join(texts[1].replace("\\n", " ").split()), reply):
        assert "an explicit prohibition, stay in force" in plain
    assert "tells the agent to go on" in review_instructions()
