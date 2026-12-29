"""Which conflicts reach a person: a replay of the kinds of card people were shown."""

from __future__ import annotations

from pathlib import Path

import pytest

from mira.registry import screening, text_checks
from mira.registry.access import DENIED
from mira.registry.decision_evidence import Evidence
from mira.registry.model import Actor
from mira.registry.text_checks import submit
from tests.screening_steps import ACCESS_RULE, LARGE, PROHIBITION, SMALL
from tests.test_registry_text_check import (
    AGENT,
    CHILD,
    OTHER,
    OWNER,
    PLAN,
    RULE,
    SESSION,
    complete,
    finish_scope,
    prompt,
    record,
    reg,  # noqa: F401
    respond,
    reverse,
    submit_scope,
    tree,  # noqa: F401
)

ONE_TIME = {**LARGE, "standing_rule": False}
# What each card was about, the judge's answers, and what happens to it now.
CARDS = [
    ("two features that share a word", {**LARGE, "same_subject": False}, {}, "note"),
    ("an earlier tap that filed one ticket", ONE_TIME, {}, "note"),
    ("one approved merge read as a rule", ONE_TIME, {}, "note"),
    ("a one-time ban on this exact action", {**PROHIBITION, "standing_rule": False}, {}, "stop"),
    ("a detail added to an earlier answer", {**LARGE, "both_hold": True}, {}, "note"),
    ("a person's own newer word", LARGE, {"replaced": True}, "note"),
    ("a person's newer word against a prohibition", PROHIBITION, {"replaced": True}, "stop"),
    ("a person's newer word against an access rule", ACCESS_RULE, {"replaced": True}, "stop"),
    ("a choice that is easy to change back", SMALL, {}, "note"),
    ("a question answered before", LARGE, {"answer": "defer"}, "note"),
    ("a conflict the owner kept", LARGE, {"answer": "keep"}, "note"),
    ("a prohibition the owner then lifted", PROHIBITION, {"answer": "supersede"}, "note"),
    ("a change that costs money", LARGE, {}, "ask"),
    ("an action the owner prohibited", PROHIBITION, {}, "stop"),
    ("the same action after the owner kept it", PROHIBITION, {"answer": "keep"}, "stop"),
    ("the same action after the owner put it off", PROHIBITION, {"answer": "defer"}, "stop"),
    ("who may read a record", ACCESS_RULE, {}, "stop"),
    ("a key in a log", {**ACCESS_RULE, "protected": "secrets"}, {}, "stop"),
    ("a write to production", {**ACCESS_RULE, "protected": "production_data"}, {}, "stop"),
]


@pytest.mark.parametrize(("steps", "context", "action"), [card[1:] for card in CARDS])
def test_replay_of_the_card_kinds(steps, context, action):
    assert screening.screen(steps, **context).action == action


def test_a_conflict_nobody_screened_stops_nothing():
    assert screening.screen(None).action == "note"


@pytest.mark.parametrize("change", [{"protected": "other"}, {"stakes": "money"}, {"both_hold": 1}])
def test_an_invalid_answer_is_refused(change):
    with pytest.raises(ValueError, match="screening"):
        screening.read({**LARGE, **change})


def test_the_review_skill_has_the_same_steps():
    skill = Path(__file__).parent.parent / ".claude/skills/investigate/references"
    assert screening.STEPS in (skill / "review-verdicts.md").read_text()


async def _check(reg, steps, *, ticket="", **verdict):  # noqa: F811
    args = {"session": SESSION, "text": PLAN, "ticket": ticket}
    job = submit(reg, args, AGENT, Evidence(SESSION, OWNER.sub, ()), DENIED)
    [item] = job["pending_work"]
    answers = {
        key: {**reverse(), "screening": steps, **verdict}
        if shown == RULE
        else {"relation": "none", "confidence": 0.9}
        for key, shown in _shown(item).items()
    }
    return complete(reg, job, [respond(item, answers)])["decision_check"]


