"""Which conflicts reach a person: a replay of the kinds of card people were shown."""

from __future__ import annotations

from pathlib import Path

import pytest

from mira.registry import check_override, screening
from mira.registry.access import DENIED
from mira.registry.decision_evidence import Evidence
from mira.registry.model import Actor
from mira.registry.text_checks import submit
from tests.screening_steps import ACCESS_RULE, LARGE, PROHIBITION, SMALL
from tests.test_registry_text_check import (
    AGENT,
    OTHER,
    OWNER,
    PLAN,
    RULE,
    SESSION,
    complete,
    prompt,
    record,
    reg,  # noqa: F401
    respond,
    reverse,
)

ONE_TIME = {**LARGE, "standing_rule": False}
# What each card was about, the judge's answers, and what happens to it now.
CARDS = [
    ("two features that share a word", {**LARGE, "same_subject": False}, {}, "note"),
    ("an earlier tap that filed one ticket", ONE_TIME, {}, "note"),
    ("one approved merge read as a rule", {**PROHIBITION, "standing_rule": False}, {}, "note"),
    ("a detail added to an earlier answer", {**LARGE, "both_hold": True}, {}, "note"),
    ("a person's own newer word", LARGE, {"replaced": True}, "note"),
    ("a choice that is easy to change back", SMALL, {}, "note"),
    ("a question answered before", LARGE, {"answer": "defer"}, "note"),
    ("the same question in other words on the ticket", LARGE, {"related": "defer"}, "note"),
    ("a conflict the owner kept", LARGE, {"answer": "keep"}, "note"),
    ("a prohibition the owner then lifted", PROHIBITION, {"answer": "supersede"}, "note"),
    ("a change that costs money", LARGE, {}, "ask"),
    ("an action the owner prohibited", PROHIBITION, {}, "stop"),
    ("the same action after the owner kept it", PROHIBITION, {"answer": "keep"}, "stop"),
    ("the same action after the owner put it off", PROHIBITION, {"answer": "defer"}, "stop"),
    ("another action after one was allowed", PROHIBITION, {"related": "supersede"}, "stop"),
    ("who may read a record", ACCESS_RULE, {}, "stop"),
    ("a key in a log", {**ACCESS_RULE, "protected": "secrets"}, {}, "stop"),
    ("a write to production", {**ACCESS_RULE, "protected": "production_data"}, {}, "stop"),
]


@pytest.mark.parametrize(("steps", "context", "action"), [card[1:] for card in CARDS])
def test_replay_of_the_card_kinds(steps, context, action):
    assert screening.screen(steps, **context).action == action


@pytest.mark.parametrize("steps", [card[1] for card in CARDS])
def test_the_override_passes_everything_but_a_protected_rule(steps):
    protected = steps["protected"] != "none"
    assert (screening.screen(steps, override=True).action == "stop") is protected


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


async def test_a_newer_record_settles_the_older_one_and_replaces_nothing(reg):  # noqa: F811
    """A model judged that they clash. Only a person marks a decision as replaced."""
    old = await record(reg)
    new = await record(reg, body="Backups go after one day.")
    judged = {**reverse(), "existing_id": old, "screening": LARGE}
    assert reg._screened(new, judged) == ("note", "newer_word")
    assert [reg.get(key)["status"] for key in (old, new)] == ["recorded", "recorded"]


@pytest.mark.parametrize("switch", ["off", "on"])
@pytest.mark.parametrize(
    ("steps", "found"), [(LARGE, []), (PROHIBITION, ["stop"]), (ACCESS_RULE, ["stop"])]
)
async def test_a_newer_word_settles_no_protected_rule(
    reg,  # noqa: F811
    monkeypatch,
    steps,
    found,
    switch,
):
    monkeypatch.setenv("KORY_SOURCE_DECISION_CHECKS", switch)
    await record(reg)
    newer = await record(reg, body="Backups go after one day.", ticket="ENG-7")
    check = await _check(reg, steps, newer_id=newer, ticket="eng-7")
    assert [row["action"] for row in check["contradictions"]] == found
    assert ("newer_word" in [note["step"] for note in check["notes"]]) is (not found)
    # Together with the owner's override it still passes no protected rule.
    check_override.set_switch(reg.db, True, OWNER.sub, "dashboard")
    check = await _check(reg, steps, newer_id=newer, ticket="eng-7")
    protected = steps is ACCESS_RULE
    assert [row["action"] for row in check["contradictions"]] == (["stop"] if protected else [])


