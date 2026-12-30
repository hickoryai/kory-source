"""The shared hook on a decision's scope and on a change to another author's area.

Every person, id and statement here is synthetic.
"""

from __future__ import annotations

import json

import pytest

from tests.test_shared_text_checks_on import (  # noqa: F401
    HOOK,
    PLAN,
    READS,
    Agent,
    checked,
    claude,
    finding,
    installed,
    installer,
    note,
    reader,
    repo,
)
from tests.test_shared_tooling import Session

# ``Session.stop`` returns the note that the guard of saved rules leaves.
HELD = "chl_" + "a" * 32
SAVED = {"object": {"id": "dec_0123456789ab", "scope": "repo"}}
RULE = "dec_00000000aaaa"


def put(agent, reply: dict, **given) -> str:
    call = agent._server_tool("put_decision", {"title": "Bake daily", "body": "Bake.", **given})
    return finish(agent, call, reply)


def finish(agent, call: dict, value: dict) -> str:
    """Send the call's result to the hook. Returns the note that the agent reads."""
    text = json.dumps(value)
    content = {"content": [{"type": "text", "text": text}]}
    key, result = {
        "codex": ("tool_response", content),
        "grok": ("toolResult", content),
        "agy": ("result", json.dumps(content)),
    }.get(agent.client, ("tool_response", text))
    return note(agent.fire("PostToolUse", **call, **{key: result}))


def hold(agent, state: str = "ask_person") -> str:
    put(agent, {"id": HELD, "saved": False, "challenge": "compare"}, scope="repo")
    if state != "ask_person":
        return ""
    call = agent._server_tool("complete_text_decision_check", {"job_id": HELD, "answers": []})
    rows = [{"decision_id": RULE, "author": "alex@example.com"}]
    reply = {"id": HELD, "saved": False, "challenge": "ask_person", "changes": rows}
    return finish(agent, call, reply)


def override(agent, choice: str = "supersede") -> dict:
    return agent._server_tool("resolve_conflict", {"id": HELD, "choice": choice})


# --- Agents infer the scope ------------------------------------------------------


@pytest.mark.parametrize(
    "labels",
    [
        ("Personal", "Repository", "Organization"),
        ("Personal (Recommended)", "Whole organization"),
        ("Just me", "Everyone"),
        ("Only for me", "This repository"),
        ("Personal scope", "Repo scope"),
    ],
)
def test_a_question_for_a_decisions_scope_is_refused(reader, labels):  # noqa: F811
    asked = reader.ask("Who should this decision apply to?", *labels)
    assert "Work it out yourself and do not ask" in reader.denied(asked)


@pytest.mark.parametrize("on", [True, False])
@pytest.mark.parametrize(
    "question",
    [
        "Which scope should this decision have?",
        "What is the rule's scope?",
        "Should this decision be scoped to the repository or the organization?",
        "How are these rules scoped?",
        "Is this decision scoped to the repository or the organization?",
        "Should we keep this decision scoped to one of these?",
    ],
)
def test_a_question_for_the_scope_by_name_needs_no_personal_choice(claude, question, on):  # noqa: F811
    if not on:
        claude.switch = Session.switch
    asked = claude.ask(question, "Repository", "Organization")
    assert "Work it out yourself" in claude.denied(asked)


def test_the_switch_does_not_let_the_scope_question_through(claude):  # noqa: F811
    """It compares nothing with a decision, so it is none of the decision checks."""
    claude.switch = Session.switch
    asked = claude.ask("Who should this decision apply to?", "Personal", "Repository")
    assert "Work it out yourself" in claude.denied(asked)


@pytest.mark.parametrize(
    ("question", "labels"),
    [
        ("Which account should the report use?", ("Personal", "Organization")),
        ("Should this rule apply on Sundays?", ("Yes", "No")),
        ("Which decision do you want to keep?", ("Personal bests stay", "Everyone sees ranks")),
        ("Where does the rule for the token go?", ("Repository", "Organization")),
        ("Which scope should the rule's token have?", ("Repository", "Organization")),
        ("Should the rule's token be scoped to one of these?", ("Repository", "Organization")),
        ("Should the branch protection rule be scoped to one?", ("Repository", "Organization")),
        ("Which rule scoped to this workspace should we remove?", ("Repository", "Organization")),
        ("Should we remove the rule scoped to one of these?", ("Repository", "Organization")),
    ],
)
def test_other_questions_go_on(claude, question, labels):  # noqa: F811
    assert claude.denied(claude.ask(question, *labels)) is None


def test_a_save_without_a_scope_tells_the_agent_that_it_is_personal(reader):  # noqa: F811
    personal = {"object": {"id": "dec_0123456789ab", "scope": "personal"}}
    told = put(reader, personal)
    assert "saved this decision as Personal" in told and "Do not ask the person" in told
    # Stored for everyone by a token that names nobody: there is nothing to say.
    assert put(reader, SAVED) == ""
    assert put(reader, SAVED, scope="repo") == ""


def test_a_personal_decision_on_code_is_questioned(reader):  # noqa: F811
    personal = {"object": {"id": "dec_0123456789ab", "scope": "personal"}}
    told = put(reader, personal, scope="personal", anchors=[{"path": "ovens/schedule.py"}])
    assert "never Personal" in told
    assert put(reader, personal, scope="personal") == ""