def _shown(item) -> dict[str, str]:
    return {
        key: next(text for text in (RULE, "Backups go after one day.") if text in str(value))
        for key, value in prompt(item)["decisions"].items()
    }


async def test_an_answered_conflict_does_not_come_back(reg):  # noqa: F811
    await record(reg)
    [found] = (await _check(reg, LARGE))["contradictions"]
    assert found["action"] == "ask"
    reg.resolve_conflict(found["conflict_id"], "defer", OWNER)
    again = await _check(reg, LARGE)
    assert again["contradictions"] == []
    assert [note["step"] for note in again["notes"]] == ["answered"]


async def test_other_words_on_the_same_ticket_are_a_new_question(reg):  # noqa: F811
    old = await record(reg)
    said = (old, "Delete the archive.", "ENG-7", OWNER.sub)
    screening.settle(reg.db, *said, "defer", OWNER.sub, 1.0)
    [found] = (await _check(reg, LARGE, ticket="ENG-7"))["contradictions"]
    assert (found["action"], found["answer"]) == ("ask", "")


async def test_a_newer_record_settles_the_older_one_and_replaces_nothing(reg):  # noqa: F811
    """A model judged that they clash. Only a person marks a decision as replaced."""
    old = await record(reg)
    new = await record(reg, body="Backups go after one day.")
    judged = {**reverse(), "existing_id": old, "screening": LARGE}
    assert reg._screened(new, judged) == ("note", "newer_word")
    assert [reg.get(key)["status"] for key in (old, new)] == ["recorded", "recorded"]


@pytest.mark.parametrize(
    ("switch", "steps", "asked"),
    [("off", LARGE, True), ("off", SMALL, False), ("on", LARGE, True), ("on", SMALL, False)],
)
async def test_the_settlement_judge_reads_only_what_would_reach_a_person(
    tree,  # noqa: F811
    monkeypatch,
    switch,
    steps,
    asked,
):
    monkeypatch.setenv("KORY_SOURCE_DECISION_CHECKS", switch)
    old = await record(tree)
    newer = await record(tree, body="Backups go after one day.", ticket=CHILD)
    job = submit_scope(tree, PLAN)
    settlements = 0
    while job["state"] != "succeeded":
        [item, *_] = job["pending_work"]
        shown = prompt(item)
        if item["work_id"].endswith("_t"):
            settlements += 1
            clause = "Backups go after one day."
            answer = {"settled_by": [{"decision_id": newer, "clause": clause}]}
        elif "request" in shown:
            answer = {"additions": []}
        else:
            answer = {key: {"relation": "none", "confidence": 0.9} for key in shown["decisions"]}
            if old in answer:
                answer[old] = {**reverse(), "screening": steps}
        job = finish_scope(tree, job, [respond(item, answer)])
    check = job["decision_check"]
    assert check["contradictions"] == []
    assert settlements == asked
    assert [row["settled_by"] for row in check.get("settled", [])] == [[newer]] * asked
    assert len(check["notes"]) == (not asked)


def _twice(monkeypatch, end=""):
    """Compare the submitted text as two parts. Decisions keep their own parts."""
    parts = text_checks._parts

    def split(text, size, overlap=0):
        return [text, text + end] if text == PLAN else parts(text, size, overlap)

    monkeypatch.setattr(text_checks, "_parts", split)


def _judged(reg, job, screenings):  # noqa: F811
    """Answer the comparisons. ``screenings``: the steps for each task that shows the rule."""
    left = iter(screenings)
    answers = []
    for item in job["pending_work"]:
        shown = prompt(item)
        if "request" in shown:
            answers.append(respond(item, {"additions": []}))
            continue
        marks = {}
        for key, words in shown["decisions"].items():
            marks[key] = {"relation": "none", "confidence": 0.9}
            if RULE in str(words):
                marks[key] = {**reverse(), "screening": next(left)}
        answers.append(respond(item, marks))
    return finish_scope(reg, job, answers)