async def test_a_persons_newest_word_wins(reg):  # noqa: F811
    older = await record(reg)
    newer = await record(reg, body="Backups go after one day.", ticket="ENG-7")
    # On another ticket, or on none, it settles nothing.
    for ticket in ("ENG-8", ""):
        [found] = (await _check(reg, LARGE, newer_id=newer, ticket=ticket))["contradictions"]
        assert found["decision_id"] == older
    check = await _check(reg, LARGE, newer_id=newer, ticket="ENG-7")
    assert check["contradictions"] == []
    assert [note["step"] for note in check["notes"]] == ["newer_word"]
    # A judge's reading of an optional check changes no record.
    assert reg.get(older)["status"] == "recorded"
    assert reg.get(newer)["status"] == "recorded"


async def test_a_newer_word_counts_from_any_batch_and_copy(reg, monkeypatch):  # noqa: F811
    # With the checks on the oldest copy of a statement stands for all of them.
    monkeypatch.setenv("KORY_SOURCE_DECISION_CHECKS", "on")
    monkeypatch.setattr("mira.registry.text_checks._DECISION_BATCH_BYTES", 40)
    old = await record(reg)
    other = await record(reg, body="Backups go after one day.", ticket="ENG-8")
    newer = await record(reg, body="Backups go after one day.", ticket="ENG-7")
    args = {"session": SESSION, "text": PLAN, "ticket": "ENG-7"}
    job = submit(reg, args, AGENT, Evidence(SESSION, OWNER.sub, ()), DENIED)
    batches = {}
    while job["state"] != "succeeded":
        [item, *_] = job["pending_work"]
        shown = prompt(item)
        batches[tuple(shown["decisions"])] = shown
        # Every comparison shows this ticket's own decision, and no other copy of it.
        assert list(shown["replacements"]) == [newer]
        assert "Backups go after one day." in shown["replacements"][newer]["text"]
        answers = {key: {"relation": "none", "confidence": 0.9} for key in shown["decisions"]}
        if old in answers:
            answers[old] = {**reverse(), "screening": LARGE, "newer_id": newer}
        job = complete(reg, job, [respond(item, answers)])
    assert set(batches) == {(old,), (other,)}
    check = job["decision_check"]
    assert check["contradictions"] == []
    assert [note["step"] for note in check["notes"]] == ["newer_word"]


async def test_the_same_words_said_again_replace_nothing(reg):  # noqa: F811
    old = await record(reg)
    again = await record(reg, ticket="ENG-7")
    check = await _check(reg, LARGE, newer_id=again, ticket="ENG-7")
    assert {row["decision_id"] for row in check["contradictions"]} == {old, again}


async def test_a_newer_word_must_be_newer(reg):  # noqa: F811
    newer = await record(reg, body="Backups go after one day.", ticket="ENG-7")
    older = await record(reg)
    [found] = (await _check(reg, LARGE, newer_id=newer, ticket="ENG-7"))["contradictions"]
    assert (found["decision_id"], found["action"]) == (older, "ask")
    assert reg.get(older)["status"] == "recorded"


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
    said = screening.answered(reg.db, found["decision_id"], PLAN, OWNER.sub, "ENG-7")
    other = screening.answered(
        reg.db, found["decision_id"], "Drop the archive.", OWNER.sub, "ENG-7"
    )
    assert (said["answer"], other["answer"], other["related"]) == ("supersede", "", "supersede")


def test_accepting_added_work_settles_no_contradiction(reg):  # noqa: F811
    """The same words can be both. Accepting them as added work lifts no prohibition."""
    said = ("dec_1", PLAN, "ENG-7", OWNER.sub)
    contradiction = screening.open_question(reg.db, *said, 1.0, "reverses")
    added = screening.open_question(reg.db, *said, 1.0, "unrequested")
    assert contradiction != added
    screening.answer(reg.db, added, "supersede", OWNER.sub, 2.0)
    found = screening.answered(reg.db, "dec_1", PLAN, OWNER.sub, "ENG-7")
    assert found == {"answer": "", "related": ""}
    assert screening.screen(PROHIBITION, **found).action == "stop"
    accepted = screening.answered(reg.db, "dec_1", PLAN, OWNER.sub, relation="unrequested")
    assert accepted["answer"] == "supersede"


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
    none = {"answer": "", "related": ""}
    assert screening.answered(reg.db, "dec_1", PLAN, OWNER.sub, "ENG-7") == none
    assert screening.answered(reg.db, "dec_1", PLAN, "", "ENG-7") == none
    nobody = screening.open_question(reg.db, "dec_1", PLAN, "ENG-7", "", 1.0)
    screening.answer(reg.db, nobody, "supersede", OTHER.sub, 2.0)
    for person in (OWNER.sub, ""):
        assert screening.answered(reg.db, "dec_1", PLAN, person, "ENG-7") == none
    said = screening.answered(reg.db, "dec_1", PLAN, OTHER.sub.upper(), "ENG-7")
    assert said == {"answer": "supersede", "related": "supersede"}
