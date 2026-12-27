"""The decision checks with the switch on: every conflict holds the work, as before it.

The rest of the suite tests the default, off. ``test_shared_text_checks_on.py`` has the hooks.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from mira import decision_checks
from mira.config import MiraConfig
from mira.llm.prompts.review import build_review_prompt, build_security_review_prompt
from mira.llm.response_parser import convert_to_review_comments, parse_llm_response
from mira.llm.tool_schemas import SUBMIT_REVIEW_TOOL, submit_review_tool
from mira.models import FileChangeType, FileDiff, HunkInfo
from mira.registry import check_override, screening
from mira.registry.guidance import review_instructions
from mira.registry.mcp import _tools
from mira.registry.review_decisions import _apply_owner, format_decisions, required_comments
from tests.screening_steps import ACCESS_RULE, LARGE, PROHIBITION, SMALL
from tests.test_contradiction_gate import (  # noqa: F401
    NARROW,
    OPERATOR,
    _agent,
    _approve,
    _claim,
    gate,
    seat,
)
from tests.test_registry_text_check import (  # noqa: F401
    CHILD,
    EXTRAS,
    MATCHING,
    OWNER,
    REQUEST,
    addition,
    complete,
    finish_scope,
    flag,
    prompt,
    record,
    reg,
    respond,
    reverse,
    split,
    start,
    submit_scope,
    tree,
)
from tests.test_required_decisions import DECISION, PILOT, _review, _row, _unrequested

SWITCH = "KORY_SOURCE_DECISION_CHECKS"
STEPS = [LARGE, SMALL, PROHIBITION, ACCESS_RULE, {**SMALL, "same_subject": False}]


@pytest.fixture(autouse=True)
def on(_decision_checks_off, monkeypatch):
    monkeypatch.setenv(SWITCH, "on")


@pytest.mark.parametrize(
    ("value", "expected"),
    [(None, True), ("", True), ("on", True), ("0", True), ("false", True)]
    + [("off", False), (" OFF ", False)],
)
def test_only_off_turns_the_checks_off(monkeypatch, value, expected):
    if value is None:
        monkeypatch.delenv(SWITCH)
    else:
        monkeypatch.setenv(SWITCH, value)
    assert decision_checks.on() is expected


@pytest.mark.parametrize("steps", [*STEPS, None])
def test_every_conflict_stops_until_it_is_settled(steps):
    protected = bool(steps) and steps is ACCESS_RULE
    assert screening.screen(steps).action == "stop"
    for answer in ("keep", "defer"):
        assert screening.screen(steps, answer=answer, related=answer).action == "stop"
    assert screening.screen(steps, replaced=True).action == "stop" or protected
    # The two ways past it never cover a protected rule.
    assert (screening.screen(steps, answer="supersede").action == "stop") is protected
    assert (screening.screen(steps, override=True).action == "stop") is protected


@pytest.mark.parametrize("steps", STEPS)
async def test_a_small_conflict_of_a_record_blocks_push(gate, seat, steps):  # noqa: F811
    seat.steps = steps
    await _approve(gate)
    out = await gate.put_object(_claim("sess-a", NARROW), _agent("agent-a"))
    assert [c["action"] for c in out["conflicts"]] == ["stop"]
    assert gate.session_conflicts("sess-a")["unresolved"] is True
    gate.resolve_conflict(out["object"]["id"], "defer", OPERATOR)
    assert gate.session_conflicts("sess-a")["unresolved"] is True
    gate.resolve_conflict(out["object"]["id"], "keep", OPERATOR)
    assert gate.session_conflicts("sess-a")["unresolved"] is False


async def test_a_conflict_linked_while_the_checks_were_off_blocks(gate, seat, monkeypatch):  # noqa: F811
    monkeypatch.setenv(SWITCH, "off")
    seat.steps = LARGE
    await _approve(gate)
    await gate.put_object(_claim("sess-a", NARROW), _agent("agent-a"))
    assert gate.session_conflicts("sess-a")["unresolved"] is False
    monkeypatch.setenv(SWITCH, "on")
    assert gate.session_conflicts("sess-a")["unresolved"] is True


@pytest.mark.parametrize(
    ("steps", "stopped"), [(SMALL, False), (LARGE, False), (ACCESS_RULE, True)]
)
async def test_turning_the_checks_off_releases_what_only_they_held(
    gate,  # noqa: F811
    seat,  # noqa: F811
    monkeypatch,
    steps,
    stopped,
):
    seat.steps = steps
    await _approve(gate)
    await gate.put_object(_claim("sess-a", NARROW), _agent("agent-a"))
    assert gate.session_conflicts("sess-a")["unresolved"] is True
    monkeypatch.setenv(SWITCH, "off")
    assert gate.session_conflicts("sess-a")["unresolved"] is stopped


async def test_a_conflict_from_before_the_upgrade_waits_for_screening(gate, seat):  # noqa: F811
    seat.steps = ACCESS_RULE
    await _approve(gate)
    await gate.put_object(_claim("sess-a", NARROW), _agent("agent-a"))
    assert gate.session_conflicts("sess-a")["unresolved"] is True
    gate.db.execute("DELETE FROM registry_conflict_screens")
    held = gate.session_conflicts("sess-a")
    assert held["unresolved"] is False
    assert [(c["action"], c["step"]) for c in held["conflicts"]] == [("ask", "not_screened")]


@pytest.mark.parametrize("switch", ["on", "off"])
@pytest.mark.parametrize(
    ("steps", "person", "held"),
    [(PROHIBITION, "own", False), (PROHIBITION, "other", True), (ACCESS_RULE, "own", True)],
)
async def test_accepting_the_words_elsewhere_releases_an_open_conflict(
    gate,  # noqa: F811
    seat,  # noqa: F811
    monkeypatch,
    switch,
    steps,
    person,
    held,
):
    seat.steps = steps
    await _approve(gate)
    out = await gate.put_object(_claim("sess-a", NARROW), _agent("agent-a"))
    [open_] = gate.session_conflicts("sess-a")["conflicts"]
    who = gate._whose(gate.get(out["object"]["id"])) if person == "own" else "someone.else"
    said = (open_["existing_id"], open_["new_clause"], "", who, "supersede", who, 1.0)
    monkeypatch.setenv(SWITCH, switch)
    assert gate.session_conflicts("sess-a")["unresolved"] is True
    screening.settle(gate.db, *said)
    assert gate.session_conflicts("sess-a")["unresolved"] is held


async def test_an_answered_conflict_that_still_holds_says_so(reg):  # noqa: F811
    await record(reg)

    async def check():
        job = start(reg)
        [item] = job["pending_work"]
        verdicts = dict.fromkeys(prompt(item)["decisions"], {**reverse(), "screening": ACCESS_RULE})
        done = complete(reg, job, [respond(item, verdicts)])
        [found] = done["decision_check"]["contradictions"]
        return found

    first = await check()
    assert (first["action"], first["answer"]) == ("stop", "")
    reg.resolve_conflict(first["conflict_id"], "defer", OWNER)
    again = await check()
    assert (again["action"], again["answer"]) == ("stop", "defer")


async def test_the_override_lets_a_screened_conflict_pass(gate, seat, monkeypatch):  # noqa: F811
    monkeypatch.setattr(gate, "_works_for", lambda *_: True)
    check_override.set_switch(gate.db, True, OWNER.sub, "dashboard")
    seat.steps = LARGE
    await _approve(gate)
    await gate.put_object(_claim("sess-a", NARROW), _agent("agent-a"))
    assert gate.session_conflicts("sess-a")["unresolved"] is True
    assert gate.session_conflicts("sess-a", person=OWNER.sub)["unresolved"] is False


async def test_a_text_is_compared_with_every_decision(reg):  # noqa: F811
    unrelated = [await record(reg, body=f"Paint door {n} green.") for n in range(40)]
    rule = await record(reg, body="Never delete backups after one day.")
    job = start(reg)
    items = list(job["pending_work"])
    while job["pending_work_remaining"]:
        pytest.fail("the synthetic decisions fit one page")
    seen = {key for item in items for key in prompt(item)["decisions"]}
    assert seen == {rule, *unrelated}
    clause = "Never delete backups after one day."
    small = reverse(existing=clause) | {"screening": SMALL}
    answers = [
        respond(
            i, {k: small if k == rule else {"relation": "none"} for k in prompt(i)["decisions"]}
        )
        for i in items
    ]
    check = complete(reg, job, answers)["decision_check"]
    assert [(c["decision_id"], c["action"]) for c in check["contradictions"]] == [(rule, "stop")]
    assert (check["checked"], check["total"], check["left_out"]) == (41, 41, 0)
    # Without a ticket the comparison with the request did not run, so nothing passed.
    assert (check["status"], check["reason"], check["complete"]) == ("not_run", "no_ticket", False)


def test_nothing_to_compare_is_not_a_pass(reg):  # noqa: F811
    check = start(reg)["decision_check"]
    assert (check["status"], check["reason"]) == ("not_run", "no_owner_decisions")


async def test_unrequested_work_is_a_finding(tree):  # noqa: F811
    asked = await record(tree, ticket=CHILD, body=REQUEST)
    job = submit_scope(tree, "\n".join([MATCHING, EXTRAS[0]]))
    compared, [item] = split(job)
    answers = [*compared, flag(item, addition(EXTRAS[0], source=asked))]
    check = finish_scope(tree, job, answers)["decision_check"]
    assert (check["status"], check["complete"]) == ("ran", True)
    [found] = check["contradictions"]
    assert (found["decision_id"], found["relation"]) == (asked, "unrequested")
    assert check["notes"] == []
    # Accepting the addition settles it, and what the owner did ask for stays in force.
    tree.resolve_conflict(found["conflict_id"], "supersede", OWNER)
    assert tree.get(asked)["status"] == "recorded"
    job = submit_scope(tree, "\n".join([MATCHING, EXTRAS[0], "Same plan, sent again."]))
    compared, [item] = split(job)
    answers = [*compared, flag(item, addition(EXTRAS[0], source=asked))]
    check = finish_scope(tree, job, answers)["decision_check"]
    assert check["contradictions"] == []
    assert [note["step"] for note in check["notes"]] == ["answered"]


@pytest.mark.parametrize("switch", ["on", "off"])
async def test_a_job_from_before_the_upgrade_follows_the_switch(tree, monkeypatch, switch):  # noqa: F811
    await record(tree, ticket=CHILD, body=REQUEST)
    job = submit_scope(tree, "\n".join([MATCHING, *EXTRAS]))
    [(encoded,)] = tree.db.execute("SELECT payload FROM registry_text_checks")
    old = {k: v for k, v in json.loads(encoded).items() if k not in ("strict", "checks_on")}
    tree.db.execute("UPDATE registry_text_checks SET payload = ?", (json.dumps(old),))
    monkeypatch.setenv(SWITCH, switch)
    compared, [item] = split(job)
    [asked] = prompt(item)["request"]
    flagged = flag(item, addition(EXTRAS[0], source=asked))
    check = finish_scope(tree, job, [*compared, flagged])["decision_check"]
    assert check["checks_on"] is (switch == "on")
    assert len(check["contradictions"]) == (switch == "on")


async def test_the_owners_override_still_compares_every_decision(reg):  # noqa: F811
    for n in range(30):
        await record(reg, body=f"Paint door {n} green.")
    rule = await record(reg)
    check_override.set_switch(reg.db, True, OWNER.sub, "dashboard")
    job = start(reg)
    [item] = job["pending_work"]
    shown = prompt(item)["decisions"]
    assert rule in shown and len(shown) == 31
    answers = {**dict.fromkeys(shown, {"relation": "none"}), rule: reverse()}
    check = complete(reg, job, [respond(item, answers)])["decision_check"]
    assert (check["contradictions"], check["complete"], check["left_out"]) == ([], True, 0)


def test_each_unapproved_change_of_a_review_is_a_blocker():
    rows = [{**_row(PILOT[0], DECISION), "screening": SMALL}, _unrequested(PILOT[1])]
    comments = required_comments(_review(*rows))
    assert [c.decision_id for c in comments] == [DECISION, ""]
    assert all(c.decision_required for c in comments)
    section, findings = format_decisions(_review(*rows))
    assert section.count("blocks the merge until settled") == 2 and findings.count("🛑") == 2
    # A check that stopped early may not have read the decision that asks for the behavior.
    assert len(required_comments(_review(*rows), finished=False)) == 1
    assert required_comments(_review(_unrequested(PILOT[1], requested=True))) == []


def test_the_owners_override_covers_their_pull_request(reg):  # noqa: F811
    reg.db.execute(
        "INSERT INTO registry_github_logins (person, github_login) VALUES (?, ?)",
        (OWNER.sub, "pat"),
    )
    check_override.set_switch(reg.db, True, OWNER.sub, "dashboard")
    rows = [
        {**_row("Small.", DECISION), "screening": SMALL},
        {**_row("Access.", "dec_access"), "screening": ACCESS_RULE},
        # Nothing says whether these two are protected rules.
        {**_row("Bare.", "dec_bare"), "screening": None},
        {**_row("Partial.", "dec_partial"), "screening": {**SMALL, "stakes": "money"}},
        _unrequested(PILOT[1]),
    ]
    payload = _review(*rows)
    meta = SimpleNamespace(author="pat", owner="example", repo="widget", number=7)
    _apply_owner(payload, reg, meta)
    left = [c.decision_id for c in required_comments(payload)]
    assert left == ["dec_access", "dec_bare", "dec_partial"]


def test_a_reviewer_may_ask_for_a_persons_decision():
    schema = json.dumps(submit_review_tool())
    assert "decision_required" in schema and "decision_required" not in json.dumps(
        SUBMIT_REVIEW_TOOL
    )
    hunk = HunkInfo(1, 5, 1, 5, "content")
    files = [FileDiff(path="a.py", change_type=FileChangeType.MODIFIED, hunks=[hunk])]
    for build in (build_review_prompt, build_security_review_prompt):
        assert "set `decision_required` to true" in build(files, MiraConfig())[0]["content"]
    comment = {
        "path": "a.py",
        "line": 1,
        "severity": "nitpick",
        "category": "other",
        "title": "Who may export?",
        "body": "A person must decide.",
        "confidence": 0.9,
        "existing_code": "not in the diff",
        "decision_required": True,
    }
    answer = parse_llm_response(
        json.dumps({"comments": [comment], "summary": "", "metadata": {"reviewed_files": 1}})
    )
    [kept] = convert_to_review_comments(answer, valid_paths={"a.py"}, diff_files=files)
    assert kept.decision_required


def test_the_instructions_say_what_blocks(monkeypatch):
    def texts():
        return review_instructions(), {t["name"]: t["description"] for t in _tools()}

    prompt_on, tools_on = texts()
    monkeypatch.setenv(SWITCH, "off")
    prompt_off, tools_off = texts()
    assert "Kory Source posts a required-decision Blocker" in prompt_on
    assert "This is a note. It never blocks, and it tells the agent to go on." in prompt_off
    assert "{{" not in prompt_on + prompt_off
    changed = {name for name in tools_on if tools_on[name] != tools_off[name]}
    assert changed == {"check_text_decisions", "session_conflicts"}
    assert "Never needed before work the owner asked for" in tools_off["check_text_decisions"]
    assert all(len(tools_on[name]) <= 2048 for name in changed)