def _settled(reg, job, newer=""):  # noqa: F811
    """Answer the follow-up tasks: ``newer`` settles each clash, or nothing does."""
    clause = "Backups go after one day."
    found = [{"decision_id": newer, "clause": clause}] if newer else []
    while job["state"] != "succeeded":
        [item, *_] = job["pending_work"]
        assert item["work_id"].endswith("_t")
        job = finish_scope(reg, job, [respond(item, {"settled_by": found})])
    return job["decision_check"]


@pytest.mark.parametrize("switch", ["off", "on"])
@pytest.mark.parametrize("settles", [True, False])
@pytest.mark.parametrize(
    ("steps", "step"), [(ACCESS_RULE, "access_control"), (PROHIBITION, "prohibition")]
)
async def test_a_newer_ruling_on_the_same_ticket_settles_a_stop(
    tree,  # noqa: F811
    monkeypatch,
    switch,
    settles,
    steps,
    step,
):
    """dec_75eadc9883e7: the owner's own newer words, quoted by the judge, settle any clash."""
    monkeypatch.setenv("KORY_SOURCE_DECISION_CHECKS", switch)
    await record(tree)
    newer = await record(tree, body="Backups go after one day.", ticket=CHILD)
    job = _judged(tree, submit_scope(tree, PLAN), [steps])
    check = _settled(tree, job, newer if settles else "")
    stops = [(found["action"], found["step"]) for found in check["contradictions"]]
    assert stops == ([] if settles else [("stop", step if switch == "off" else stops[0][1])])
    assert [row["settled_by"] for row in check.get("settled", [])] == [[newer]] * settles


@pytest.mark.parametrize("switch", ["off", "on"])
@pytest.mark.parametrize("order", [(ACCESS_RULE, LARGE), (LARGE, ACCESS_RULE)])
async def test_the_strictest_answer_about_repeated_words_counts(
    tree,  # noqa: F811
    monkeypatch,
    switch,
    order,
):
    """Two tasks can show the same words. Neither answer hides the other."""
    monkeypatch.setenv("KORY_SOURCE_DECISION_CHECKS", switch)
    _twice(monkeypatch)
    await record(tree)
    await record(tree, body="Backups go after one day.", ticket=CHILD)
    check = _settled(tree, _judged(tree, submit_scope(tree, PLAN), order))
    [found] = check["contradictions"]
    assert (found["action"], found["step"]) == ("stop", "access_control")
    assert "settled" not in check


@pytest.mark.parametrize("switch", ["off", "on"])
async def test_an_accepted_clash_needs_no_settlement_judge(tree, monkeypatch, switch):  # noqa: F811
    monkeypatch.setenv("KORY_SOURCE_DECISION_CHECKS", switch)
    old = await record(tree)
    await record(tree, body="Backups go after one day.", ticket=CHILD)
    said = (old, reverse()["new_clause"], CHILD, OWNER.sub)
    screening.settle(tree.db, *said, "supersede", OWNER.sub, 1.0)
    done = _judged(tree, submit_scope(tree, PLAN), [LARGE])
    assert done["state"] == "succeeded"
    check = done["decision_check"]
    assert (check["contradictions"], [note["step"] for note in check["notes"]]) == (
        [],
        ["answered"],
    )


@pytest.mark.parametrize("switch", ["off", "on"])
@pytest.mark.parametrize("failed", [False, True])
async def test_accepting_a_clash_releases_its_open_settlement_task(
    tree,  # noqa: F811
    monkeypatch,
    switch,
    failed,
):
    monkeypatch.setenv("KORY_SOURCE_DECISION_CHECKS", switch)
    _twice(monkeypatch, " Again.")
    old = await record(tree)
    await record(tree, body="Backups go after one day.", ticket=CHILD)
    job = _judged(tree, submit_scope(tree, PLAN), [LARGE, LARGE])
    assert len(job["pending_work"]) == 2
    if failed:  # A follow-up that failed no longer counts either.
        gone = {"work_id": job["pending_work"][0]["work_id"], "error": "timeout"}
        assert len(finish_scope(tree, job, [gone])["pending_work"]) == 1
    said = (old, reverse()["new_clause"], CHILD, OWNER.sub)
    screening.settle(tree.db, *said, "supersede", OWNER.sub, 1.0)
    done = finish_scope(tree, job, [])
    assert done["state"] == "succeeded"
    check = done["decision_check"]
    assert (check["contradictions"], check["complete"]) == ([], True)
    assert [note["step"] for note in check["notes"]] == ["answered"]


