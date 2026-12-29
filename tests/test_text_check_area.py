"""HAI-16647: a plan or ticket is also compared with other authors' decisions in its area.

Every person, repository, statement and id here is synthetic.
"""

from __future__ import annotations

import asyncio
import json
import time
from hashlib import sha256

import pytest

from mira.registry import Actor, area_authors, text_checks
from mira.registry.access import context_for_actor
from mira.registry.decision_evidence import Event, Evidence
from tests.test_registry_challenge import (  # noqa: F401
    ALEX,
    AREA,
    CHANGE,
    CLAUSES,
    KIM,
    REPO,
    RULES,
    SAM,
    agent_of,
    ask,
    call,
    client,
    judge,
    put,
    reg,
    save,
    verdict,
)

PLAN = f"# Outage plan\n\n{CHANGE}"


def state(reg, title: str, person: str = ALEX, **fields) -> str:  # noqa: F811
    """A decision that ``person`` made and their agent put in words."""
    said = "please write this down as our rule"
    asked = {
        "title": title,
        "repo": REPO,
        "session": "earlier",
        "branch": "b",
        "quote": said,
        "scope": "repo",
        **fields,
    }
    actor = agent_of(person)
    proof = Evidence("earlier", person, (Event("earlier", "e1", said),))
    saved = asyncio.run(
        reg.put_object(asked, actor, evidence=proof, access=context_for_actor(actor))
    )["object"]
    assert saved["author"] == person
    return saved["id"]


@pytest.fixture
def rules(reg) -> dict[str, str]:  # noqa: F811
    return {n: state(reg, text, anchors=[{"path": AREA}]) for n, text in RULES.items()}


def check(reg, text=PLAN, person=SAM, **more):  # noqa: F811
    actor = agent_of(person)
    args = {"session": "now", "text": text, "ticket": "", "kind": "plan"}
    evidence = Evidence("now", person, ())
    return text_checks.submit(reg, args, actor, evidence, context_for_actor(actor), **more)


def shown(page) -> dict:
    [item] = page["pending_work"]
    return json.loads(item["prompt"].rsplit("\n\n", 1)[1])


def answer(reg, page, found=None, person=SAM):  # noqa: F811
    verdicts = {key: {"relation": "none"} for key in shown(page)["decisions"]} | (found or {})
    sent = {
        "work_id": page["pending_work"][0]["work_id"],
        "text": json.dumps({"comparisons": verdicts}),
    }
    actor = agent_of(person)
    args = {"job_id": page["id"], "answers": [sent]}
    return text_checks.work(reg, args, actor, Evidence("now", person, ()), context_for_actor(actor))


def filing(reg, page, text=PLAN, person=SAM) -> bool:  # noqa: F811
    actor = agent_of(person)
    item = {"text_hash": sha256(text.encode()).hexdigest(), "ticket": "", "kind": "plan"}
    read = text_checks.filing_findings(
        reg,
        {"texts": [item | {"job_id": page["id"]}]},
        actor,
        Evidence("now", person, ()),
        context_for_actor(actor),
    )
    return read["found"][0]


def test_a_plan_is_compared_with_another_authors_area(reg, rules):  # noqa: F811
    """Its writer has no decision of their own, so nothing was compared before."""
    page = check(reg)
    assert set(shown(page)["decisions"]) == set(rules.values())
    done = answer(reg, page, {rules["outage"]: verdict("reverses", CLAUSES["outage"])})
    result = done["decision_check"]
    [hit] = result["contradictions"]
    assert (hit["decision_id"], hit["author"]) == (rules["outage"], ALEX)
    assert hit["other_author"] is True and hit["source_url"] == ""
    assert result["area"] == {"status": "ran", "reason": "", "compared": 3}
    assert filing(reg, page)


def test_an_own_decision_is_not_marked_as_another_authors(reg):  # noqa: F811
    own = Actor("human", SAM)
    asked = {"title": CHANGE, "repo": REPO, "session": "s", "branch": "b"}
    mine = asyncio.run(reg.put_object(asked, own))["object"]["id"]
    page = check(reg)
    assert set(shown(page)["decisions"]) == {mine}
    done = answer(reg, page, {mine: verdict("reverses", CHANGE)})
    [hit] = done["decision_check"]["contradictions"]
    assert "other_author" not in hit


def test_an_author_of_the_area_is_not_compared_with_it(reg, rules):  # noqa: F811
    state(reg, "During an oven outage, bake on the spare oven.", KIM)
    page = check(reg, person=KIM)
    assert not set(shown(page)["decisions"]) & set(rules.values())
    area = answer(reg, page, person=KIM)["decision_check"]["area"]
    assert area == {"status": "ran", "reason": "", "compared": 0}


def test_each_passage_has_its_own_area(reg, rules):  # noqa: F811
    """An author of one topic of a plan can still change another person's topic."""
    state(reg, "Parcel labels carry the customer postcode.", SAM)
    text = f"{PLAN}\n\n- Print parcel labels with the customer postcode on top."
    assert set(rules.values()) <= set(shown(check(reg, text))["decisions"])


