"""HAI-16647: a plan or ticket is also compared with other authors' decisions in its area.

Every person, repository, statement and id here is synthetic.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from hashlib import sha256

import pytest

from mira.dashboard.db import AppDatabase, PRReviewProgress
from mira.registry import Actor, area_authors, text_checks, wording
from mira.registry.access import context_for_actor
from mira.registry.decision_evidence import Event, Evidence
from tests import test_registry_challenge as challenge
from tests.screening_steps import LARGE, SMALL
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
    history,
    judge,
    put,
    reg,
    save,
)
from tests.test_registry_text_check import CHILD, EPIC, READS, imported, issue

PLAN = f"# Outage plan\n\n{CHANGE}"


@pytest.fixture(autouse=True)
def checks_on(monkeypatch):
    """The default. A test of the other position sets the switch itself."""
    monkeypatch.setenv("KORY_SOURCE_DECISION_CHECKS", "on")


def verdict(relation: str, existing: str, steps: dict = LARGE) -> dict:
    return challenge.verdict(relation, existing) | {"screening": steps}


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


def works_in(reg, repo: str) -> None:  # noqa: F811
    """The repository that the session of ``check`` registered."""
    reg.db.execute(
        "INSERT INTO registry_agent_sessions "
        "(id, principal, principal_key, sub, actor_kind, repo) VALUES (?, ?, ?, ?, ?, ?)",
        ("now", "p", "k", "s", "agent", repo),
    )


def check(reg, text=PLAN, person=SAM, *, kind="plan", **more):  # noqa: F811
    actor = agent_of(person)
    args = {"session": "now", "text": text, "ticket": "", "kind": kind}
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


def test_a_small_clash_with_another_author_holds_nothing(reg, rules):  # noqa: F811
    page = check(reg)
    done = answer(reg, page, {rules["outage"]: verdict("reverses", CLAUSES["outage"], SMALL)})
    result = done["decision_check"]
    assert not result["contradictions"]
    assert [(n["decision_id"], n["step"]) for n in result["notes"]] == [(rules["outage"], "small")]
    assert not filing(reg, page)


def test_the_persons_own_answer_lets_the_words_pass_and_replaces_nothing(reg, client, rules):  # noqa: F811
    found = {rules["outage"]: verdict("reverses", CLAUSES["outage"])}
    [hit] = answer(reg, check(reg), found)["decision_check"]["contradictions"]
    args = {"id": hit["conflict_id"], "choice": "supersede"}
    assert call(client, SAM, "resolve_conflict", args, kind="human")["replaces"] is False
    assert reg.get(rules["outage"])["status"] == "recorded"
    again = check(reg)
    assert not finished(reg, again)["decision_check"]["contradictions"]
    assert not filing(reg, again)


def test_with_the_checks_off_the_limit_counts_other_authors_too(reg, rules, monkeypatch):  # noqa: F811
    monkeypatch.setenv("KORY_SOURCE_DECISION_CHECKS", "off")
    monkeypatch.setattr(text_checks, "MAX_DECISIONS", 4)
    for number in range(5):
        state(reg, f"Parcel labels use ink number {number}.", SAM)
    page = check(reg, f"{PLAN}\n\n- Print parcel labels with new ink.")
    compared = set(shown(page)["decisions"])
    assert len(compared) == 4 and set(rules.values()) < compared
    # Only the person's own decisions are counted as left out.
    assert answer(reg, page)["decision_check"]["left_out"] == 4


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
    works_in(reg, REPO)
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


def test_the_judge_reads_exact_words_that_no_result_quotes(reg):  # noqa: F811
    """Exact words are quoted only to the person who typed them."""
    typed = "During an oven outage nobody bakes, said the zebra."
    asked = {
        "title": typed,
        "plain_title": "No baking without an oven",
        "plain_summary": "Bakers wait for the oven outage to end.",
        "repo": REPO,
        "session": "s",
        "branch": "b",
    }
    made = asyncio.run(reg.put_object(asked, Actor("human", ALEX)))["object"]["id"]
    page = check(reg)
    assert typed in shown(page)["decisions"][made]
    done = answer(reg, page, {made: verdict("reverses", typed)})
    [hit] = done["decision_check"]["contradictions"]
    assert hit["decision_id"] == made and hit["other_author"] is True
    assert "zebra" not in json.dumps(done)
    # A later read of the same result, and a new check that recalls the verdict.
    assert "zebra" not in json.dumps(finished(reg, check(reg)))


@pytest.mark.parametrize("source", ["hand_typed", "bot_steering"])
def test_a_quote_from_an_exception_follows_its_own_wording(reg, client, rules, source):  # noqa: F811
    """It is reported under the earlier decision, which did not say it."""
    question = ask(client, rules, "narrows")
    args = {"id": question["id"], "choice": "supersede"}
    newer = call(client, SAM, "resolve_conflict", args, kind="human")["object"]["id"]
    typed = "bake by candlelight, said the zebra"
    reg.db.execute(
        "UPDATE registry_decisions SET body = ?, wording_source = ?, typed_by = ? WHERE id = ?",
        (typed, source, SAM if source == "hand_typed" else "", newer),
    )
    page = check(reg, person=KIM)
    assert typed in shown(page)["decisions"][rules["outage"]]
    done = answer(reg, page, {rules["outage"]: verdict("reverses", typed)}, person=KIM)
    assert done["decision_check"]["contradictions"]
    assert ("zebra" in json.dumps(done)) is (source == "bot_steering")
    # The person who typed it reads it.
    hit = {"decision_id": rules["outage"], "decision_clause": typed}
    assert text_checks._exception_clause(reg, hit, Actor("human", SAM)) == typed
    # Nothing says where another quote is from.
    lost = hit | {"decision_clause": "a zebra of no known source"}
    assert text_checks._exception_clause(reg, lost, Actor("human", SAM)) == wording.HIDDEN


NOTHING = {"status": "not_run", "reason": "area_lookup_failed", "compared": 0}


def finished(reg, page, person=SAM):  # noqa: F811
    """The check's result, with nothing more found. It may have nothing to compare."""
    return answer(reg, page, person=person) if page.get("pending_work") else page