async def test_a_clash_nobody_screened_holds_until_it_is_settled(tree, monkeypatch):  # noqa: F811
    monkeypatch.setenv("KORY_SOURCE_DECISION_CHECKS", "on")
    # The judge gets no second try at the steps it left out.
    monkeypatch.setattr(text_checks, "MAX_RETRIES", 0)
    await record(tree)
    await record(tree, body="Backups go after one day.", ticket=CHILD)
    check = _settled(tree, _judged(tree, submit_scope(tree, PLAN), [None]))
    assert [found["action"] for found in check["contradictions"]] == ["stop"]
    assert "settled" not in check


async def test_settlement_tasks_are_built_once_until_a_comparison_changes(
    tree,  # noqa: F811
    monkeypatch,
):
    built = []
    build = text_checks._settlement_items

    def counted(*args):
        tasks = build(*args)
        built.append(len(tasks))
        return tasks

    monkeypatch.setattr(text_checks, "_settlement_items", counted)
    _twice(monkeypatch, " Again.")
    clause = "Backups go after one day."
    await record(tree)
    newer = await record(tree, body=clause, ticket=CHILD)
    job = submit_scope(tree, PLAN)
    base = [item for item in job["pending_work"] if "decisions" in prompt(item)]
    failed = {"work_id": base[1]["work_id"], "error": "timeout"}
    scope = [respond(i, {"additions": []}) for i in job["pending_work"] if i not in base]

    def verdict(item):
        rows = prompt(item)["decisions"].items()
        none = {"relation": "none", "confidence": 0.9}
        return respond(
            item,
            {k: {**reverse(), "screening": LARGE} if RULE in str(v) else none for k, v in rows},
        )

    finish_scope(tree, job, scope)
    built.clear()
    finish_scope(tree, job, [])  # Comparisons are open: that there is no task yet is kept too.
    assert built == []
    job = finish_scope(tree, job, [verdict(base[0]), failed])
    assert len(job["pending_work"]) == 1
    built.clear()
    job = finish_scope(tree, job, [])
    assert built == []
    job = finish_scope(tree, job, [verdict(base[1])])  # The failed comparison is corrected.
    assert built == [2]
    support = {"settled_by": [{"decision_id": newer, "clause": clause}]}
    while job["state"] != "succeeded":
        job = finish_scope(tree, job, [respond(job["pending_work"][0], support)])
    assert built == [2]
    check = job["decision_check"]
    assert (check["contradictions"], len(check["settled"])) == ([], 1)


async def test_an_agent_cannot_answer_a_conflict(reg):  # noqa: F811
    await record(reg)
    [found] = (await _check(reg, LARGE))["contradictions"]
    with pytest.raises(Exception, match="person"):
        reg.resolve_conflict(found["conflict_id"], "supersede", Actor("agent", "worker"))
    with pytest.raises(Exception, match="only the person whose work"):
        reg.resolve_conflict(found["conflict_id"], "defer", OTHER)
    assert screening.question(reg.db, found["conflict_id"])["choice"] == ""


async def test_an_answer_covers_only_its_own_prohibition(reg):  # noqa: F811
    await record(reg)
    [found] = (await _check(reg, PROHIBITION, ticket="ENG-7"))["contradictions"]
    reg.resolve_conflict(found["conflict_id"], "supersede", OWNER)
    said = screening.answered(reg.db, found["decision_id"], PLAN, OWNER.sub)
    other = screening.answered(reg.db, found["decision_id"], "Drop the archive.", OWNER.sub)
    assert (said, other) == ("supersede", "")


