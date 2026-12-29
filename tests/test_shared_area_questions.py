"""The shared hook on a decision's scope and on a change to another author's area.

Every person, id and statement here is synthetic.
"""

from __future__ import annotations

import json

import pytest

from tests.test_shared_text_checks import (  # noqa: F401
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

HELD = "chl_" + "a" * 32
SAVED = {"object": {"id": "dec_0123456789ab", "scope": "repo"}}
OTHER = "chl_" + "b" * 32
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


def hold(agent, state: str = "ask_person", held: str = HELD, changes=(RULE,), **given) -> str:
    put(agent, {"id": held, "saved": False, "challenge": "compare"}, scope="repo", **given)
    if state != "ask_person":
        return ""
    call = agent._server_tool("complete_text_decision_check", {"job_id": held, "answers": []})
    rows = [{"decision_id": decision, "author": "alex@example.com"} for decision in changes]
    reply = {"id": held, "saved": False, "challenge": "ask_person", "changes": rows}
    return finish(agent, call, reply)


def override(agent, choice: str = "supersede", held: str = HELD) -> dict:
    return agent._server_tool("resolve_conflict", {"id": held, "choice": choice})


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


@pytest.mark.parametrize(
    ("question", "labels"),
    [
        ("Which account should the report use?", ("Personal", "Organization")),
        ("Should this rule apply on Sundays?", ("Yes", "No")),
        ("Which decision do you want to keep?", ("Personal bests stay", "Everyone sees ranks")),
        ("Where does the rule for the token go?", ("Repository", "Organization")),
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


# --- Only the person's own answer confirms an override ------------------------------


def test_an_override_waits_for_the_persons_answer(reader):  # noqa: F811
    assert HELD in hold(reader)
    assert "Only the person's own answer" in reader.denied(override(reader))
    assert reader.denied(override(reader, "keep")) is None
    assert reader.denied(override(reader, "defer")) is None
    asked = reader.ask(f"Apply it to everyone? It replaces {RULE} by Alex.", "Yes", "No")
    reader.answer(asked, "Yes")
    assert reader.denied(override(reader)) is None


def test_an_earlier_answer_does_not_confirm(claude):  # noqa: F811
    claude.answer(claude.ask(f"Bake bread despite {RULE}?", "Yes", "No"), "Yes")
    hold(claude)
    assert claude.denied(override(claude))


@pytest.mark.parametrize(
    "prompt", ["Yes, apply it.", "<task-notification>done</task-notification>"]
)
def test_only_a_message_that_someone_wrote_can_confirm(claude, prompt):  # noqa: F811
    hold(claude)
    claude.stop(f"May I change {RULE} by Alex? Nothing is saved yet.")
    claude.fire("UserPromptSubmit", prompt=prompt)
    assert (claude.denied(override(claude)) is None) is prompt.startswith("Yes")


@pytest.mark.parametrize("by", ["held id", "decision id", "title"])
def test_an_answer_confirms_only_the_save_it_was_about(reader, by):  # noqa: F811
    hold(reader, title="Bake daily during an outage")
    hold(reader, held=OTHER, changes=("dec_00000000bbbb",), title="Print labels on paper")
    named = {"held id": HELD, "decision id": RULE, "title": "bake daily  during an Outage"}[by]
    # An answer to a question about neither confirms neither.
    reader.answer(reader.ask("Which bread do you like?", "Rye", "Wheat"), "Rye")
    assert reader.denied(override(reader)) and reader.denied(override(reader, held=OTHER))
    reader.answer(reader.ask(f"Apply this for everyone: {named}?", "Yes", "No"), "Yes")
    assert reader.denied(override(reader)) is None
    assert reader.denied(override(reader, held=OTHER))


def test_a_decision_that_two_saves_change_does_not_tell_which(claude):  # noqa: F811
    hold(claude)
    hold(claude, held=OTHER)
    claude.answer(claude.ask(f"Change {RULE}?", "Yes", "No"), "Yes")
    assert claude.denied(override(claude)) and claude.denied(override(claude, held=OTHER))
    claude.answer(claude.ask(f"Change {RULE} with {OTHER}?", "Yes", "No"), "Yes")
    assert claude.denied(override(claude))
    assert claude.denied(override(claude, held=OTHER)) is None


def test_a_shared_title_does_not_tell_which(claude):  # noqa: F811
    title = "Bake daily during an outage"
    hold(claude, title=title)
    told = hold(claude, held=OTHER, title=title)
    assert OTHER in told and RULE not in told
    claude.answer(claude.ask(f"Apply {title}?", "Yes", "No"), "Yes")
    assert claude.denied(override(claude)) and claude.denied(override(claude, held=OTHER))
    claude.answer(claude.ask(f"Apply {title} ({OTHER})?", "Yes", "No"), "Yes")
    assert claude.denied(override(claude))
    assert claude.denied(override(claude, held=OTHER)) is None


def test_one_question_can_name_two_saves_in_different_ways(claude):  # noqa: F811
    hold(claude)
    hold(claude, held=OTHER, changes=("dec_00000000bbbb",))
    asked = claude.ask(f"Apply {HELD}, and replace dec_00000000bbbb?", "Yes", "No")
    claude.answer(asked, "Yes")
    assert claude.denied(override(claude)) is None
    assert claude.denied(override(claude, held=OTHER)) is None


def test_only_the_latest_reply_counts(claude):  # noqa: F811
    hold(claude)
    hold(claude, held=OTHER, changes=("dec_00000000bbbb",))
    claude.stop(f"May I apply {HELD}?")
    claude.stop(f"May I apply {OTHER}?", again=True)
    claude.fire("UserPromptSubmit", prompt="Yes.")
    assert claude.denied(override(claude))
    assert claude.denied(override(claude, held=OTHER)) is None


@pytest.mark.parametrize("answered", ["bread", "save"])
def test_an_answer_counts_for_its_own_question(claude, answered):  # noqa: F811
    hold(claude)
    options = [{"label": "Yes"}, {"label": f"Not {HELD}"}]
    bread = {"question": "Do you like rye?", "options": options}
    save = {"question": f"Apply {HELD}?", "options": options}
    tool = claude._tool("AskUserQuestion", {"questions": [bread, save]})
    picked = {"bread": bread, "save": save}[answered]["question"]
    reply = {"questions": [bread, save], "answers": {picked: "Yes"}}
    claude.fire("PostToolUse", **tool, tool_response=reply)
    assert (claude.denied(override(claude)) is None) is (answered == "save")


def test_an_unrelated_message_confirms_nothing(claude):  # noqa: F811
    hold(claude)
    hold(claude, held=OTHER, changes=("dec_00000000bbbb",))
    claude.fire("UserPromptSubmit", prompt="Please fix the footer too.")
    assert claude.denied(override(claude)) and claude.denied(override(claude, held=OTHER))
    # A reply about one of them, and then the person's message.
    claude.stop(f"Nothing is saved yet. May I change {RULE}?")
    claude.fire("UserPromptSubmit", prompt="Yes, do.")
    assert claude.denied(override(claude)) is None
    assert claude.denied(override(claude, held=OTHER))
    claude.fire("UserPromptSubmit", prompt=f"Also apply {OTHER}.")
    assert claude.denied(override(claude, held=OTHER)) is None


def test_an_unattended_answer_does_not_confirm(claude):  # noqa: F811
    hold(claude)
    asked = claude.ask(f"Apply it to everyone, over {RULE}?", "Yes", "No")
    claude.answer(asked, "Yes", note="unattended: not the owner")
    assert claude.denied(override(claude))


def test_what_the_hook_did_not_see_refuses_nothing(claude):  # noqa: F811
    assert claude.denied(override(claude)) is None
    ordinary = claude._server_tool("resolve_conflict", {"id": "rel_1", "choice": "supersede"})
    hold(claude)
    assert claude.denied(ordinary) is None


# --- No answer saves nothing, and the agent says so -----------------------------------


@pytest.mark.parametrize("state", ["ask_person", "compare"])
def test_an_open_question_holds_no_turn(reader, state):  # noqa: F811
    told = hold(reader, state)
    assert ("say plainly that nothing is saved" in told) is (state == "ask_person")
    assert reader.stop("Done.") is None


def test_a_held_save_is_no_saved_rule(claude):  # noqa: F811
    hold(claude)
    assert claude.stop("I saved your rule for next time.")


@pytest.mark.parametrize("last", ["comparison", "answer"])
def test_a_held_save_counts_once_it_is_stored(reader, last):  # noqa: F811
    file = reader.memory()
    hold(
        reader,
        "compare" if last == "comparison" else "ask_person",
        body=f"Bake.\nMemory file: {file.name}",
    )
    if last == "comparison":
        call = reader._server_tool("complete_text_decision_check", {"job_id": HELD, "answers": []})
        finish(reader, call, {"saved": True, "challenge": "no_change", **SAVED})
    else:
        finish(reader, override(reader), {"saved": True, "challenge": "confirmed", **SAVED})
    assert reader.stop("I saved your rule for next time.") is None


def test_a_memory_waits_with_its_held_save(claude):  # noqa: F811
    file = claude.memory()
    hold(claude, body=f"Bake.\nMemory file: {file.name}")
    assert claude.stop("Done.") is None
    claude.prompt()
    call = override(claude, "keep")
    finish(claude, call, {"id": HELD, "saved": False, "challenge": "dropped"})
    # The person does not want the rule, so nobody asks for its record.
    assert claude.stop("Dropped.") is None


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