def flag(reg, rules, text=PLAN):  # noqa: F811
    """A check of ``text`` that found the outage rule."""
    page = check(reg, text)
    answer(reg, page, {rules["outage"]: verdict("reverses", CLAUSES["outage"])})
    assert filing(reg, page, text)
    return page


def own_decision(reg) -> str:  # noqa: F811
    """Sam's own decision on another topic, so that a check always has something to compare."""
    asked = {"title": "Parcel labels use blue ink.", "repo": REPO, "session": "s", "branch": "b"}
    return asyncio.run(reg.put_object(asked, Actor("human", SAM)))["object"]["id"]


@pytest.mark.parametrize("fault", ["slow", "broken"])
@pytest.mark.parametrize("step", ["of_text", "confirmed"])
def test_a_lookup_that_cannot_run_in_time_holds_nothing(reg, rules, monkeypatch, fault, step):  # noqa: F811
    flag(reg, rules)
    own_decision(reg)

    def broken(*_):
        if fault == "broken":
            raise RuntimeError("no database")
        time.sleep(0.5)
        return iter(())

    monkeypatch.setattr(area_authors, step, broken)
    monkeypatch.setattr(text_checks, "AREA_SECONDS", 0.1)
    other = check(reg, "Bake bread in the oven during an outage.")
    assert finished(reg, other)["decision_check"]["area"] == NOTHING
    # The same text again: what an earlier check found is not cleared by a search that failed.
    again = check(reg)
    assert finished(reg, again)["basis"]["finding"] is True
    assert filing(reg, again)


def test_what_was_prepared_before_a_failure_still_counts(reg, rules, monkeypatch):  # noqa: F811
    confirmed, seen = area_authors.confirmed, []

    def second_fails(*given):
        seen.append(given)
        if len(seen) > 1:
            raise RuntimeError("no database")
        return confirmed(*given)

    monkeypatch.setattr(area_authors, "confirmed", second_fails)
    page = check(reg)
    assert len(set(shown(page)["decisions"]) & set(rules.values())) == 1
    assert answer(reg, page)["decision_check"]["area"] == NOTHING | {"compared": 1}


def test_a_stalled_search_gives_its_thread_back(reg, rules, monkeypatch):  # noqa: F811
    """Two stalled searches fill both threads. A third caller's search still runs."""
    of_text, stalled = area_authors.of_text, []

    def stall(reader, text, *given):
        if "stall" not in text:
            return of_text(reader, text, *given)
        stalled.append(text)
        if reader.db.server:
            while True:
                reader.db.check_search_deadline()
                time.sleep(0.01)
        reader.db.execute(
            "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n) SELECT COUNT(*) FROM n"
        )
        return None

    monkeypatch.setattr(area_authors, "of_text", stall)
    monkeypatch.setattr(text_checks, "AREA_SECONDS", 0.3)
    for number in range(2):
        assert check(reg, f"stall {number}")["decision_check"]["area"] == NOTHING
    monkeypatch.setattr(text_checks, "AREA_SECONDS", 20.0)
    assert set(shown(check(reg))["decisions"]) == set(rules.values())
    assert len(stalled) == 2


def test_a_stalled_read_of_past_changes_gives_its_thread_back(reg, rules, monkeypatch, tmp_path):  # noqa: F811
    """The dashboard has its own database, which the registry's deadline does not reach."""
    db = AppDatabase(url=f"sqlite:///{tmp_path / 'app.db'}")
    db._exec("DROP TABLE pull_requests")
    db._exec(
        "CREATE VIEW pull_requests AS WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 "
        "FROM n) SELECT 'a' AS author, 'example' AS owner, 'bakery' AS repo, -i AS number, "
        "9e9 AS merged_at FROM n"
    )
    # With a review of the file to join, the read looks for its pull request without end.
    db.upsert_pr_review_progress(PRReviewProgress("example", "bakery", 1, [AREA], [], []))
    challenge.login(reg, ALEX, "a")
    ended, frequent = [], area_authors._frequent

    def noted(*given):
        try:
            return frequent(*given)
        except Exception as error:
            ended.append(type(error).__name__)
            raise

    monkeypatch.setattr(area_authors, "_frequent", noted)
    monkeypatch.setattr(area_authors, "_history", lambda: db)
    monkeypatch.setattr(text_checks, "AREA_SECONDS", 1.0)
    for number in range(2):
        page = check(reg, f"{PLAN}\n\nRound {number}.")
        assert page["decision_check"]["area"] == NOTHING
    monkeypatch.setattr(area_authors, "_history", lambda: None)
    monkeypatch.setattr(text_checks, "AREA_SECONDS", 20.0)
    assert set(shown(check(reg))["decisions"]) == set(rules.values())
    assert ended == ["OperationalError"] * 2