def test_accepting_added_work_settles_no_contradiction(reg):  # noqa: F811
    """The same words can be both. Accepting them as added work lifts no prohibition."""
    said = ("dec_1", PLAN, "ENG-7", OWNER.sub)
    contradiction = screening.open_question(reg.db, *said, 1.0, "reverses")
    added = screening.open_question(reg.db, *said, 1.0, "unrequested")
    assert contradiction != added
    screening.answer(reg.db, added, "supersede", OWNER.sub, 2.0)
    found = screening.answered(reg.db, "dec_1", PLAN, OWNER.sub)
    assert found == ""
    assert screening.screen(PROHIBITION, answer=found).action == "stop"
    accepted = screening.answered(reg.db, "dec_1", PLAN, OWNER.sub, relation="unrequested")
    assert accepted == "supersede"


async def test_an_answer_for_unattributed_work_stays_with_its_record(reg):  # noqa: F811
    """Two agents nobody can name are not one person."""

    async def judge(new, existing):
        clauses = {"new_clause": "Delete", "existing_clause": "Never delete"}
        return {"relation": "reverses", **clauses, "confidence": 0.9, "screening": LARGE}

    await record(reg, body="Never delete backups after one day.")
    reg.judge = judge
    nobody = Actor("agent", "worker")
    first = await record(reg, "session-1", author=nobody, body="Delete backups at noon.")
    assert reg._people_of(reg.get(first)) == []
    reg.resolve_conflict(first, "defer", OWNER)
    second = await record(reg, "session-2", author=nobody, body="Delete backups at night.")
    [conflict] = reg.session_conflicts("session-2")["conflicts"]
    assert (conflict["object_id"], conflict["action"]) == (second, "ask")


def test_an_answer_covers_only_that_persons_work(reg):  # noqa: F811
    asked = {
        person: screening.open_question(reg.db, "dec_1", PLAN, "ENG-7", person, 1.0)
        for person in (OWNER.sub, OTHER.sub)
    }
    assert len(set(asked.values())) == 2
    screening.answer(reg.db, asked[OTHER.sub], "supersede", OTHER.sub, 2.0)
    assert screening.answered(reg.db, "dec_1", PLAN, OWNER.sub) == ""
    assert screening.answered(reg.db, "dec_1", PLAN, "") == ""
    nobody = screening.open_question(reg.db, "dec_1", PLAN, "ENG-7", "", 1.0)
    screening.answer(reg.db, nobody, "supersede", OTHER.sub, 2.0)
    for person in (OWNER.sub, ""):
        assert screening.answered(reg.db, "dec_1", PLAN, person) == ""
    said = screening.answered(reg.db, "dec_1", PLAN, OTHER.sub.upper())
    assert said == "supersede"


@pytest.mark.parametrize("switch", ["off", "on"])
@pytest.mark.parametrize("steps", [None, {**LARGE, "stakes": "money"}])
async def test_a_clash_the_judge_never_screens_is_kept(reg, monkeypatch, switch, steps):  # noqa: F811
    monkeypatch.setenv("KORY_SOURCE_DECISION_CHECKS", switch)
    old = await record(reg)
    args = {"session": SESSION, "text": PLAN, "ticket": ""}
    job = submit(reg, args, AGENT, Evidence(SESSION, OWNER.sub, ()), DENIED)
    faults = 0
    while job["state"] != "succeeded":
        [item] = job["pending_work"]
        faults += '"screening"' in item.get("fault", "")
        job = complete(reg, job, [respond(item, {old: {**reverse(), "screening": steps}})])
    assert faults == text_checks.MAX_RETRIES
    check = job["decision_check"]
    assert check["complete"] is False
    kept, other = ("contradictions", "notes") if switch == "on" else ("notes", "contradictions")
    assert [row["decision_id"] for row in check[kept]] == [old] and check[other] == []