def test_a_named_decision_is_compared_without_a_shared_word(reg, rules):  # noqa: F811
    page = check(reg, f"Replace {rules['record']} by paper.")
    assert set(shown(page)["decisions"]) == {rules["record"]}


def test_a_named_file_finds_what_an_agent_recorded(reg):  # noqa: F811
    """Words alone find only what a person stated."""
    old = put(reg, "Loaves rest for ten minutes.")
    assert not check(reg, "Shorten the pause.").get("pending_work")
    page = check(reg, f"Shorten the pause in `{AREA}`.")
    assert set(shown(page)["decisions"]) == {old}


def test_at_most_eight_are_compared(reg):  # noqa: F811
    for number in range(11):
        state(reg, f"Oven rule {number}: bake during an outage only with permission.")
    assert len(shown(check(reg))["decisions"]) == 8


def test_a_personal_decision_is_never_compared_or_counted(reg):  # noqa: F811
    hidden = put(reg, CHANGE, ALEX, scope="personal")
    result = check(reg, f"{PLAN}\n\nSee {hidden}.")
    assert result["decision_check"]["area"]["compared"] == 0
    assert hidden not in json.dumps(result) and ALEX not in json.dumps(result)


def test_typed_words_of_another_person_stay_hidden(reg):  # noqa: F811
    typed = "During an oven outage nobody bakes, said the zebra."
    asked = {"title": typed, "repo": REPO, "session": "s", "branch": "b"}
    asyncio.run(reg.put_object(asked, Actor("human", ALEX)))
    assert "zebra" not in json.dumps(check(reg))


@pytest.mark.parametrize("fault", ["slow", "broken"])
def test_a_lookup_that_cannot_run_in_time_holds_nothing(reg, rules, monkeypatch, fault):  # noqa: F811
    page = check(reg)
    answer(reg, page, {rules["outage"]: verdict("reverses", CLAUSES["outage"])})

    def of_text(*_):
        if fault == "broken":
            raise RuntimeError("no database")
        time.sleep(0.5)
        yield from ()

    monkeypatch.setattr(area_authors, "of_text", of_text)
    monkeypatch.setattr(text_checks, "AREA_SECONDS", 0.05)
    other = check(reg, "Bake bread in the oven during an outage.")
    area = other["decision_check"]["area"]
    assert area == {"status": "not_run", "reason": "area_lookup_failed", "compared": 0}
    # The same text again: what an earlier check found is not cleared by a search that failed.
    asked = {"title": "Outage plan first.", "repo": REPO, "session": "s", "branch": "b"}
    asyncio.run(reg.put_object(asked, Actor("human", SAM)))
    again = check(reg)
    assert answer(reg, again)["basis"]["finding"] is True
    assert filing(reg, again)


@pytest.mark.parametrize("named", [False, True])
@pytest.mark.parametrize("relation", ["narrows", "reverses"])
def test_only_a_confirmed_change_clears_the_finding(reg, client, rules, relation, named):  # noqa: F811
    text = f"{PLAN}\n\nThis changes {rules['outage']}." if named else PLAN
    found = {rules[name]: verdict(relation, CLAUSES[name]) for name in rules}
    answer(reg, check(reg, text), found)
    question = ask(client, rules, relation)
    # The question alone, without an answer, changes nothing.
    assert set(shown(check(reg, text + " "))["decisions"]) == set(rules.values())
    args = {"id": question["id"], "choice": "supersede"}
    assert call(client, SAM, "resolve_conflict", args, kind="human")["saved"]
    again = check(reg, text)
    if again.get("pending_work"):
        assert not set(shown(again)["decisions"]) & set(rules.values())
        again = answer(reg, again)
    assert not again["decision_check"]["contradictions"]
    # Also when the person has no other decision, so that nothing is left to compare.
    assert again["basis"].get("finding") is not True
    assert not filing(reg, again, text)


@pytest.mark.parametrize("scope", [None, ""])
def test_a_missing_scope_means_personal(reg, client, rules, scope):  # noqa: F811
    """It is not held either, although the area has another author."""
    saved = save(client, scope=scope)["object"]
    assert (saved["scope"], saved["scope_owner"]) == ("personal", SAM)


def test_a_given_scope_is_kept(reg, client):  # noqa: F811
    assert save(client, scope="repo")["object"]["scope"] == "repo"
    assert save(client, title="Bake daily.", scope="org")["object"]["scope"] == "org"


def test_a_missing_scope_without_a_person_stays_shared(reg, client):  # noqa: F811
    assert save(client, person="", scope=None)["object"]["scope"] == "repo"


def test_the_tool_tells_agents_to_infer_the_scope():
    from mira.registry.mcp import TOOLS

    [tool] = [tool for tool in TOOLS if tool["name"] == "put_decision"]
    told = tool["inputSchema"]["properties"]["scope"]["description"]
    assert "never ask the person" in told and "how a product works, never personal" in told
    assert "Left out means personal" in told