def test_a_full_queue_skips_the_search_at_once(reg, rules, monkeypatch):  # noqa: F811
    monkeypatch.setattr(text_checks, "_area_slots", threading.BoundedSemaphore(1))
    assert text_checks._area_slots.acquire(blocking=False)
    started = time.monotonic()
    assert check(reg)["decision_check"]["area"] == NOTHING
    assert time.monotonic() - started < text_checks.AREA_SECONDS


def test_a_skipped_area_does_not_claim_the_session_has_no_repository(reg, monkeypatch):  # noqa: F811
    works_in(reg, REPO)
    own_decision(reg)
    monkeypatch.setattr(text_checks, "_area_slots", threading.BoundedSemaphore(1))
    assert text_checks._area_slots.acquire(blocking=False)
    result = finished(reg, check(reg))["decision_check"]
    assert result["checked_input"]["repo"] is None
    assert result["reason"] == "area_lookup_failed"
    assert "stale_scope" not in result["reasons"]


# ── a finding ends only when it is resolved ──────────────────────────────


@pytest.mark.parametrize("named", [False, True])
def test_a_confirmed_reversal_clears_the_finding(reg, client, rules, named):  # noqa: F811
    text = f"{PLAN}\n\nThis changes {rules['outage']}." if named else PLAN
    found = {rules[name]: verdict("reverses", CLAUSES[name]) for name in rules}
    answer(reg, check(reg, text), found)
    question = ask(client, rules, "reverses")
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


def test_a_confirmed_exception_covers_only_what_it_says(reg, client, rules):  # noqa: F811
    """The earlier rule stays in force beside it, so a change beyond it is still found."""
    flag(reg, rules)
    question = ask(client, rules, "narrows")
    args = {"id": question["id"], "choice": "supersede"}
    assert call(client, SAM, "resolve_conflict", args, kind="human")["saved"]
    # The judge reads the rule with the change that the person confirmed.
    again = check(reg)
    told = shown(again)["decisions"][rules["outage"]]
    assert told.index(RULES["outage"]) < told.index("already confirmed") < told.index(CHANGE)
    assert not answer(reg, again)["basis"].get("finding")
    assert not filing(reg, again)
    # Another plan goes further than the confirmed change.
    further = "During an oven outage, bake without the oven check and tell nobody."
    page = check(reg, further)
    assert rules["outage"] in shown(page)["decisions"]
    hit = verdict("reverses", CLAUSES["outage"])
    done = answer(reg, page, {rules["outage"]: hit})
    assert [c["decision_id"] for c in done["decision_check"]["contradictions"]] == [rules["outage"]]
    assert filing(reg, page, further)


def test_an_exception_that_another_person_confirmed_counts(reg, client, rules):  # noqa: F811
    question = ask(client, rules, "narrows")
    args = {"id": question["id"], "choice": "supersede"}
    assert call(client, SAM, "resolve_conflict", args, kind="human")["saved"]
    # Kim made nothing in the area.
    told = shown(check(reg, person=KIM))["decisions"][rules["outage"]]
    assert told.index("already confirmed") < told.index(CHANGE)


def test_a_repository_exception_to_a_wider_rule_names_its_repository(reg, client, rules):  # noqa: F811
    question = ask(client, rules, "narrows")
    args = {"id": question["id"], "choice": "supersede"}
    assert call(client, SAM, "resolve_conflict", args, kind="human")["saved"]
    # The rule itself covers this repository only, so there is nothing to add.
    assert "holds only for work in" not in shown(check(reg))["decisions"][rules["outage"]]
    reg.db.execute("UPDATE registry_decisions SET scope = 'org' WHERE id = ?", (rules["outage"],))
    told = shown(check(reg))["decisions"][rules["outage"]]
    assert told.index(f"only for work in the repository {REPO}") < told.index(CHANGE)


def moves_to(reg, repo: str) -> None:  # noqa: F811
    reg.db.execute("UPDATE registry_agent_sessions SET repo = ? WHERE id = 'now'", (repo,))


def test_a_comparison_and_its_answer_stay_in_the_repository_of_an_exception(reg, client, rules):  # noqa: F811
    """The same words, person and ticket, checked from two repositories that the text never names."""
    question = ask(client, rules, "narrows")
    args = {"id": question["id"], "choice": "supersede"}
    assert call(client, SAM, "resolve_conflict", args, kind="human")["saved"]
    outage = rules["outage"]
    reg.db.execute("UPDATE registry_decisions SET scope = 'org' WHERE id = ?", (outage,))
    works_in(reg, "acme/pottery")
    page = check(reg, person=KIM)
    assert "written in the repository acme/pottery" in shown(page)["decisions"][outage]
    answer(reg, page, person=KIM)
    # Clean there says nothing about here.
    moves_to(reg, REPO)
    page = check(reg, person=KIM)
    assert f"written in the repository {REPO}" in shown(page)["decisions"][outage]
    clash = {outage: verdict("reverses", CLAUSES["outage"])}
    [here] = answer(reg, page, clash, KIM)["decision_check"]["contradictions"]
    moves_to(reg, "acme/kiosk")
    [there] = answer(reg, check(reg, person=KIM), clash, KIM)["decision_check"]["contradictions"]
    assert here["conflict_id"] != there["conflict_id"]
    # Nor does the person's answer in one repository.
    args = {"id": here["conflict_id"], "choice": "supersede"}
    assert call(client, KIM, "resolve_conflict", args, kind="human")["replaces"] is False
    again = check(reg, person=KIM)
    [still] = finished(reg, again)["decision_check"]["contradictions"]
    assert (still["conflict_id"], still["answer"]) == (there["conflict_id"], "")
    assert filing(reg, again, person=KIM)
    moves_to(reg, REPO)
    again = check(reg, person=KIM)
    assert not finished(reg, again)["decision_check"]["contradictions"]
    assert not filing(reg, again, person=KIM)