async def test_an_answer_that_cannot_be_saved_replaces_nothing(reg, monkeypatch):  # noqa: F811
    """The lock is one transaction, and the replacement joins it."""
    old = await record(reg)
    [found] = (await _check(reg, LARGE))["contradictions"]

    def broken(*_):
        assert reg.get(old)["status"] == "superseded"
        raise RuntimeError("the database went away")

    monkeypatch.setattr(screening, "answer", broken)
    with pytest.raises(RuntimeError, match="went away"):
        reg.resolve_conflict(found["conflict_id"], "supersede", OWNER)
    assert reg.get(old)["status"] == "recorded"
    assert screening.question(reg.db, found["conflict_id"])["choice"] == ""


def test_an_answer_names_a_resource_in_its_exact_case(reg):  # noqa: F811
    screening.settle(
        reg.db, "dec_a", "Delete bucket Alpha.", "", OWNER.sub, "supersede", OWNER.sub, 1.0
    )
    said = [
        screening.answered(reg.db, "dec_a", words, OWNER.sub)
        for words in ("Delete  bucket Alpha.", "Delete bucket alpha.")
    ]
    assert said == ["supersede", ""]


@pytest.mark.parametrize("undated", ["old", "new"])
async def test_a_ruling_without_a_date_settles_nothing(reg, undated):  # noqa: F811
    old = await record(reg)
    new = await record(reg, body="Backups go after one day.")
    key = {"old": old, "new": new}[undated]
    reg.db.execute("UPDATE registry_decisions SET decided_at = 0 WHERE id = ?", (key,))
    judged = {**reverse(), "existing_id": old, "screening": LARGE}
    assert reg._screened(new, judged) == ("ask", "large")


def test_a_stored_result_without_notes_keeps_its_shape():
    """The hook counts a result from before the switch by its missing ``notes``."""
    lists = {"contradictions": [], "agent_requirements": []}
    before = text_checks._result_page("txt_1", {"status": "ran", **lists}, 0, None)
    assert "notes" not in before["decision_check"] and "notes_remaining" not in before
    now = text_checks._result_page("txt_1", {"notes": [], "checks_on": False, **lists}, 0, None)
    assert now["decision_check"]["notes"] == [] and now["notes_remaining"] == 0


async def test_a_ticket_with_line_breaks_writes_one_log_line(reg, caplog):  # noqa: F811
    caplog.set_level("INFO", logger=text_checks.logger.name)
    await record(reg)
    await _check(reg, LARGE, ticket="ENG-7\ntext check session=forged")
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("text check")]
    assert lines and all("\n" not in line for line in lines)


@pytest.mark.parametrize("later", ["{}", "the other one", "no conflict"])
async def test_a_retry_that_leaves_out_a_clash_keeps_its_fault(reg, monkeypatch, later):  # noqa: F811
    monkeypatch.setenv("KORY_SOURCE_DECISION_CHECKS", "on")
    old = await record(reg)
    other = await record(reg, body="Backups go after one day.")
    args = {"session": SESSION, "text": PLAN, "ticket": ""}
    job = submit(reg, args, AGENT, Evidence(SESSION, OWNER.sub, ()), DENIED)
    bare = {key: value for key, value in reverse().items() if key != "screening"}
    none = {"relation": "none", "confidence": 0.9}
    [item] = job["pending_work"]
    job = complete(reg, job, [respond(item, {old: bare, other: {"relation": "odd"}})])
    given = {"{}": {}, "the other one": {other: none}, "no conflict": {old: none, other: none}}
    [item] = job["pending_work"]
    job = complete(reg, job, [respond(item, given[later])])
    if later == "no conflict":
        assert job["state"] == "succeeded" and job["decision_check"]["contradictions"] == []
        return
    [item] = job["pending_work"]
    assert f'{old}: "screening" is missing or not valid' in item["fault"]