# --- Another author's area ---------------------------------------------------------


def test_a_named_change_tells_the_agent_to_ask_the_person(reader):  # noqa: F811
    assert "Only the person's own answer confirms" in hold(reader)


@pytest.mark.parametrize("choice", ["supersede", "keep", "defer"])
def test_the_hook_refuses_no_answer(reader, choice):  # noqa: F811
    """Kory Source checks the person's words itself."""
    hold(reader)
    assert reader.denied(override(reader, choice)) is None


# --- No answer saves nothing, and the agent says so -----------------------------------


@pytest.mark.parametrize("state", ["ask_person", "compare"])
def test_an_open_question_holds_no_turn(reader, state):  # noqa: F811
    assert ("nothing is saved" in hold(reader, state)) is (state == "ask_person")
    assert Session.stop(reader, "Done.") is None


def test_a_held_save_is_no_saved_rule(claude):  # noqa: F811
    hold(claude)
    assert Session.stop(claude, "I saved your rule for next time.")


@pytest.mark.parametrize("last", ["comparison", "answer"])
def test_a_held_save_counts_once_it_is_stored(reader, last):  # noqa: F811
    file = reader.memory()
    hold(reader, "compare" if last == "comparison" else "ask_person")
    stored = SAVED["object"] | {"body": f"Bake.\nMemory file: {file.name}"}
    if last == "comparison":
        call = reader._server_tool("complete_text_decision_check", {"job_id": HELD, "answers": []})
        finish(reader, call, {"saved": True, "challenge": "no_change", "object": stored})
    else:
        finish(
            reader, override(reader), {"saved": True, "challenge": "confirmed", "object": stored}
        )
    assert Session.stop(reader, "I saved your rule for next time.") is None


# --- The plan and ticket check ------------------------------------------------------


def test_a_finding_on_another_authors_decision_says_whom_to_ask(reader):  # noqa: F811
    hit = finding("reverses", "Add the monthly report.")
    reader.check(PLAN, checked(contradictions=[hit | {"other_author": True}]))
    reason = reader.denied(reader.offer())
    assert "reverses another author's decision dec_0123456789ab" in reason
    assert "Only their own answer confirms it" in reason
    reader.check(PLAN, checked(contradictions=[hit]), job="txt_" + "b" * 32)
    assert "another author" not in reader.denied(reader.offer()).split("\n")[2]


@pytest.mark.parametrize("cleared", [True, False])
def test_a_confirmed_change_clears_a_finding_with_nothing_left_to_compare(reader, cleared):  # noqa: F811
    hit = finding("narrows", "Add the monthly report.") | {"other_author": True}
    reader.check(PLAN, checked(contradictions=[hit]))
    left = checked(
        status="not_run", reason="no_owner_decisions", total=0, checked=0, complete=False
    ) | {"area": {"status": "ran" if cleared else "not_run", "reason": "", "compared": 0}}
    job = "txt_" + "b" * 32
    basis = {"owner": reader.owner, "token": "t" * 16, "covers": []}
    reader.check(PLAN, left, job=job, basis=basis)
    reader.read(PLAN, False, job)
    assert (reader.denied(reader.offer()) is None) is cleared


# --- The shared text ----------------------------------------------------------------


def test_the_shared_rules_state_each_rule():
    from tests.test_shared_tooling import ROOT

    rules = " ".join((ROOT / "AGENTS.md").read_text().split("# Kory Source rules")[1].split())
    plan = " ".join((ROOT / ".claude/skills/create-plan/SKILL.md").read_text().split())
    for text in (rules.lower(), plan.lower()):
        assert "never ask" in text and "never `personal`" in text
        assert "unsure" in text and "own answer" in text


def test_a_fault_in_the_look_at_a_save_loses_no_saved_rule(claude):  # noqa: F811
    file = claude.memory()
    (claude.root / HOOK).with_name("area_questions.py").write_text("raise RuntimeError('boom')\n")
    given = {"title": "Bake daily", "body": f"Bake.\nMemory file: {file.name}", "scope": "repo"}
    call = claude._server_tool("put_decision", given)
    done = claude.fire("PostToolUse", **call, tool_response=json.dumps(SAVED))
    assert done.returncode == 0 and "broke" in done.stderr
    assert Session.stop(claude, "I saved your rule for next time.") is None


def test_the_case_of_a_tool_name_does_not_matter(claude, tmp_path):  # noqa: F811
    personal = {"object": {"id": "dec_0123456789ab", "scope": "personal"}}
    given = {"title": "Bake daily", "body": "Bake."}
    call = claude._server_tool("put_decision", given)
    call["tool_name"] = call["tool_name"].replace("put_decision", "Put_Decision")
    assert "saved this decision as Personal" in finish(claude, call, personal)
    wrapped = {"tool_name": "Put_Decision", "server": "kory", "arguments": given}
    grok = Agent("grok", claude.root, tmp_path / "home")
    call = grok._tool("use_tool", wrapped)
    assert "saved this decision as Personal" in finish(grok, call, personal)