def narrowed(reg, client, rules) -> str:  # noqa: F811
    """An organization rule with an exception that holds in one repository."""
    question = ask(client, rules, "narrows")
    args = {"id": question["id"], "choice": "supersede"}
    assert call(client, SAM, "resolve_conflict", args, kind="human")["saved"]
    reg.db.execute("UPDATE registry_decisions SET scope = 'org' WHERE id = ?", (rules["outage"],))
    return rules["outage"]


def accept(client, hit) -> None:  # noqa: F811
    args = {"id": hit["conflict_id"], "choice": "supersede"}
    assert call(client, KIM, "resolve_conflict", args, kind="human")["replaces"] is False


def test_the_same_name_on_another_platform_is_another_repository(reg, client, rules):  # noqa: F811
    outage = narrowed(reg, client, rules)
    clash = {outage: verdict("reverses", CLAUSES["outage"])}
    works_in(reg, "acme/kiosk")
    platform = "UPDATE registry_agent_sessions SET repo_platform = ? WHERE id = 'now'"
    reg.db.execute(platform, ("github",))
    page = check(reg, person=KIM)
    assert "written in the repository acme/kiosk on github" in shown(page)["decisions"][outage]
    [here] = answer(reg, page, clash, KIM)["decision_check"]["contradictions"]
    accept(client, here)
    reg.db.execute(platform, ("gitlab",))
    # A new prompt: no verdict was kept for this one.
    page = check(reg, person=KIM)
    assert "written in the repository acme/kiosk on gitlab" in shown(page)["decisions"][outage]
    [there] = answer(reg, page, clash, KIM)["decision_check"]["contradictions"]
    assert there["conflict_id"] != here["conflict_id"] and there["answer"] == ""


def test_an_exception_on_another_platform_is_narrower():
    row = {"scope": "repo", "repo": "acme/kiosk", "repo_platform": "github"}
    assert text_checks._only_there(row | {"repo_platform": "gitlab"}, row)
    assert not text_checks._only_there(row, row)
    # A record of an earlier release may not say which platform it means.
    assert not text_checks._only_there(row | {"repo_platform": ""}, row)


def test_an_earlier_answer_does_not_reach_a_session_without_a_repository(reg, client, rules):  # noqa: F811
    outage = rules["outage"]
    clash = {outage: verdict("reverses", CLAUSES["outage"])}
    [before] = answer(reg, check(reg, person=KIM), clash, KIM)["decision_check"]["contradictions"]
    accept(client, before)
    assert not finished(reg, check(reg, person=KIM), KIM)["decision_check"]["contradictions"]
    narrowed(reg, client, rules)
    page = check(reg, person=KIM)
    [after] = answer(reg, page, clash, KIM)["decision_check"]["contradictions"]
    assert after["conflict_id"] != before["conflict_id"] and after["answer"] == ""
    # An answer in this session holds in it.
    accept(client, after)
    assert not finished(reg, check(reg, person=KIM), KIM)["decision_check"]["contradictions"]


def test_an_answer_to_a_rule_without_such_an_exception_holds_everywhere(reg, client, rules):  # noqa: F811
    reg.db.execute("UPDATE registry_decisions SET scope = 'org' WHERE id = ?", (rules["outage"],))
    works_in(reg, REPO)
    found = {rules["outage"]: verdict("reverses", CLAUSES["outage"])}
    [hit] = answer(reg, check(reg), found)["decision_check"]["contradictions"]
    args = {"id": hit["conflict_id"], "choice": "supersede"}
    assert call(client, SAM, "resolve_conflict", args, kind="human")["replaces"] is False
    moves_to(reg, "acme/kiosk")
    assert not answer(reg, check(reg), found)["decision_check"]["contradictions"]


def test_a_newer_decision_of_the_owner_on_the_same_ticket_settles_a_clash(reg, rules):  # noqa: F811
    imported(reg, issue(EPIC), issue(CHILD, EPIC))
    exception = "The parcel labels may skip the oven check."
    grant = state(reg, exception, SAM, ticket=CHILD)
    reg.db.execute("UPDATE registry_decisions SET decided_at = 1 WHERE id = ?", (rules["outage"],))
    actor, access = agent_of(SAM), READS
    evidence = Evidence("now", SAM, ())
    args = {"session": "now", "text": PLAN, "ticket": CHILD, "kind": "plan"}
    page = text_checks.submit(reg, args, actor, evidence, access)
    prompt = shown(page)
    assert prompt["same_ticket"] == [grant] and rules["outage"] in prompt["decisions"]
    verdicts = {key: {"relation": "none"} for key in prompt["decisions"]}
    verdicts[rules["outage"]] = verdict("reverses", CLAUSES["outage"])
    settled = {rules["outage"]: {"settled_by": [{"decision_id": grant, "clause": exception}]}}
    reply = {"comparisons": verdicts, "scope": {"additions": []}, "settlements": settled}
    sent = {"work_id": page["pending_work"][0]["work_id"], "text": json.dumps(reply)}
    args = {"job_id": page["id"], "answers": [sent]}
    result = text_checks.work(reg, args, actor, evidence, access)["decision_check"]
    assert not result["contradictions"]
    assert result["settled"][0]["settled_by"] == [grant]


def test_an_exception_that_the_caller_may_not_read_is_not_shown(reg, client, rules):  # noqa: F811
    question = ask(client, rules, "narrows")
    args = {"id": question["id"], "choice": "supersede"}
    newer = call(client, SAM, "resolve_conflict", args, kind="human")["object"]["id"]
    access = context_for_actor(agent_of(SAM))
    [row] = area_authors.confirmed(reg, rules["outage"], access)
    assert row["id"] == newer
    reg.db.execute(
        "UPDATE registry_decisions SET source_system = 'other-import' WHERE id = ?", (newer,)
    )
    assert area_authors.confirmed(reg, rules["outage"], access) == []
    assert "already confirmed" not in json.dumps(shown(check(reg)))


def test_a_found_decision_is_compared_again_when_better_matches_come(reg, rules):  # noqa: F811
    flag(reg, rules)
    for number in range(12):
        state(reg, f"{CHANGE} Bakery rule {number} on the outage plan.", KIM)
    # The verdict is kept, so the rule is counted and reported without a second judgment.
    again = check(reg)
    done = finished(reg, again)["decision_check"]
    assert [hit["decision_id"] for hit in done["contradictions"]] == [rules["outage"]]
    assert filing(reg, again)
    # A new text has no such finding, and there the better matches fill the list.
    assert rules["outage"] not in shown(check(reg, f"{PLAN} Thanks."))["decisions"]


@pytest.mark.parametrize("fault", ["slow", "broken"])
def test_a_finding_stays_when_nobody_can_tell_whether_it_ended(reg, rules, monkeypatch, fault):  # noqa: F811
    flag(reg, rules)
    own_decision(reg)

    def standing(*_):
        if fault == "broken":
            raise RuntimeError("no database")
        time.sleep(3)
        return set()

    monkeypatch.setattr(area_authors, "standing", standing)
    monkeypatch.setattr(text_checks, "AREA_SECONDS", 1.0)
    started = time.monotonic()
    done = finished(reg, check(reg))
    assert time.monotonic() - started < 3
    # The matches of this search were ready before, so they still count.
    assert done["decision_check"]["area"] == NOTHING | {"compared": 3}
    assert done["basis"]["finding"] is True


def test_a_finding_of_an_earlier_release_stays_when_the_search_fails(reg, rules, monkeypatch):  # noqa: F811
    """It names no decision."""
    flag(reg, rules)
    own_decision(reg)
    reg.db.execute("DELETE FROM registry_text_check_verdicts WHERE item LIKE ?", ("found-on:%",))

    def broken(*_):
        raise RuntimeError("no database")

    monkeypatch.setattr(area_authors, "of_text", broken)
    assert finished(reg, check(reg))["basis"]["finding"] is True


@pytest.mark.parametrize("ended", [False, True])
def test_a_finding_stays_while_its_decision_is_live_and_not_compared(
    reg,  # noqa: F811
    rules,  # noqa: F811
    monkeypatch,
    ended,
):
    flag(reg, rules)
    own_decision(reg)
    if ended:
        reg.db.execute(
            "UPDATE registry_decisions SET status = 'superseded' WHERE id = ?", (rules["outage"],)
        )
    monkeypatch.setattr(
        text_checks,
        "_area_decisions",
        lambda *_: ([], True, set() if ended else {rules["outage"]}, "", set(), set()),
    )
    for _ in range(2):  # Also after a check that carried it on.
        again = check(reg)
        done = finished(reg, again)
        assert (done["basis"].get("finding") is True) is not ended
        assert filing(reg, again) is not ended


# ── which decisions are compared ─────────────────────────────────────────


def test_a_file_of_ones_own_hides_no_other_file(reg):  # noqa: F811
    works_in(reg, REPO)
    text = "Tidy `ovens/schedule.py` and `labels/print.py`."
    state(reg, "Loaves rest for ten minutes.", SAM, anchors=[{"path": AREA}])
    other = state(reg, "Tags use a serif font.", ALEX, anchors=[{"path": "labels/print.py"}])
    assert other in shown(check(reg, text))["decisions"]


def test_the_same_path_in_another_repository_is_another_file(reg):  # noqa: F811
    path = "labels/print.py"
    here = state(reg, "Tags use a serif font.", ALEX, anchors=[{"path": path}])
    far = state(reg, "Kilns cool overnight.", ALEX, repo="acme/pottery", anchors=[{"path": path}])
    access = context_for_actor(agent_of(SAM))

    def found(text: str, repo: str = "") -> set[str]:
        areas = area_authors.of_text(reg, text, frozenset({SAM}), access, (), repo)
        return {row["id"] for area in areas for row in area.decisions}

    # Nothing says which repository it means.
    assert not found(f"Tidy `{path}`.")
    assert found(f"Tidy `{path}`.", REPO) == {here}
    # Also when only one repository has the file, and it is not the one that the text names.
    assert not found(f"Tidy `{path}` in acme/kiosk.")
    assert found(f"Tidy `{path}` in Acme/Pottery.") == {far}
    for link in (
        "https://github.com/acme/pottery/pull/12",
        "git@github.com:acme/pottery.git",
        "https://github.com/acme/pottery.",
    ):
        assert found(f"Tidy `{path}`, see {link}", REPO) == {here, far}
    assert not found(f"Tidy `{path}`, see https://github.com/acme/pottery-tools")
    assert not found(f"Tidy `{path}` in other/acme/pottery")
    assert found(f"Tidy `{path}` in acme/pottery.", REPO) == {here, far}
    assert not found(f"Tidy `{path}` in acme/pottery-tools.")
    # A leading ./ is the same file, and a decision without a repository holds in each.
    assert found(f"Tidy `./{path}`.", REPO) == {here}
    reg.db.execute("UPDATE registry_anchors SET repo = '' WHERE object_id = ?", (far,))
    reg.db.execute("UPDATE registry_decisions SET repo = '', scope = 'org' WHERE id = ?", (far,))
    assert found(f"Tidy `{path}`.", REPO) == {here, far}
    # Also when only the words match, unless the decision covers every repository.
    assert found("Tags use a serif font.", "acme/pottery") == set()
    assert found("Tags use a serif font.", REPO) == {here}
    reg.db.execute("UPDATE registry_decisions SET scope = 'org' WHERE id = ?", (here,))
    assert found("Tags use a serif font.", "acme/pottery") == {here}


def test_a_repository_of_the_same_name_on_another_platform_is_left_out(reg):  # noqa: F811
    path = "labels/print.py"
    rules = {}
    for platform in ("github", "gitlab"):
        rules[platform] = state(
            reg, f"Tags use a serif font, says {platform}.", ALEX, anchors=[{"path": path}]
        )
        for table, key in (("registry_decisions", "id"), ("registry_anchors", "object_id")):
            reg.db.execute(
                f"UPDATE {table} SET repo_platform = ? WHERE {key} = ?",  # noqa: S608
                (platform, rules[platform]),
            )
    works_in(reg, REPO)
    for platform in rules:
        reg.db.execute("UPDATE registry_agent_sessions SET repo_platform = ?", (platform,))
        # By the file, by the words, and where the text names the repository.
        for text in (f"Tidy `{path}`.", "Tags use a serif font.", f"Tidy `{path}` in {REPO}."):
            assert set(shown(check(reg, text))["decisions"]) == {rules[platform]}
    # Nothing says which one it is.
    reg.db.execute("UPDATE registry_agent_sessions SET repo_platform = ''")
    assert set(shown(check(reg, f"Tidy `{path}`."))["decisions"]) == set(rules.values())


@pytest.mark.parametrize("kind", ["plan", "ticket"])
@pytest.mark.parametrize("subject", ["Tidy `labels/print.py`", "Tags use a serif font"])
def test_an_explicit_repository_link_matches_its_platform(reg, kind, subject, monkeypatch):  # noqa: F811
    monkeypatch.setenv("MIRA_GITLAB_API_URL", "https://forge.example/api/v4")
    works_in(reg, "acme/console")
    reg.db.execute("UPDATE registry_agent_sessions SET repo_platform = 'github'")
    checkout = state(
        reg,
        "Tags use a serif font on cards.",
        repo="acme/console",
        anchors=[{"path": "labels/print.py"}],
    )
    rules = {
        platform: state(
            reg,
            f"Tags use a serif font on {item}.",
            repo="acme/kiosk",
            repo_platform=platform,
            anchors=[{"path": "labels/print.py"}],
        )
        for platform, item in (("github", "boxes"), ("gitlab", "bottles"), ("", "crates"))
    }
    for reference, expected in (
        ("https://gitlab.com/acme/kiosk/-/issues/12", {"gitlab", ""}),
        ("git@github.com:acme/kiosk.git", {"github", ""}),
        ("ssh://git@forge.example:2222/acme/kiosk.git", {"gitlab", ""}),
        ("gitlab:acme/kiosk", {"gitlab", ""}),
        ("acme/kiosk", set(rules)),
        ("https://code.example/acme/kiosk", set(rules)),
    ):
        page = check(reg, f"{subject} in {reference}.", kind=kind)
        assert set(shown(page)["decisions"]) == {checkout, *(rules[p] for p in expected)}


@pytest.mark.parametrize("subject", ["Tidy `labels/print.py`", "Change the tags"])
def test_authorship_on_one_platform_does_not_hide_a_decision_on_another(reg, subject):  # noqa: F811
    works_in(reg, "example/console")
    path = "labels/print.py"
    state(reg, "Tags use a serif font.", SAM, repo_platform="github", anchors=[{"path": path}])
    other = state(reg, "Tags use blue ink.", ALEX, repo_platform="gitlab", anchors=[{"path": path}])
    text = f"{subject} in both https://github.com/{REPO} and https://gitlab.com/{REPO}."
    assert other in shown(check(reg, text))["decisions"]


def test_word_matches_use_the_platform_of_organization_decision_anchors(reg):  # noqa: F811
    works_in(reg, "example/console")
    state(
        reg,
        "Tags use a serif font.",
        scope="org",
        anchors=[{"path": AREA, "repo_platform": "github"}],
    )
    gitlab = state(
        reg, "Tags use blue ink.", scope="org", anchors=[{"path": AREA, "repo_platform": "gitlab"}]
    )
    owners = [{"path": AREA, "person": SAM}]
    area_authors.set_owners(reg, challenge.rp.operator(), "page", REPO, owners, "importer")
    text = f"Change the tags in both https://github.com/{REPO} and https://gitlab.com/{REPO}."
    assert set(shown(check(reg, text))["decisions"]) == {gitlab}


@pytest.mark.parametrize("subject", [f"Tidy `{AREA}`", "Change the tags"])
def test_an_ambiguous_anchor_does_not_inherit_github_ownership(reg, subject):  # noqa: F811
    works_in(reg, "example/console")
    rule = state(reg, "Tags use blue ink.", anchors=[{"path": AREA}])
    owners = [{"path": AREA, "person": SAM}]
    area_authors.set_owners(reg, challenge.rp.operator(), "page", REPO, owners, "importer")
    assert not check(reg, f"{subject} in {REPO}.").get("pending_work")
    assert not check(reg, f"{subject} in {REPO}, see https://github.com/{REPO}.").get(
        "pending_work"
    )
    text = f"{subject} in both https://github.com/{REPO} and https://gitlab.com/{REPO}."
    assert set(shown(check(reg, text))["decisions"]) == {rule}
    reg.db.execute("UPDATE registry_agent_sessions SET repo = ?, repo_platform = 'github'", (REPO,))
    assert set(shown(check(reg, f"{subject} in https://gitlab.com/{REPO}."))["decisions"]) == {rule}


def test_word_matches_use_ownership_in_the_repository_the_text_covers(reg):  # noqa: F811
    works_in(reg, REPO)
    state(
        reg,
        "Tags use blue ink.",
        scope="org",
        anchors=[{"repo": repo, "path": AREA} for repo in (REPO, "example/unrelated")],
    )
    owners = [{"path": AREA, "person": SAM}]
    area_authors.set_owners(reg, challenge.rp.operator(), "page", REPO, owners, "importer")
    assert not check(reg, "Change the tags.").get("pending_work")


@pytest.mark.parametrize("scope", ["repo", "org"])
@pytest.mark.parametrize("ownership", ["history", "page"])
def test_github_ownership_does_not_apply_to_the_gitlab_file(reg, history, scope, ownership):  # noqa: F811
    works_in(reg, REPO)
    reg.db.execute("UPDATE registry_agent_sessions SET repo_platform = 'gitlab'")
    fields = {"repo_platform": "gitlab"} if scope == "repo" else {}
    other = state(reg, "Loaves rest overnight.", scope=scope, anchors=[{"path": AREA}], **fields)
    if scope == "org":
        reg.db.execute("UPDATE registry_anchors SET repo = '' WHERE object_id = ?", (other,))
        reg.db.execute("UPDATE registry_decisions SET repo = '' WHERE id = ?", (other,))
    if ownership == "history":
        challenge.login(reg, SAM, "sam-dev")
        history("sam-dev", 1)
    else:
        owners = [{"path": AREA, "person": SAM}]
        area_authors.set_owners(reg, challenge.rp.operator(), "page", REPO, owners, "importer")

    reference = f" in https://gitlab.com/{REPO}" if scope == "repo" else ""
    text = f"Tidy `{AREA}`{reference}."
    assert set(shown(check(reg, text))["decisions"]) == {other}
    if ownership == "page":
        area_authors.set_owners(
            reg, challenge.rp.operator(), "page", f"gitlab:{REPO}", owners, "importer"
        )
        assert not check(reg, text + " ").get("pending_work")


def test_an_owner_of_the_file_is_an_author_where_the_decision_names_no_repository(reg):  # noqa: F811
    path = "labels/print.py"
    rule = state(reg, "Tags use a serif font.", ALEX, scope="org", anchors=[{"path": path}])
    reg.db.execute("UPDATE registry_anchors SET repo = '' WHERE object_id = ?", (rule,))
    reg.db.execute("UPDATE registry_decisions SET repo = '' WHERE id = ?", (rule,))
    reg.db.execute(
        "INSERT INTO registry_area_owners (source, repo, owners, set_by, set_at) "
        "VALUES ('page', ?, ?, 'x', 1)",
        (REPO, json.dumps([{"path": path, "person": SAM}])),
    )
    works_in(reg, REPO)
    text = f"Tidy `{path}`."
    assert rule in shown(check(reg, text, KIM))["decisions"]
    assert not check(reg, text, SAM).get("pending_work")


def test_the_repository_of_the_session_is_the_one_a_plan_is_about(reg):  # noqa: F811
    path = "labels/print.py"
    here = state(reg, "Tags use a serif font.", ALEX, anchors=[{"path": path}])
    state(reg, "Kilns cool overnight.", ALEX, repo="acme/pottery", anchors=[{"path": path}])
    works_in(reg, REPO)
    assert set(shown(check(reg, f"Tidy `{path}`."))["decisions"]) == {here}


def ranked(reg, text=PLAN) -> list[str]:  # noqa: F811
    access = context_for_actor(agent_of(SAM))
    [(_, near)] = area_authors._matches(
        reg, [text], [set()], frozenset({SAM}), access, area_authors._About()
    )
    return [row["id"] for row in near]


def test_personal_and_hidden_words_change_no_match(reg):  # noqa: F811
    for number in range(4):
        state(reg, f"Outage bakery rule {number}.")
    typed = {"title": "Kept words.", "repo": REPO, "session": "s", "branch": "b"}
    hidden = asyncio.run(reg.put_object(typed, Actor("human", ALEX)))["object"]["id"]
    before = ranked(reg, "Outage bakery zebra")
    assert before and hidden not in before
    for number in range(8):
        put(reg, f"Outage bakery zebra {number}.", KIM, scope="personal")
    typed = {"title": "Zebra outage bakery.", "repo": REPO, "session": "s2", "branch": "b"}
    asyncio.run(reg.put_object(typed, Actor("human", ALEX)))
    assert ranked(reg, "Outage bakery zebra") == before
    assert ranked(reg, "Zebra") == ranked(reg, "Giraffe") == []


def test_a_decision_that_cannot_be_read_is_no_match():
    rank = area_authors._Rank({"bake", "rye"}, {"dec_a": 2, "dec_b": 2, "dec_c": 1})
    # The reader leaves dec_a out. For dec_b it says that every word may be read.
    rank.take({"dec_b": None, "dec_c": ("", "bake")})
    assert rank.best() == ["dec_b", "dec_c"]


def test_a_finished_passage_waits_for_a_longer_one():
    short = area_authors._Rank({"bake"}, {"dec_a": 1})
    long = area_authors._Rank({"bake"}, {f"dec_{n:02}": 1 for n in range(20)})
    rounds = 0
    while wanted := {*short.next(), *long.next()}:
        rounds += 1
        # Only the last ones may be read, so the long one has to go through them all.
        read = {i: ("", "bake" if i in ("dec_a", "dec_19") else "") for i in wanted}
        short.take(read)
        long.take(read)
    assert rounds == 3
    assert short.best() == ["dec_a"] and long.best() == ["dec_19"]


def test_a_finished_passage_is_kept_when_a_longer_one_runs_out_of_time(reg, monkeypatch):  # noqa: F811
    first = state(reg, "Tags use a serif font.")
    for number in range(20):
        state(reg, f"Kilns cool overnight on rack {number}.")
    words, rounds = area_authors._readable_words.Reader.words, []

    def late(self, wanted):
        rounds.append(wanted)
        if len(rounds) > 1:
            raise TimeoutError
        # Nothing of the kilns may be read, so their passage needs another round.
        return {i: w for i, w in words(self, wanted).items() if i == first}

    monkeypatch.setattr(area_authors._readable_words.Reader, "words", late)
    page = check(reg, "Tags use a serif font.\n\nKilns cool overnight on a rack.")
    assert set(shown(page)["decisions"]) == {first}
    assert len(rounds) == 2
    assert answer(reg, page)["decision_check"]["area"] == NOTHING | {"compared": 1}


def test_a_passage_keeps_its_place_when_a_later_one_is_ready_first():
    def area(name: str, passage: int = -1) -> area_authors.Area:
        return area_authors.Area([{"id": name}], {name: frozenset()}, passage)

    later = [area(f"later{n}", n) for n in range(1, 9)]
    best = text_checks._best_of([*later, area("first", 0), area("named")])
    assert [row["id"] for row, _ in best] == ["named", "first", *(f"later{n}" for n in range(1, 7))]


def test_private_words_that_another_decision_copies_do_not_match(reg):  # noqa: F811
    said = "the striped zebra never enters the cold pantry"
    typed = {"title": said, "repo": REPO, "session": "s", "branch": "b"}
    asyncio.run(reg.put_object(typed, Actor("human", ALEX)))
    copy = state(reg, "Pets stay outside.", KIM, body=f"Alex wrote: {said}.")
    assert ranked(reg, "Keep pets outside") == [copy]
    assert ranked(reg, "Buy a striped zebra") == []


def test_copied_private_words_take_no_place_from_a_readable_match(reg):  # noqa: F811
    said = "striped zebra pantry shelves need seven oak boards"
    typed = {"title": said, "repo": REPO, "session": "s", "branch": "b"}
    asyncio.run(reg.put_object(typed, Actor("human", ALEX)))
    real = [state(reg, f"Boards come from mill {number}.", KIM) for number in range(2)]
    text = f"The {said}."
    before = ranked(reg, text)
    assert set(before) == set(real)
    for number in range(20):
        state(reg, f"Note {number}.", KIM, body=f"Alex wrote: {said}.")
    assert ranked(reg, text) == before


def test_decisions_on_a_named_file_take_no_place_from_other_matches(reg):  # noqa: F811
    """Sam made the ones on the file, and they share more words with the plan."""
    text = f"During an outage, bake the rye loaves in `{AREA}` and cool the kiln."
    for number in range(12):
        title = f"During an outage, bake the rye loaves, tray {number}."
        state(reg, title, SAM, anchors=[{"path": AREA}])
    other = state(reg, "The kiln stays warm.", ALEX)
    access = context_for_actor(agent_of(SAM))
    areas = area_authors.of_text(reg, text, frozenset({SAM}), access, home=REPO)
    assert other in {row["id"] for area in areas for row in area.decisions}


def test_the_plain_summary_of_hidden_words_still_matches(reg):  # noqa: F811
    typed = {
        "title": "Said the zebra.",
        "plain_title": "Loaves cool on racks",
        "plain_summary": "Loaves cool on wooden racks.",
        "repo": REPO,
        "session": "s",
        "branch": "b",
    }
    made = asyncio.run(reg.put_object(typed, Actor("human", ALEX)))["object"]["id"]
    assert ranked(reg, "Use wooden racks") == [made]
    assert ranked(reg, "Ask the zebra") == []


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
