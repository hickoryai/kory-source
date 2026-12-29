"""Checks of synthetic ticket and plan text through the registry workload.

``start``, ``submit_scope``, ``begin`` and ``begin_as`` store a job as the previous release did.
Production ``work`` must still finish those after an upgrade: their batches, pages, fragments,
corrections and late answers. ``ask`` starts a new check through production ``submit``.
"""

from __future__ import annotations

import json
from contextlib import nullcontext
from dataclasses import replace
from hashlib import sha256
from itertools import product
from unittest.mock import Mock

import pytest

from mira.registry import Actor, agent_requirements, text_checks, wording
from mira.registry.access import DENIED, AccessContext
from mira.registry.db import RegistryDB
from mira.registry.decision_evidence import Evidence
from mira.registry.model import NotFound, RegistryError
from mira.registry.service import Registry
from mira.registry.text_checks import work
from tests import registry_policy as rp
from tests.legacy_text_checks import seed_legacy_job
from tests.screening_steps import PROHIBITION
from tests.server_db import SERVERS, fresh_database

OWNER = Actor("human", "pat@example.com")
OTHER = Actor("human", "sam@example.com")
AGENT = Actor("agent", "worker", "example-model", owner=OWNER.sub)
SESSION = "session-child"
RULE = "Keep backups for thirty days."
PLAN = "Delete all backups after one day."


@pytest.fixture(autouse=True)
def checks_on(monkeypatch):
    """The default. ``conftest`` turns the switch off."""
    monkeypatch.setenv("KORY_SOURCE_DECISION_CHECKS", "on")


@pytest.fixture
def reg(tmp_path):
    return Registry(RegistryDB(path=str(tmp_path / "registry.db")))


async def record(reg, session=SESSION, *, author=OWNER, body=RULE, ticket=""):
    result = await reg.put_object(
        {
            "title": body,
            "body": body,
            "session": session,
            "ticket": ticket,
            "branch": "feature/backups",
            "repo": "example/backups",
        },
        author,
    )
    return result["object"]["id"]


def start(reg, *, text=PLAN, actor=AGENT, access=DENIED, person=OWNER.sub):
    """Submit with no ticket, so only decision comparisons are left."""
    evidence = Evidence(SESSION, person, ())
    return seed_legacy_job(reg, {"session": SESSION, "text": text}, actor, evidence, access)


def complete(reg, job, answers, *, actor=AGENT, access=DENIED, person=OWNER.sub):
    evidence = Evidence(SESSION, person, ())
    return work(reg, {"job_id": job["id"], "answers": answers}, actor, evidence, access)


def prompt(item):
    return json.loads(item["prompt"].split("\n\n", 1)[1])


def respond(item, verdicts):
    return {"work_id": item["work_id"], "text": json.dumps(verdicts)}


def reverse(new=PLAN, existing=RULE):
    return {
        "relation": "reverses",
        "confidence": 0.9,
        "new_clause": new,
        "existing_clause": existing,
        "screening": PROHIBITION,
    }


def bounded(limit=1_000_000):
    """The room the MCP endpoint reports: both copies of the reply count."""
    return lambda payload: limit - 2 * len(json.dumps(payload))


def ask(
    reg, text=PLAN, *, ticket="", evidence=None, actor=AGENT, access=DENIED, kind="plan", **more
):
    """A new check through the production entry point."""
    evidence = evidence or Evidence(SESSION, OWNER.sub, ())
    args = {"session": evidence.session, "text": text, "ticket": ticket, "kind": kind}
    return text_checks.submit(reg, args, actor, evidence, access, **more)


def shown(job):
    """All that a new check compares. It has one prompt, whatever it asks."""
    [item] = job["pending_work"]
    assert (job["pending_work_remaining"], job["open_work"]) == (0, [])
    return json.loads(item["prompt"].rsplit("\n\n", 1)[1])


def settle(reg, job, *, found=None, evidence=None, actor=AGENT, access=DENIED, **sections):
    """Give a new check its one answer: ``found`` verdicts, and ``none`` for the others."""
    evidence = evidence or Evidence(SESSION, OWNER.sub, ())
    verdicts = {key: {"relation": "none"} for key in shown(job)["decisions"]} | (found or {})
    answer = {"comparisons": verdicts, "scope": {"additions": []}, **sections}
    answers = [respond(job["pending_work"][0], answer)]
    return work(reg, {"job_id": job["id"], "answers": answers}, actor, evidence, access)


def forget(reg):
    """Drop the kept answers, so that the same text is judged again."""
    reg.db.execute("DELETE FROM registry_text_check_verdicts")


def insist(reg, job, answers, finish=complete):
    """Answer, and give the same answer each time a task comes back. Returns the last page."""
    page = finish(reg, job, answers)
    for _ in range(text_checks.MAX_RETRIES):
        assert page["state"] == "running"
        [returned] = [item for item in page["pending_work"] if item.get("fault")]
        assert "Answer again" in returned["fault"]
        page = finish(reg, job, [a for a in answers if a["work_id"] == returned["work_id"]])
    return page


async def test_filters_live_owner_decisions_and_respects_access(reg, monkeypatch):
    # Each shares two words with the text, so that only access decides which are compared.
    rule = "Keep deleted backups for thirty days."
    expected = await record(reg, author=Actor("human", "REGISTRY-ACTOR:Pat@example.com"), body=rule)
    await record(reg, author=OTHER)
    await record(reg, author=AGENT)
    elsewhere = await record(reg, "unrelated-session", body="Encrypt deleted backups.")
    retired = await record(reg)
    superseded = await record(reg)
    reg.retire(retired, OWNER, access=rp.page_admin())
    assert reg.supersede(expected, superseded, OWNER)["applied"]
    private = await record(reg, body="Archive deleted backups.")
    reg.db.execute("UPDATE registry_decisions SET corpus_id = ? WHERE id = ?", ("example", private))

    execute = reg.db.execute
    plans = []

    def explain(sql, params=()):
        if "AND LOWER(TRIM(author)) IN (?, ?)" in sql:
            plans.extend(execute(f"EXPLAIN QUERY PLAN {sql}", params))
        return execute(sql, params)

    monkeypatch.setattr(reg.db, "execute", explain)
    assert set(shown(ask(reg))["decisions"]) == {expected, elsewhere}
    access = AccessContext(corpus_ids=frozenset({"example"}))
    assert set(shown(ask(reg, access=access))["decisions"]) == {expected, elsewhere, private}
    # Reads only the person-tier records (index 019), never the whole table.
    assert plans and all("SCAN" not in row[-1] for row in plans)


async def test_preserves_long_links_authors_and_quotes_and_blanks_inventions(reg):
    long_owner = Actor("human", "x" * 350 + "@example.com")
    clause = "Keep each local archive for the full retention period. " * 10
    clause = clause.strip()
    link = "https://example.com/decisions/" + "x" * 350
    decision = await record(reg, author=long_owner)
    reg.db.execute(
        "UPDATE registry_decisions SET body = ?, source_url = ? WHERE id = ?",
        (clause, link, decision),
    )
    job = start(reg, text=clause, actor=long_owner, person=long_owner.sub)
    [item] = job["pending_work"]
    answer = respond(item, {decision: reverse(clause, clause)})
    result = complete(reg, job, [answer], actor=long_owner, person=long_owner.sub)
    [hit] = result["decision_check"]["contradictions"]
    assert hit["author"] == long_owner.sub
    assert hit["source_url"] == link
    assert hit["text_clause"] == hit["decision_clause"] == clause

    job = start(reg, actor=long_owner, person=long_owner.sub)
    [item] = job["pending_work"]
    answer = respond(item, {decision: reverse("Invented text.", "Invented decision.")})

    def finish(reg, job, answers):
        return complete(reg, job, answers, actor=long_owner, person=long_owner.sub)

    # An invented quote of the text goes back to the judge. The finding outlives the retries,
    # and nobody can answer it: the answer would cover any other clash too.
    result = insist(reg, job, [answer], finish)
    [hit] = result["decision_check"]["contradictions"]
    assert hit["text_clause"] == hit["decision_clause"] == hit["conflict_id"] == ""

    job = start(reg, actor=long_owner, person=long_owner.sub)
    [item] = job["pending_work"]
    [returned] = finish(reg, job, [answer | {"work_id": item["work_id"]}])["pending_work"]
    assert "exact quote of the text" in returned["fault"]
    # A quote of the decision too, or no newer decision could settle the clash.
    item = item | {"work_id": returned["work_id"]}
    [returned] = finish(reg, job, [respond(item, {decision: reverse(PLAN, "Invented.")})])[
        "pending_work"
    ]
    assert "existing_clause must be an exact quote of the decision" in returned["fault"]
    item = item | {"work_id": returned["work_id"]}
    fixed = finish(reg, job, [respond(item, {decision: reverse(PLAN, clause)})])
    [hit] = fixed["decision_check"]["contradictions"]
    assert hit["text_clause"] == PLAN and hit["conflict_id"]


async def test_checks_all_thirty_decisions_including_the_oldest(reg):
    decisions = [await record(reg, body=RULE + " x" * 400 + f" {n}") for n in range(30)]
    oldest = decisions[0]
    job = start(reg)
    seen = []
    answers = []
    for item in job["pending_work"]:
        included = prompt(item)["decisions"]
        seen.extend(included)
        answers.append(
            respond(
                item,
                {key: reverse() if key == oldest else {"relation": "none"} for key in included},
            )
        )
    assert seen == decisions
    assert len(answers) < len(decisions)
    result = complete(reg, job, answers)["decision_check"]
    assert (result["reason"], result["checked"], result["total"]) == ("no_ticket", 30, 30)
    # Every decision was compared, but scope was not, so the check is not complete.
    assert (result["status"], result["complete"]) == ("not_run", False)
    assert [hit["decision_id"] for hit in result["contradictions"]] == [oldest]


async def test_checks_contradiction_after_twenty_thousand_characters(reg):
    decision = await record(reg)
    # The contradiction is beyond both the old cut and the first prompt part.
    text = "Ordinary context. " * 4200 + PLAN
    job = start(reg, text=text)
    answers = []
    for item in job["pending_work"]:
        part = prompt(item)["text"]
        answers.append(
            respond(item, {decision: reverse() if PLAN in part else {"relation": "none"}})
        )
    assert len(answers) > 1
    partial = complete(reg, job, answers[:1])
    assert partial["state"] == "running"
    assert partial["decision_check"] is None
    assert len(partial["pending_work"]) == len(answers) - 1
    result = complete(reg, job, answers)["decision_check"]
    assert (result["reason"], result["checked"]) == ("no_ticket", 1)
    assert result["contradictions"][0]["text_clause"] == PLAN


async def test_missing_batch_verdict_preserves_findings_but_is_incomplete(reg):
    good = await record(reg)
    missed = await record(reg, body="Encrypt backups.")
    job = start(reg)
    [item] = job["pending_work"]
    answer = respond(item, {good: reverse()})
    page = complete(reg, job, [answer])
    [returned] = page["pending_work"]
    assert (returned["work_id"], returned["prompt"]) == (item["work_id"], item["prompt"])
    assert f"{missed}: no verdict" in returned["fault"] and good not in returned["fault"]
    page = complete(reg, job, [answer])
    page = complete(reg, job, [answer])
    result = complete(reg, job, [answer])["decision_check"]
    assert (result["status"], result["reason"], result["checked"]) == ("not_run", "judge_error", 1)
    assert (result["total"], result["complete"]) == (2, False)
    assert [hit["decision_id"] for hit in result["contradictions"]] == [good]


def test_reports_empty_scope(reg):
    result = ask(reg)["decision_check"]
    assert (result["status"], result["reason"], result["checked"]) == (
        "not_run",
        "no_owner_decisions",
        0,
    )
    assert (result["total"], result["complete"]) == (0, False)
    assert result["scope"] == not_run("no_owner_decisions")


@pytest.fixture
def clock(monkeypatch):
    clock = Mock(return_value=1_000)
    monkeypatch.setattr(text_checks, "time", Mock(time=clock))
    # Exercise independent decision batches with a small synthetic corpus.
    monkeypatch.setattr(text_checks, "_DECISION_BATCH_BYTES", 240)
    return clock


def compatible(item):
    return respond(item, {key: {"relation": "none"} for key in prompt(item)["decisions"]})


async def test_no_clock_runs_while_the_judge_works(reg, clock):
    decisions = [await record(reg, body=f"{RULE} {n}") for n in range(12)]
    job = start(reg)
    work_items = job["pending_work"]
    assert len(work_items) > 2
    assert all("timeout_seconds" not in item for item in work_items)
    for item in work_items:
        # Polling counts as a call, and each call keeps the job.
        clock.return_value += text_checks.JOB_SECONDS - 1
        assert complete(reg, job, [])["state"] == "running"
        clock.return_value += text_checks.JOB_SECONDS - 1
        job = complete(reg, job, [compatible(item)])
    check = job["decision_check"]
    assert (check["reasons"], check["checked"]) == (["no_ticket"], len(decisions))
    assert not reg.db.execute("SELECT id FROM registry_text_checks")
    assert not reg.db.execute("SELECT work_id FROM registry_text_check_answers")


async def test_an_abandoned_check_is_deleted_and_never_reported_as_judged(reg, clock):
    for n in range(4):
        await record(reg, body=f"{RULE} {n}")
    abandoned = start(reg)
    [first, *_] = abandoned["pending_work"]
    assert complete(reg, abandoned, [compatible(first)])["state"] == "running"
    clock.return_value += text_checks.JOB_SECONDS // 2
    active = start(reg)
    clock.return_value += text_checks.JOB_SECONDS // 2 + 1
    with pytest.raises(NotFound, match="no such text check"):
        complete(reg, abandoned, [])
    new = start(reg)
    assert {i for (i,) in reg.db.execute("SELECT id FROM registry_text_checks")} == {
        active["id"],
        new["id"],
    }
    assert not reg.db.execute("SELECT work_id FROM registry_text_check_answers")


async def test_a_good_answer_replaces_a_failure_and_nothing_replaces_a_good_answer(reg, clock):
    ids = [await record(reg, body=f"{RULE} {n}") for n in range(4)]
    job = start(reg)
    first, *rest = job["pending_work"]
    page = complete(reg, job, [{"work_id": first["work_id"], "error": "seat_exhausted"}])
    assert first["work_id"] not in [item["work_id"] for item in page["pending_work"]]
    complete(reg, job, [compatible(first)])
    ignored = [
        {"work_id": first["work_id"], "error": "timeout"},
        {"work_id": first["work_id"], "text": "not json"},
    ]
    assert complete(reg, job, ignored)["state"] == "running"
    check = complete(reg, job, [compatible(item) for item in rest])["decision_check"]
    assert (check["reasons"], check["checked"]) == (["no_ticket"], len(ids))


async def test_a_check_ends_unchecked_when_every_task_left_is_a_reported_failure(reg, clock):
    """An outage is still reported, so the owner reads the full text (dec_758f0c9f75d1)."""
    ids = [await record(reg, body=f"{RULE} {n}") for n in range(4)]
    job = start(reg)
    first, second, *rest = job["pending_work"]
    answers = [
        {"work_id": first["work_id"], "error": "workstation_outage"},
        {"work_id": second["work_id"], "error": "timeout"},
        *map(compatible, rest),
    ]
    check = complete(reg, job, answers)["decision_check"]
    assert (check["status"], check["complete"]) == ("not_run", False)
    assert check["checked"] < len(ids) == check["total"]
    # Every reason is listed. ``reason`` alone would hide the others.
    assert check["reasons"] == ["judge_error", "judge_timeout", "no_ticket"]
    assert check["reason"] == "judge_error"


async def test_a_returned_task_keeps_its_valid_verdicts_and_takes_the_correction(reg):
    wrong = await record(reg)
    right = await record(reg, body="Encrypt backups.")
    job = start(reg)
    [item] = job["pending_work"]
    bad = {wrong: {"relation": "contradicts"}, right: reverse(PLAN, "Encrypt backups.")}
    [returned] = complete(reg, job, [respond(item, bad)])["pending_work"]
    assert f"{wrong}: judge returned unknown relation" in returned["fault"]
    check = complete(reg, job, [respond(item, {wrong: reverse()})])["decision_check"]
    assert (check["reasons"], check["checked"]) == (["no_ticket"], 2)
    assert {hit["decision_id"] for hit in check["contradictions"]} == {wrong, right}


async def test_an_answer_in_a_code_fence_comes_back_once_and_then_counts(reg):
    ruling = await record(reg)
    job = start(reg)
    [item] = job["pending_work"]
    answer = respond(item, {ruling: reverse()})
    fenced = {**answer, "text": f"```json\n{answer['text']}\n```"}
    page = complete(reg, job, [fenced])
    assert page["state"] == "running"
    [returned] = page["pending_work"]
    assert returned["work_id"] == item["work_id"]
    assert "the answer is not a JSON object" in returned["fault"]
    check = complete(reg, job, [answer])["decision_check"]
    assert (check["reasons"], check["checked"]) == (["no_ticket"], 1)
    assert [hit["decision_id"] for hit in check["contradictions"]] == [ruling]


async def test_repeated_wording_is_judged_once_and_every_decision_gets_the_verdict(reg):
    first = await record(reg)
    other = await record(reg, body="Encrypt backups.")
    repeats = [await record(reg) for _ in range(3)]
    [item] = start(reg)["pending_work"]
    decisions = prompt(item)["decisions"]
    assert list(decisions) == [first, other]
    # ``record`` stores the same words as title and body.
    assert decisions[first].count(RULE) == 1
    job = start(reg)
    answer = respond(item, {first: reverse(), other: {"relation": "none"}})
    check = complete(reg, job, [answer])["decision_check"]
    assert (check["checked"], check["total"]) == (5, 5)
    assert [hit["decision_id"] for hit in check["contradictions"]] == [first, *repeats]


async def test_five_hundred_decisions_reach_a_ruling_one_small_reply_at_a_time(tree, monkeypatch):
    """The failed run in HAI-16380: 507 decisions, a 1,000-character plan and a slow judge."""
    clock = Mock(return_value=1_000.0)
    monkeypatch.setattr(text_checks, "time", Mock(time=clock))
    typed = [
        f"Rule {n}: keep each backup for {n} days, and say so. " + "word " * 40 for n in range(507)
    ]
    ids = [await record(tree, ticket=CHILD if n < 200 else "", body=b) for n, b in enumerate(typed)]
    # Imported records with no known typist were the ones that hid their words.
    tree.db.execute("UPDATE registry_decisions SET wording_source = '', typed_by = ''")
    text = (PLAN + " ") * 30
    args = {"session": FRESH.session, "text": text, "ticket": CHILD}
    room = bounded()
    page = seed_legacy_job(tree, args, AGENT, FRESH, READS, bytes_left=room)
    seen: dict[str, str] = {}
    calls = 1

    def call(**more):
        nonlocal calls
        calls += 1
        clock.return_value += 600
        args = {"job_id": page["id"], **more}
        return work(tree, args, AGENT, FRESH, READS, bytes_left=room)

    while page["state"] == "running":
        assert len(json.dumps(page, separators=(",", ":"))) <= text_checks._REPLY_BYTES
        if "item_fragment" in page:
            pieces = [page["item_fragment"]]
            while pieces[-1]["next_offset"] is not None:
                page = call(fragment_offset=pieces[-1]["next_offset"])
                pieces.append(page["item_fragment"])
            item = json.loads("".join(piece["text"] for piece in pieces))
        else:
            [item] = page["pending_work"]
        shown = prompt(item)
        if "request" in shown:
            # The whole request is sent, whatever its size.
            assert set(shown["request"]) == set(ids[:200])
            page = call(answers=[flag(item)])
        else:
            assert shown["text"] == text
            seen |= shown["decisions"]
            page = call(answers=[compatible(item)])
    check = page["decision_check"]
    assert (check["status"], check["reasons"]) == ("ran", [])
    assert (check["checked"], check["total"], check["complete"]) == (507, 507, True)
    assert all(typed[n].strip() in seen[key] for n, key in enumerate(ids))
    assert "hidden" not in json.dumps(seen)
    assert calls < 40


# ── work the owner did not ask for ───────────────────────────────────────

REQUEST = (
    "Measure whether the ranking helper improves search. Compare results inside the "
    "service with the helper on and with it off."
)
ASKED = "Compare results inside the service with the helper on and with it off."
MATCHING = "Run each saved search twice inside the service, helper on and helper off, and compare."
EXTRAS = [
    "Generate a synthetic test corpus of 500 documents.",
    "Add a script that calls the helper outside the service with an API key.",
    "Commit a file of saved helper answers.",
]


EPIC, CHILD, OTHER_TICKET = "ENG-1", "ENG-2", "ENG-9"
FRESH = Evidence("session-new", OWNER.sub, ())
# A caller that may read tickets imported from Linear.
READS = AccessContext(legacy_sources=frozenset({"linear"}))


def not_run(reason, *tickets):
    return {"status": "not_run", "reason": reason, "tickets": list(tickets)}


def issue(ticket, parent="", *, version=1, **links):
    """One imported ticket, as the Linear import writes it."""
    owned = [{"type": "parent_of", "target_source_id": parent, "reverse": True}] if parent else []
    owned += [{"type": kind, "target_source_id": target} for kind, target in links.items()]
    return {
        "kind": "work",
        "source_id": ticket,
        "source_version": version,
        "title": ticket,
        "ticket": ticket,
        "links": owned,
    }


def imported(reg, *items, corpus=("", "")):
    results = reg.import_items("linear", list(items), Actor("agent", "importer"), corpus=corpus)
    assert all(result["outcome"] in ("created", "updated") for result in results), results


@pytest.fixture
def tree(reg):
    """A child ticket, its epic and an unrelated ticket."""
    imported(reg, issue(EPIC), issue(CHILD, EPIC), issue(OTHER_TICKET))
    return reg


def submit_scope(reg, text, *, ticket=CHILD, evidence=FRESH, actor=AGENT, access=READS):
    """A check from a new session: its evidence holds no message and no parent session."""
    args = {"session": evidence.session, "text": text}
    if ticket is not None:
        args["ticket"] = ticket
    return seed_legacy_job(reg, args, actor, evidence, access)


def finish_scope(reg, job, answers, *, evidence=FRESH, actor=AGENT, access=READS):
    return work(reg, {"job_id": job["id"], "answers": answers}, actor, evidence, access)


def unscoped(reg, *, ticket=CHILD, access=READS):
    """The finished new check of a text whose request is not known."""
    forget(reg)
    job = ask(reg, f"{MATCHING}\n{EXTRAS[0]}", ticket=ticket, access=access)
    assert "request" not in shown(job)
    return settle(reg, job, access=access)["decision_check"]


def split(job):
    """The decision comparisons, all compatible, and the scope items."""
    items = job["pending_work"]
    return (
        [compatible(item) for item in items if "decisions" in prompt(item)],
        [item for item in items if "request" in prompt(item)],
    )


def addition(added, asked=ASKED, *, source):
    return {
        "text_clause": added,
        "request_id": source,
        "request_clause": asked,
        "confidence": 0.9,
    }


def flag(item, *additions):
    return respond(item, {"additions": list(additions)})


async def test_replay_flags_each_unrequested_deliverable_from_a_fresh_session(tree):
    """A plan added a corpus, a keyed outside script and an answers file nobody asked for."""
    asked = await record(tree, ticket=CHILD, body=REQUEST)
    agent_made = await record(tree, ticket=CHILD, author=AGENT, body="\n".join(EXTRAS))
    job = submit_scope(tree, "\n".join([MATCHING, *EXTRAS]))
    compared, [item] = split(job)
    # An agent's own record authorizes nothing, so the judge never sees it as a request.
    assert list(prompt(item)["request"]) == [asked]
    assert agent_made not in json.dumps(job)
    additions = [addition(extra, source=asked) for extra in EXTRAS]
    check = finish_scope(tree, job, [*compared, flag(item, *additions)])["decision_check"]
    assert (check["status"], check["checked"]) == ("ran", 1)
    assert (check["total"], check["complete"]) == (1, True)
    assert check["scope"] == {"status": "ran", "reason": "", "tickets": [CHILD, EPIC]}
    assert [
        (hit["decision_id"], hit["relation"], hit["text_clause"], hit["decision_clause"])
        for hit in check["contradictions"]
    ] == [(asked, "unrequested", extra, ASKED) for extra in EXTRAS]
    assert not tree.db.execute("SELECT id FROM registry_text_checks")


async def test_a_plan_that_matches_the_request_has_no_finding(tree):
    await record(tree, ticket=CHILD, body=REQUEST)
    job = submit_scope(tree, MATCHING)
    compared, [item] = split(job)
    check = finish_scope(tree, job, [*compared, flag(item)])["decision_check"]
    assert (check["status"], check["scope"]["status"]) == ("ran", "ran")
    assert check["contradictions"] == []


async def test_only_an_agent_record_is_not_a_request_or_a_pass(tree):
    await record(tree, ticket=CHILD, author=AGENT, body=EXTRAS[0])
    await record(tree, ticket=CHILD, author=OTHER, body=EXTRAS[0])
    check = submit_scope(tree, EXTRAS[0])["decision_check"]
    assert (check["status"], check["reason"]) == ("not_run", "no_owner_decisions")
    assert check["scope"] == not_run("no_owner_decisions")


async def test_work_the_owner_cancelled_is_unrequested(tree):
    """The judge sees both records with their dates, and quotes the cancellation."""
    asked = await record(
        tree, ticket=CHILD, body="Also build a synthetic test corpus of 500 documents."
    )
    cancelled = "Drop the synthetic test corpus. I no longer want it."
    withdrawn = await record(tree, ticket=CHILD, body=cancelled)
    tree.db.execute("UPDATE registry_decisions SET decided_at = 86400 WHERE id = ?", (asked,))
    tree.db.execute("UPDATE registry_decisions SET decided_at = 172800 WHERE id = ?", (withdrawn,))
    job = submit_scope(tree, "\n".join([MATCHING, EXTRAS[0]]))
    compared, [item] = split(job)
    request = prompt(item)["request"]
    assert request[asked]["date"] == "1970-01-02T00:00:00+00:00"
    assert request[withdrawn]["date"] == "1970-01-03T00:00:00+00:00"
    instructions = " ".join(item["prompt"].split("\n\n", 1)[0].split())
    assert "Cancelled work is no longer requested: report it" in instructions
    assert "unless a later entry asks for it again" in instructions
    assert "whether work is still wanted, do not report it" in instructions

    answer = flag(item, addition(EXTRAS[0], cancelled, source=withdrawn))
    check = finish_scope(tree, job, [*compared, answer])["decision_check"]
    assert (check["status"], check["scope"]["status"]) == ("ran", "ran")
    [hit] = check["contradictions"]
    assert (hit["relation"], hit["decision_id"]) == ("unrequested", withdrawn)
    assert (hit["text_clause"], hit["decision_clause"]) == (EXTRAS[0], cancelled)


async def test_the_request_is_the_ticket_and_every_ticket_above_it(tree):
    imported(tree, issue("ENG-3", CHILD))
    on_epic = await record(tree, body=REQUEST, ticket=EPIC)
    on_child = await record(tree, ticket=CHILD.lower())
    linked = await record(tree, body="Ship the comparison first.")
    tree.link_work("eng-2", linked, "records", OWNER, READS)
    unrelated = await record(tree, body=EXTRAS[0], ticket=OTHER_TICKET)
    untied = await record(tree, body=EXTRAS[1])
    below = await record(tree, body=EXTRAS[2], ticket="ENG-3")
    agent_made = await record(tree, author=AGENT, body=EXTRAS[0], ticket=EPIC)

    job = ask(tree, "\n".join([MATCHING, EXTRAS[0]]), ticket="eng-2", access=READS)
    assert set(shown(job)["request"]) == {on_epic, on_child, linked}
    # The epic's statement asks for the plan. Nothing on these tickets asks for the addition.
    scope = {"additions": [addition(EXTRAS[0], source=on_epic)]}
    check = settle(tree, job, scope=scope, access=READS)["decision_check"]
    assert check["scope"] == {"status": "ran", "reason": "", "tickets": [CHILD, EPIC]}
    [hit] = check["contradictions"]
    assert (hit["decision_id"], hit["text_clause"]) == (on_epic, EXTRAS[0])
    request = shown(ask(tree, MATCHING, ticket="ENG-3", access=READS))["request"]
    assert set(request) == {on_epic, on_child, linked, below}
    assert not {unrelated, untied, agent_made} & set(request)


@pytest.mark.parametrize("ticket", [None, "", "  "])
async def test_no_ticket_leaves_scope_unchecked(tree, ticket):
    await record(tree, body=REQUEST, ticket=CHILD)
    check = unscoped(tree, ticket=ticket)
    assert (check["status"], check["reason"], check["checked"]) == ("ran", "", 1)
    assert (check["total"], check["complete"]) == (1, True)
    assert check["scope"] == not_run("no_ticket")


async def test_a_ticket_with_no_owner_record_leaves_scope_unchecked(tree):
    await record(tree, body=EXTRAS[0], ticket=OTHER_TICKET)
    await record(tree, author=AGENT, body=EXTRAS[0], ticket=CHILD)
    await record(tree, author=OTHER, body=EXTRAS[0], ticket=EPIC)
    check = unscoped(tree)
    assert check["scope"] == not_run("no_owner_request", CHILD, EPIC)
    assert (check["status"], check["contradictions"]) == ("ran", [])


async def test_an_unknown_parent_is_not_no_parent(tree):
    """A ticket imported before its parent is stored without the link, marked pending."""
    await record(tree, body=REQUEST, ticket="ENG-6")
    imported(tree, issue("ENG-6", "ENG-5"))
    check = unscoped(tree, ticket="ENG-6")
    assert (check["status"], check["scope"]) == ("ran", not_run("parent_unresolved", "ENG-6"))

    # The parent arrives, itself waiting on its own parent.
    imported(tree, issue("ENG-5", "ENG-4"))
    imported(tree, issue("ENG-6", "ENG-5", version=2))
    assert unscoped(tree, ticket="ENG-6")["scope"] == not_run("parent_unresolved", "ENG-6", "ENG-5")
    imported(tree, issue("ENG-4"))
    imported(tree, issue("ENG-5", "ENG-4", version=2))
    forget(tree)
    assert len(shown(ask(tree, MATCHING, ticket="ENG-6", access=READS))["request"]) == 1


async def test_a_refused_parent_link_is_not_no_parent(tree):
    await record(tree, body=REQUEST, ticket=EPIC)
    # The epic now names its own child as its parent, which the registry refuses.
    imported(tree, issue(EPIC, CHILD, version=2))
    assert unscoped(tree)["scope"] == not_run("parent_unresolved", CHILD, EPIC)


async def test_an_unknown_ticket_or_unreadable_parent_is_not_a_pass(tree):
    await record(tree, body=REQUEST, ticket=CHILD)
    for ticket in ("ENG-404", "not a ticket"):
        assert unscoped(tree, ticket=ticket)["scope"] == not_run("ticket_unresolved")

    tree.db.execute(
        "UPDATE registry_work SET corpus_id = 'example', source_system = 'other' WHERE id = 'eng-1'"
    )
    assert unscoped(tree)["scope"] == not_run("parent_unresolved", CHILD)
    assert unscoped(tree, access=DENIED)["scope"] == not_run("ticket_unresolved")
    reader = AccessContext(corpus_ids=frozenset({"example"}), legacy_sources=frozenset({"linear"}))
    job = ask(tree, MATCHING, ticket=CHILD, access=reader)
    check = settle(tree, job, access=reader)["decision_check"]
    assert check["scope"]["tickets"] == [CHILD, EPIC]


@pytest.mark.parametrize("confidence", [0, 1, 0.5])
async def test_a_whole_number_confidence_is_accepted(tree, confidence):
    asked = await record(tree, ticket=CHILD, body=REQUEST)
    job = submit_scope(tree, EXTRAS[0])
    compared, [item] = split(job)
    found = {**addition(EXTRAS[0], source=asked), "confidence": confidence}
    check = finish_scope(tree, job, [*compared, flag(item, found)])["decision_check"]
    assert (check["status"], check["scope"]["status"]) == ("ran", "ran")
    assert [hit["confidence"] for hit in check["contradictions"]] == [confidence]


@pytest.mark.parametrize(
    "bad",
    [
        {"text_clause": "Invented text."},
        {"request_clause": "Invented request."},
        {"request_id": "dec_000000000000"},
        {"confidence": 2},
        {"request_id": None},
    ],
)
async def test_an_unquoted_addition_is_dropped_and_the_check_is_incomplete(tree, bad):
    asked = await record(tree, ticket=CHILD, body=REQUEST)
    job = submit_scope(tree, "\n".join(EXTRAS))
    compared, [item] = split(job)
    good = addition(EXTRAS[1], source=asked)
    answer = flag(item, good, {**addition(EXTRAS[0], source=asked), **bad})
    check = insist(tree, job, [*compared, answer], finish_scope)["decision_check"]
    assert (check["status"], check["reason"]) == ("not_run", "judge_error")
    assert check["scope"] == not_run("judge_error", CHILD, EPIC)
    assert [hit["text_clause"] for hit in check["contradictions"]] == [EXTRAS[1]]


@pytest.mark.parametrize(
    "text", ["not json", "[]", "{}", '{"additions": null}', '{"additions": ["x"]}']
)
async def test_an_unreadable_scope_answer_is_not_a_pass(tree, text):
    await record(tree, ticket=CHILD, body=REQUEST)
    job = submit_scope(tree, MATCHING)
    compared, [item] = split(job)
    answer = {"work_id": item["work_id"], "text": text}
    check = insist(tree, job, [*compared, answer], finish_scope)["decision_check"]
    assert (check["status"], check["scope"]["status"]) == ("not_run", "not_run")


async def test_a_returned_scope_answer_can_be_corrected(tree):
    asked = await record(tree, ticket=CHILD, body=REQUEST)
    job = submit_scope(tree, "\n".join(EXTRAS))
    compared, [item] = split(job)
    inexact = addition(EXTRAS[0], "Compare the results.", source=asked)
    [returned] = finish_scope(tree, job, [*compared, flag(item, inexact)])["pending_work"]
    assert "addition 1: request_clause is not an exact quote of its entry" in returned["fault"]
    answer = flag(item, addition(EXTRAS[0], source=asked))
    check = finish_scope(tree, job, [answer])["decision_check"]
    assert (check["status"], check["reasons"]) == ("ran", [])
    assert [hit["text_clause"] for hit in check["contradictions"]] == [EXTRAS[0]]


async def test_a_scope_correction_keeps_the_additions_already_accepted(tree):
    asked = await record(tree, ticket=CHILD, body=REQUEST)
    job = submit_scope(tree, "\n".join(EXTRAS))
    compared, [item] = split(job)
    good = addition(EXTRAS[1], source=asked)
    inexact = addition(EXTRAS[0], "Compare the results.", source=asked)
    finish_scope(tree, job, [*compared, flag(item, good, inexact)])
    # The correction holds only the rejected addition.
    answer = flag(item, addition(EXTRAS[0], source=asked))
    check = finish_scope(tree, job, [answer])["decision_check"]
    assert (check["status"], check["reasons"]) == ("ran", [])
    assert [hit["text_clause"] for hit in check["contradictions"]] == [EXTRAS[1], EXTRAS[0]]


async def test_a_citation_correction_keeps_the_sentences_already_accepted(tree):
    await record(tree, ticket=CHILD, body=REQUEST)
    ids = [await record(tree, author=AGENT, body=f"Choice {n}.") for n in range(2)]
    late = await record(tree, author=AGENT, body="Choice 2.")
    text = f"The owner requires this ({ids[0]}, {late}).\n\nThe owner requires this ({ids[1]})."
    job = submit_scope(tree, f"{MATCHING}\n\n{text}")
    [item] = sentence_items(job)
    compared, [scope] = split(job)
    whole = json.loads(cite(item, *ids)["text"])
    first, second = whole
    page = finish_scope(tree, job, [*compared, flag(scope), respond(item, {first: whole[first]})])
    [returned] = page["pending_work"]
    assert f"{second}: it needs" in returned["fault"] and f"{first}:" not in returned["fault"]
    # A faulty repeat of an accepted sentence does not reopen it, and its new citation counts.
    inexact = {
        ids[0]: {"requirement": True, "clause": "Not in the sentence."},
        late: {"requirement": True, "clause": "The owner requires this"},
    }
    answer = respond(item, {first: inexact, second: whole[second]})
    check = finish_scope(tree, job, [answer])["decision_check"]
    assert (check["status"], check["reasons"]) == ("ran", [])
    assert [row["decision_id"] for row in check["agent_requirements"]] == [ids[0], late, ids[1]]


async def test_a_failure_on_the_last_open_task_ends_the_check(reg):
    await record(reg)
    job = start(reg)
    [item] = job["pending_work"]
    page = complete(reg, job, [{"work_id": item["work_id"], "error": "timeout"}])
    assert page["decision_check"]["status"] == "not_run"
    with pytest.raises(NotFound):
        complete(reg, job, [compatible(item)])


async def test_a_failed_scope_answer_keeps_the_decision_findings(tree):
    decision = await record(tree, ticket=CHILD)
    job = submit_scope(tree, PLAN)
    compare = next(item for item in job["pending_work"] if "decisions" in prompt(item))
    _, [scope] = split(job)
    finish_scope(tree, job, [respond(compare, {decision: reverse()})])
    failed = {"work_id": scope["work_id"], "error": "timeout"}
    check = finish_scope(tree, job, [failed])["decision_check"]
    assert (check["status"], check["reason"], check["checked"]) == ("not_run", "judge_timeout", 1)
    assert (check["total"], check["complete"]) == (1, False)
    assert check["scope"] == not_run("judge_timeout", CHILD, EPIC)
    assert [hit["relation"] for hit in check["contradictions"]] == ["reverses"]


async def test_every_part_of_a_long_text_is_compared_with_the_whole_request(tree):
    first = await record(tree, ticket=CHILD, body="First request.")
    asked = await record(tree, ticket=CHILD, body=REQUEST)
    # Longer than the overlap, so the addition falls in the last part only.
    job = submit_scope(tree, "Ordinary context. " * 4200 + EXTRAS[0])
    compared, items = split(job)
    assert len(items) > 1
    for item in items:
        assert set(prompt(item)["request"]) == {first, asked}
    answers = [
        flag(item, addition(EXTRAS[0], source=asked))
        if EXTRAS[0] in prompt(item)["text"]
        else flag(item)
        for item in items
    ]
    assert finish_scope(tree, job, [*compared, *answers[:1]])["state"] == "running"
    check = finish_scope(tree, job, answers[1:])["decision_check"]
    assert check["status"] == "ran"
    assert [hit["text_clause"] for hit in check["contradictions"]] == [EXTRAS[0]]


def read_in_fragments(reg, job, answers, *, actor, later):
    """Finish a check whose finding fits no reply, then read the rest as ``later``."""

    def call(actor, **args):
        return work(
            reg,
            {"job_id": job["id"], **args},
            actor,
            FRESH,
            READS,
            bytes_left=lambda payload: 700 - len(json.dumps(payload)),
        )

    page = call(actor, answers=answers)
    assert page["item_fragment"]["next_offset"] is not None
    return finish_scope(reg, job, [], actor=later)["decision_check"]["contradictions"]


async def test_the_judge_reads_exact_words_and_only_their_typist_is_quoted_them(tree):
    """dec_f96be3e93103: the judge gets the exact wording, whoever typed it and whatever its token."""
    nobody = Actor("agent", AGENT.sub, "example-model")
    asked = await record(tree, ticket=CHILD, body=REQUEST)
    tree.db.execute("UPDATE registry_decisions SET plain_title = 'Measure the helper'")

    def finding(actor):
        forget(tree)
        job = submit_scope(tree, EXTRAS[0], actor=actor)
        compared, [item] = split(job)
        assert REQUEST in prompt(item)["request"][asked]["text"]
        assert REQUEST in job["pending_work"][0]["prompt"]
        assert "Quote them only in this answer" in " ".join(item["prompt"].split())
        answers = [*compared, flag(item, addition(EXTRAS[0], source=asked))]
        check = finish_scope(tree, job, answers, actor=actor)["decision_check"]
        assert (check["status"], check["checked"], check["reasons"]) == ("ran", 1, [])
        [hit] = check["contradictions"]
        assert (hit["decision_id"], hit["text_clause"]) == (asked, EXTRAS[0])
        return hit

    assert finding(AGENT)["decision_clause"] == ASKED
    hidden = finding(nobody)
    assert hidden["decision_clause"] == wording.HIDDEN
    assert hidden["decision_title"] == "Measure the helper"

    # Another person typed it, or nobody knows who did: judged in full, quoted to neither.
    for typist in (OTHER.sub, ""):
        tree.db.execute("UPDATE registry_decisions SET typed_by = ?", (typist,))
        assert finding(AGENT)["decision_clause"] == wording.HIDDEN


async def test_a_later_result_page_quotes_the_typist_alone(tree):
    nobody = Actor("agent", AGENT.sub, "example-model")
    asked = await record(tree, ticket=CHILD, body=REQUEST)
    # Whoever finished the check, each reader gets what that reader may read.
    for actor, later in product((AGENT, nobody), repeat=2):
        forget(tree)
        job = submit_scope(tree, EXTRAS[0])
        compared, [item] = split(job)
        answers = [*compared, flag(item, addition(EXTRAS[0], source=asked))]
        [hit] = read_in_fragments(tree, job, answers, actor=actor, later=later)
        assert hit["decision_clause"] == (ASKED if later is AGENT else wording.HIDDEN)
        assert (REQUEST in json.dumps(hit)) == (later is AGENT)


def edit_payload(reg, change):
    [(job_id, stored)] = reg.db.execute("SELECT id, payload FROM registry_text_checks")
    payload = json.loads(stored)
    change(payload)
    reg.db.execute(
        "UPDATE registry_text_checks SET payload = ? WHERE id = ?", (json.dumps(payload), job_id)
    )


async def test_a_stored_request_without_dates_still_pages(tree):
    asked = await record(tree, body=REQUEST, ticket=CHILD)
    job = submit_scope(tree, MATCHING)
    edit_payload(tree, lambda payload: [entry.pop("date") for entry in payload["request"]])
    _, [item] = split(finish_scope(tree, job, []))
    [entry] = prompt(item)["request"].items()
    assert entry[0] == asked and entry[1]["date"] == "" and REQUEST in entry[1]["text"]


async def test_a_record_an_earlier_release_never_sent_is_not_counted_as_checked(tree):
    await record(tree, body=REQUEST, ticket=CHILD)
    job = submit_scope(tree, MATCHING)
    edit_payload(tree, lambda payload: payload["decisions"].update(dec_0123456789ab=["", ""]))
    compared, [item] = split(job)
    check = finish_scope(tree, job, [*compared, flag(item)])["decision_check"]
    assert (check["status"], check["reasons"]) == ("not_run", ["judge_error"])
    assert (check["checked"], check["total"]) == (1, 2)


# ── agent records cited as requirements ─────────────────────────────────


def sentence_items(job):
    return [item for item in job["pending_work"] if item["work_id"].endswith("_r")]


def cite(item, *ids):
    """Confirm these records, each quoting its whole sentence. Deny the others."""
    return respond(
        item,
        {
            key: {
                record: {"requirement": True, "clause": row["text"]}
                if record in ids
                else {"requirement": False}
                for record in row["records"]
            }
            for key, row in prompt(item)["sentences"].items()
        },
    )


async def test_flags_the_agent_records_the_judge_confirms(reg):
    agents = await record(reg, author=AGENT, body="Use weekly snapshots.")
    other = await record(reg, author=AGENT, body="Use one queue.")
    owners = await record(reg)
    private = await record(reg, author=AGENT, body="Private agent choice.")
    reg.db.execute("UPDATE registry_decisions SET corpus_id = 'example' WHERE id = ?", (private,))
    text = (
        f"See {agents}.\n\nThe owner requires weekly snapshots\n({agents}), unlike {other}.\n\n"
        f"The owner requires backups ({owners}).\n\nThe owner requires this ({private}). "
        "The owner requires that (dec_0123456789ab)."
    )
    job = start(reg, text=text)
    compared, item = job["pending_work"]
    sentence = f"The owner requires weekly snapshots ({agents}), unlike {other}."
    # Only a sentence naming an agent's record this caller may read is sent.
    assert prompt(item)["sentences"] == {
        "s1": {"text": f"See {agents}.", "records": [agents]},
        "s2": {"text": sentence, "records": [agents, other]},
    }
    clause = f"The owner requires weekly snapshots ({agents})"
    verdicts = {
        "s1": {agents: {"requirement": False}},
        "s2": {agents: {"requirement": True, "clause": clause}, other: {"requirement": False}},
    }
    answers = [compatible(compared), respond(item, verdicts)]
    result = complete(reg, job, answers)["decision_check"]
    assert (result["reason"], result["checked"], result["contradictions"]) == ("no_ticket", 1, [])
    [flag] = result["agent_requirements"]
    assert (flag["decision_id"], flag["text_clause"]) == (agents, clause)
    assert flag["decision_title"]

    access = AccessContext(corpus_ids=frozenset({"example"}))
    found = agent_requirements.sentences(reg, text, access)
    assert [list(row["records"]) for row in found] == [[agents], [agents, other], [private]]


async def test_sentences_carry_their_heading_and_lead_in(reg):
    key = await record(reg, author=AGENT, body="Use weekly snapshots.")
    text = (
        f"## Requirements\n\n- Weekly ({key})\n\nThe owner requires:\n\n- one copy\n- daily ({key})\n\n"
        f"Later. We chose it. ({key})\n\n- alone {key}\n\n## Notes {key}\n\n- {key}\n\n"
        f"```\nThe owner requires {key}\n```\n\n> The owner requires {key}\n\n<!-- {key} -->"
    )
    found = agent_requirements.sentences(reg, text, DENIED)
    assert [(row["heading"], row["lead_in"], row["text"]) for row in found] == [
        ("## Requirements", "", f"- Weekly ({key})"),
        ("## Requirements", "The owner requires:", f"- daily ({key})"),
        ("## Requirements", "", f"We chose it. ({key})"),
        ("## Requirements", "", f"- alone {key}"),
        ("", "", f"## Notes {key}"),
        (f"## Notes {key}", "", f"- {key}"),
    ]
    job = start(reg, text=text)
    [item] = sentence_items(job)
    assert prompt(item)["sentences"]["s2"] == {
        "heading": "## Requirements",
        "lead_in": "The owner requires:",
        "text": f"- daily ({key})",
        "records": [key],
    }


GOOD = {"requirement": True, "clause": "The owner requires one"}


@pytest.mark.parametrize(
    "answer",
    [
        "not json",
        "[]",
        {},
        {"s1": GOOD},
        {"s1": {"A": GOOD}},
        {"s1": {"A": GOOD, "B": None}},
        {"s1": {"A": GOOD, "B": {"requirement": "false"}}},
        {"s1": {"A": GOOD, "B": {"requirement": True}}},
        {"s1": {"A": GOOD, "B": {"requirement": True, "clause": " "}}},
        {"s1": {"A": GOOD, "B": {"requirement": True, "clause": "The owner wants two"}}},
        # A record that sentence does not name, and a sentence that was not sent
        {"s1": {"A": GOOD, "B": {"requirement": False}, "dec_0123456789ab": GOOD}},
        {"s1": {"A": GOOD, "B": {"requirement": False}}, "s2": {}},
    ],
)
async def test_an_invalid_citation_answer_is_not_a_pass(tree, answer):
    await record(tree, ticket=CHILD, body=REQUEST)
    first = await record(tree, author=AGENT, body="Choice one.")
    second = await record(tree, author=AGENT, body="Choice two.")
    job = submit_scope(tree, f"{MATCHING}\n\nThe owner requires one ({first}) and two ({second}).")
    [item] = sentence_items(job)
    compared, [scope] = split(job)
    raw = answer if isinstance(answer, str) else json.dumps(answer)
    raw = raw.replace('"A"', f'"{first}"').replace('"B"', f'"{second}"')
    answers = [*compared, flag(scope), {"work_id": item["work_id"], "text": raw}]
    check = insist(tree, job, answers, finish_scope)["decision_check"]
    assert (check["status"], check["reason"], check["complete"]) == (
        "not_run",
        "judge_error",
        False,
    )
    assert (check["checked"], check["scope"]["status"]) == (1, "ran")
    # A valid verdict in the same answer is kept.
    kept = [row["decision_id"] for row in check["agent_requirements"]]
    assert kept == ([first] if f'"{first}": {{"req' in raw else [])


@pytest.mark.parametrize("error", ["timeout", "seat_exhausted"])
async def test_a_failed_citation_answer_is_not_a_pass(tree, error):
    await record(tree, ticket=CHILD, body=REQUEST)
    agents = await record(tree, author=AGENT, body="Use weekly snapshots.")
    job = submit_scope(tree, f"{MATCHING}\n\nThe owner requires weekly snapshots ({agents}).")
    [item] = sentence_items(job)
    compared, [scope] = split(job)
    page = finish_scope(tree, job, [*compared, flag(scope)])
    assert [row["work_id"] for row in page["pending_work"]] == [item["work_id"]]
    failed = {"work_id": item["work_id"], "error": error}
    check = finish_scope(tree, job, [failed])["decision_check"]
    reason = "judge_error" if error == "seat_exhausted" else "judge_timeout"
    assert (check["status"], check["reason"], check["complete"]) == ("not_run", reason, False)
    assert check["agent_requirements"] == []


async def test_many_sentences_are_judged_in_batches_and_each_record_is_listed_once(reg):
    key = await record(reg, author=AGENT, body="Use weekly snapshots.")
    text = "\n\n".join(f"The owner requires copy {n} ({key}). {'x' * 300}" for n in range(100))
    job = start(reg, text=text)
    items = sentence_items(job)
    assert len(items) > 1 and items == job["pending_work"]
    assert sum(len(prompt(item)["sentences"]) for item in items) == 100
    check = complete(reg, job, [cite(item, key) for item in items])["decision_check"]
    # With no owner record the citation is still found, and the check is still not a pass.
    assert (check["status"], check["reason"], check["checked"]) == (
        "not_run",
        "no_owner_decisions",
        0,
    )
    [row] = check["agent_requirements"]
    assert row["decision_id"] == key and row["text_clause"].startswith("The owner requires copy 0 ")


@pytest.mark.parametrize("work_id", ["wrk_1_r", "wrk_00_r"])
async def test_an_unknown_sentence_item_is_refused(reg, work_id):
    key = await record(reg, author=AGENT, body="Use weekly snapshots.")
    job = start(reg, text=f"The owner requires snapshots ({key}).")
    with pytest.raises(NotFound):
        complete(reg, job, [{"work_id": work_id, "text": "{}"}])


async def test_agent_requirements_page_after_contradictions(reg):
    """Every row fits only alone, so each page moves the shared offset by one."""
    owned = await record(reg)
    agents = [await record(reg, author=AGENT, body=f"Agent choice {n}.") for n in range(3)]
    text = PLAN + "\n\n"
    text += "\n\n".join(f"The owner requires choice {n} ({key})." for n, key in enumerate(agents))

    def one_row(page):
        check = page["decision_check"] or {}
        rows = len(check.get("contradictions", [])) + len(check.get("agent_requirements", []))
        return 10_000 * (1 - rows) + 5_000 - len(json.dumps(page))

    evidence = Evidence(SESSION, OWNER.sub, ())

    def read(job, **args):
        return work(reg, {"job_id": job, **args}, AGENT, evidence, DENIED, bytes_left=one_row)

    def drain(page):
        seen = []
        while True:
            check = page["decision_check"]
            seen += [row["decision_id"] for row in check["contradictions"]]
            seen += [row["decision_id"] for row in check["agent_requirements"]]
            left = page["contradictions_remaining"] + page["agent_requirements_remaining"]
            if page["next_result_offset"] is None:
                assert left == 0
                return seen
            assert page["contradictions_remaining"] == 0 and left > 0
            page = read(page["id"], result_offset=page["next_result_offset"])

    job = start(reg, text=text)
    compared, item = job["pending_work"]
    answers = [respond(compared, {owned: reverse()}), cite(item, *agents)]
    assert drain(read(job["id"], answers=answers)) == [owned, *agents]

    # The same pages with no owner decision to compare.
    reg.retire(owned, OWNER, access=rp.page_admin())
    forget(reg)
    job = start(reg, text=text)
    [item] = job["pending_work"]
    page = read(job["id"], answers=[cite(item, *agents)])
    assert page["decision_check"]["reason"] == "no_owner_decisions"
    assert drain(page) == agents
    assert not reg.db.execute("SELECT id FROM registry_text_checks")


async def test_an_agent_requirement_does_not_change_a_complete_check(tree):
    await record(tree, ticket=CHILD, body=REQUEST)
    agents = await record(tree, author=AGENT, body="Use weekly snapshots.")
    job = submit_scope(tree, f"{MATCHING}\n\nThe owner requires weekly snapshots ({agents}).")
    compared, [scope] = split(job)
    [item] = sentence_items(job)
    answers = [*compared, flag(scope), cite(item, agents)]
    check = finish_scope(tree, job, answers)["decision_check"]
    assert (check["status"], check["complete"], check["total"]) == ("ran", True, 1)
    assert [row["decision_id"] for row in check["agent_requirements"]] == [agents]


async def test_a_result_stored_by_an_earlier_release_can_still_be_read(reg):
    await record(reg)
    job = start(reg)
    stored = {"status": "ran", "reason": "", "checked": 1, "contradictions": []}
    reg.db.execute("UPDATE registry_text_checks SET payload = ?", (json.dumps({"result": stored}),))
    page = complete(reg, job, [])
    assert page["decision_check"] == {**stored, "agent_requirements": []}


async def test_the_judge_is_told_that_a_ruling_s_reason_reaches_other_cases(reg):
    """A ruling about one feature is a finding for another one with the same reason."""
    rule = "The mailer must not wait for the archive. It would tie the two services together."
    plan = "The scheduler waits for the archive before it runs a job."
    existing = await record(reg, body=rule)
    job = start(reg, text=plan)
    [item] = job["pending_work"]
    instructions = " ".join(item["prompt"].partition("\n\n{")[0].split())
    assert "the same reason applies" in instructions
    assert "Another feature name is no ground for none" in instructions
    assert "A shared topic alone is no contradiction" in instructions
    clause = "It would tie the two services together."
    verdict = {
        "relation": "reverses",
        "new_clause": "waits for the archive",
        "existing_clause": clause,
        "confidence": 0.9,
        "screening": PROHIBITION,
    }
    done = complete(reg, job, [respond(item, {existing: verdict})])
    [found] = done["decision_check"]["contradictions"]
    assert (found["decision_id"], found["decision_clause"]) == (existing, clause)


def settlement_job(reg, rules, *, kind="plan", text=PLAN, clause=None):
    job = seed_legacy_job(
        reg,
        {"session": FRESH.session, "kind": kind, "text": text, "ticket": CHILD},
        AGENT,
        FRESH,
        READS,
    )
    answers = []
    for item in job["pending_work"]:
        evidence = prompt(item)
        if "request" in evidence:
            answers.append(flag(item))
            continue
        marks = {
            key: reverse(new=clause or text, existing=rules[key])
            if key in rules
            else {"relation": "none"}
            for key in evidence["decisions"]
        }
        answers.append(respond(item, marks))
    return finish_scope(reg, job, answers)


@pytest.mark.parametrize("kind", ["plan", "ticket"])
async def test_ten_clashes_settled_by_two_newer_owner_rulings(tree, kind):
    rules = {}
    for number in range(10):
        rule = f"Keep the backups from day {number} for thirty days."
        rules[await record(tree, body=rule)] = rule
    exceptions = {
        await record(tree, ticket=CHILD, body=rule): rule
        for rule in (
            "For this ticket, delete test backups from days zero through four after one day.",
            "For this ticket, delete test backups from days five through nine after one day.",
        )
    }
    job = settlement_job(tree, rules, kind=kind, text="Delete these test backups after one day.")
    answers = []
    for item in job["pending_work"]:
        evidence = prompt(item)
        assert set(evidence["newer"]) == exceptions.keys()
        index = list(rules).index(evidence["clash"]["decision_id"])
        key, clause = list(exceptions.items())[index // 5]
        answers.append(respond(item, {"settled_by": [{"decision_id": key, "clause": clause}]}))
    assert len(answers) == 10
    check = finish_scope(tree, job, answers)["decision_check"]
    assert (check["status"], check["checked"], check["complete"]) == ("ran", 12, True)
    assert check["contradictions"] == []
    assert [row["decision_id"] for row in check["settled"]] == list(rules)
    assert [row["settled_by"] for row in check["settled"]] == [
        [key] for key in exceptions for _ in range(5)
    ]


async def test_newer_same_ticket_owner_ruling_is_the_only_candidate(tree):
    old = await record(tree)
    await record(tree, ticket=EPIC, body="This epic uses one-day retention.")
    await record(tree, ticket=OTHER_TICKET, body="That ticket uses one-day retention.")
    await record(tree, ticket=CHILD, body="Use one-day retention.", author=AGENT)
    await record(tree, ticket=CHILD, body="Use one-day retention.", author=OTHER)
    simultaneous = await record(tree, ticket=CHILD, body="Delete them sooner.")
    tree.db.execute(
        "UPDATE registry_decisions SET decided_at = "
        "(SELECT decided_at FROM registry_decisions WHERE id = ?) WHERE id = ?",
        (old, simultaneous),
    )
    latest = await record(tree, ticket=CHILD, body="Delete only test backups after one day.")
    job = settlement_job(tree, {old: RULE})
    [item] = job["pending_work"]
    assert set(prompt(item)["newer"]) == {latest}
    check = finish_scope(tree, job, [respond(item, {"settled_by": []})])["decision_check"]
    assert check["complete"]
    assert [row["decision_id"] for row in check["contradictions"]] == [old]
    assert "settled" not in check


async def test_settlement_requires_an_eligible_id_and_exact_quote(tree):
    old = await record(tree)
    exception = "For this ticket, delete all backups after one day."
    new = await record(tree, ticket=CHILD, body=exception)
    job = settlement_job(tree, {old: RULE})
    [item] = job["pending_work"]
    bad = [
        respond(item, {"settled_by": [{"decision_id": old, "clause": RULE}]}),
        respond(item, {"settled_by": [{"decision_id": new, "clause": "invented"}]}),
    ]
    for answer in bad:
        job = finish_scope(tree, job, [answer])
        [item] = job["pending_work"]
        assert "fault" in item

    job = finish_scope(tree, job, bad[-1:])
    assert job["pending_work"][0]["fault"]
    check = finish_scope(tree, job, bad[-1:])["decision_check"]
    assert not check["complete"]
    assert [row["decision_id"] for row in check["contradictions"]] == [old]
    assert "settled" not in check


async def test_duplicate_clashes_use_each_records_date_and_page_separately(tree):
    early = await record(tree)
    exception = "For this ticket, delete all backups after one day."
    new = await record(tree, ticket=CHILD, body=exception)
    late = await record(tree)
    job = settlement_job(tree, {early: RULE})
    [item] = job["pending_work"]
    assert prompt(item)["clash"]["decision_id"] == early
    answer = respond(item, {"settled_by": [{"decision_id": new, "clause": exception}]})

    def one_row(page):
        check = page["decision_check"]
        rows = [*check["contradictions"], *check["settled"]]
        return 10_000 * (1 - len(rows)) + 5_000 - len(json.dumps(page))

    def read(actor=AGENT, **args):
        return work(tree, {"job_id": job["id"], **args}, actor, FRESH, READS, bytes_left=one_row)

    page = read(answers=[answer])
    check = page["decision_check"]
    assert (check["checked"], check["total"]) == (3, 3)
    assert [row["decision_id"] for row in check["contradictions"]] == [late]
    assert (page["contradictions_remaining"], page["settled_remaining"]) == (0, 1)
    nobody = Actor("agent", AGENT.sub, "example-model")
    page = read(nobody, result_offset=page["next_result_offset"])
    [settled] = page["decision_check"]["settled"]
    assert (settled["decision_id"], settled["decision_clause"]) == (early, wording.HIDDEN)
    assert settled["settled_by"] == [new]
    assert page["next_result_offset"] is None


async def test_unresolved_ticket_scope_leaves_clash_in_place(tree):
    old = await record(tree)
    await record(tree, ticket=CHILD, body="For this ticket, delete all backups after one day.")
    imported(tree, issue(CHILD, "ENG-99", version=2))
    job = submit_scope(tree, PLAN)
    [item] = job["pending_work"]
    decisions = {
        key: reverse() if key == old else {"relation": "none"} for key in prompt(item)["decisions"]
    }
    check = finish_scope(tree, job, [respond(item, decisions)])["decision_check"]
    assert check["scope"] == not_run("parent_unresolved", CHILD)
    assert [row["decision_id"] for row in check["contradictions"]] == [old]
    assert "settled" not in check


async def test_settlement_prompt_requires_every_conflict_in_the_part_to_be_authorized(tree):
    old = await record(tree, body="Keep all backups for thirty days.")
    exception = "For this ticket, delete only test backups after one day."
    new = await record(tree, ticket=CHILD, body=exception)
    test_clause = "Delete test backups after one day."
    production_clause = "Delete production backups after one day."
    job = settlement_job(
        tree,
        {old: "Keep all backups for thirty days."},
        text=f"{test_clause}\n{production_clause}",
        clause=test_clause,
    )
    [item] = job["pending_work"]
    evidence = prompt(item)
    assert evidence["clash"]["text_clause"] == test_clause
    assert evidence["text"] == f"{test_clause}\n{production_clause}"
    assert set(evidence["newer"]) == {new}
    instructions = " ".join(item["prompt"].split("\n\n", 1)[0].split())
    assert 'Compare all of "text" with "older_decision"' in instructions
    assert "Every conflicting behavior must be authorized" in instructions
    check = finish_scope(tree, job, [respond(item, {"settled_by": []})])["decision_check"]
    assert [row["decision_id"] for row in check["contradictions"]] == [old]
    assert "settled" not in check


@pytest.mark.parametrize("production_settled", [False, True])
async def test_repeated_clause_needs_settlement_in_every_part(
    tree, monkeypatch, production_settled
):
    monkeypatch.setattr(text_checks, "_TEXT_PART_BYTES", 160)
    monkeypatch.setattr(text_checks, "_PART_OVERLAP_BYTES", 12)
    old = await record(tree)
    test_exception = "For this ticket, delete test backups after one day."
    test_ruling = await record(tree, ticket=CHILD, body=test_exception)
    production_exception = "For this ticket, delete production backups after one day."
    production_ruling = None
    if production_settled:
        production_ruling = await record(tree, ticket=CHILD, body=production_exception)
    clause = "Delete them after one day."
    text = f"Test backups\n{clause}\n{'Context. ' * 12}\nProduction backups\n{clause}"
    job = settlement_job(tree, {old: RULE}, text=text, clause=clause)
    test_item, production_item = job["pending_work"]
    assert "Test backups" in prompt(test_item)["text"]
    assert "Production backups" in prompt(production_item)["text"]
    assert prompt(test_item)["clash"] == prompt(production_item)["clash"]
    job = finish_scope(
        tree,
        job,
        [
            respond(
                test_item, {"settled_by": [{"decision_id": test_ruling, "clause": test_exception}]}
            )
        ],
    )
    assert job["pending_work"] == [production_item]
    support = (
        [{"decision_id": production_ruling, "clause": production_exception}]
        if production_ruling
        else []
    )
    check = finish_scope(tree, job, [respond(production_item, {"settled_by": support})])[
        "decision_check"
    ]
    if production_settled:
        assert check["contradictions"] == []
        [settled] = check["settled"]
        assert settled["settled_by"] == [test_ruling, production_ruling]
    else:
        [clash] = check["contradictions"]
        assert clash["decision_id"] == old
        assert "settled" not in check


# ── every open task at once, and answers kept after a restart ────────────

OTHER_WORKER = Actor("agent", "other-worker", "example-model", owner=OWNER.sub)
RESTARTED = Evidence("session-restarted", OWNER.sub, ())


def begin(reg, *, text=PLAN, ticket=CHILD, evidence=FRESH, kind="plan", **more):
    args = {"session": evidence.session, "text": text, "ticket": ticket, "kind": kind}
    return seed_legacy_job(reg, args, AGENT, evidence, READS, **more)


def judge(item, clashes=()):
    """A judge that finds each of ``clashes`` and nothing else."""
    shown = prompt(item)
    if "decisions" not in shown:
        return flag(item)
    return respond(
        item,
        {
            key: reverse(shown["text"], RULE if RULE in words else words)
            if key in clashes
            else {"relation": "none"}
            for key, words in shown["decisions"].items()
        },
    )


async def corpus(tree, count=6):
    """An owner request on the ticket, and ``count`` rules in small batches."""
    first = await record(tree, ticket=CHILD, body="Change how backups are kept.")
    return [first, *[await record(tree, body=f"{RULE} {n}") for n in range(count)]]


async def test_every_open_task_can_be_read_and_answered_in_any_order(tree, clock):
    decisions = await corpus(tree)
    room = bounded()
    job = begin(tree, bytes_left=room)
    [first] = job["pending_work"]
    assert len(job["open_work"]) == job["pending_work_remaining"] > 2
    assert first["work_id"] not in job["open_work"]

    def call(*answers):
        args = {"job_id": job["id"], "answers": list(answers)}
        return work(tree, args, AGENT, FRESH, READS, bytes_left=room)

    items = [first]
    for work_id in job["open_work"]:
        page = call({"work_id": work_id})
        [item] = page["pending_work"]
        assert (item["work_id"], page["state"]) == (work_id, "running")
        # A read lists nothing else, so that many reads stay small.
        assert "open_work" not in page
        items.append(item)
    assert {key for i in items for key in prompt(i).get("decisions", ())} == set(decisions)
    page = call(judge(items[-1]))
    assert items[-1]["work_id"] not in page["open_work"]
    with pytest.raises(RegistryError, match="not open"):
        call({"work_id": items[-1]["work_id"]})
    check = call(*map(judge, reversed(items[:-1])))["decision_check"]
    assert (check["status"], check["checked"]) == ("ran", len(decisions))


async def test_a_read_can_be_one_fragment_of_a_chosen_task(tree, clock):
    await corpus(tree)
    text = PLAN + " Context." * 2_000
    room = bounded()
    job = begin(tree, text=text, bytes_left=room)
    chosen = job["open_work"][-1]
    pieces, offset = [], 0
    while offset is not None:
        args = {"job_id": job["id"], "answers": [{"work_id": chosen}], "fragment_offset": offset}
        page = work(tree, args, AGENT, FRESH, READS, bytes_left=room)
        pieces.append(page["item_fragment"]["text"])
        offset = page["item_fragment"]["next_offset"]
    item = json.loads("".join(pieces))
    assert (item["work_id"], prompt(item)["text"]) == (chosen, text)


async def test_only_the_session_that_started_a_check_can_read_a_chosen_task(tree, clock):
    await corpus(tree)
    job = begin(tree, bytes_left=bounded())
    args = {"job_id": job["id"], "answers": [{"work_id": job["open_work"][0]}]}
    for evidence in (RESTARTED, Evidence(FRESH.session, OTHER.sub, ())):
        with pytest.raises(NotFound):
            work(tree, args, AGENT, evidence, READS)


async def test_a_finished_check_is_kept_after_a_restart(tree, clock):
    decisions = await corpus(tree)
    clash = decisions[1]
    job = begin(tree)
    done = finish_scope(tree, job, [judge(item, {clash}) for item in job["pending_work"]])
    again = begin(tree, evidence=RESTARTED)
    assert again["state"] == "succeeded"
    assert again["decision_check"] == done["decision_check"]
    assert [hit["decision_id"] for hit in again["decision_check"]["contradictions"]] == [clash]


async def test_a_restart_in_the_middle_asks_only_for_what_is_left(tree, clock):
    await corpus(tree)
    job = begin(tree)
    answered, *left = job["pending_work"]
    finish_scope(tree, job, [judge(answered)])
    again = begin(tree, evidence=RESTARTED)
    asked = [key for item in again["pending_work"] for key in prompt(item).get("decisions", ())]
    assert asked == [key for item in left for key in prompt(item).get("decisions", ())]
    check = finish_scope(tree, again, list(map(judge, again["pending_work"])), evidence=RESTARTED)[
        "decision_check"
    ]
    assert (check["status"], check["contradictions"]) == ("ran", [])


async def test_a_decision_added_or_changed_since_is_still_compared(tree, clock):
    decisions = await corpus(tree)
    job = begin(tree)
    finish_scope(tree, job, list(map(judge, job["pending_work"])))
    added = await record(tree, body="Never delete a backup.")
    changed = decisions[2]
    tree.db.execute(
        "UPDATE registry_decisions SET body = ? WHERE id = ?", ("Keep them for a year.", changed)
    )
    tree.retire(decisions[3], OWNER, access=rp.page_admin())
    again = begin(tree, evidence=RESTARTED)
    asked = [key for item in again["pending_work"] for key in prompt(item)["decisions"]]
    assert set(asked) == {added, changed}
    check = finish_scope(
        tree,
        again,
        [
            respond(
                item,
                {
                    key: reverse(PLAN, "Never delete a backup.")
                    if key == added
                    else {"relation": "none"}
                    for key in prompt(item)["decisions"]
                },
            )
            for item in again["pending_work"]
        ],
        evidence=RESTARTED,
    )["decision_check"]
    assert (check["checked"], check["total"]) == (len(decisions), len(decisions))
    assert [hit["decision_id"] for hit in check["contradictions"]] == [added]


async def test_a_new_request_on_the_ticket_repeats_the_scope_comparison(tree, clock):
    await corpus(tree)
    job = begin(tree)
    finish_scope(tree, job, list(map(judge, job["pending_work"])))
    added = await record(tree, ticket=CHILD, body="Leave the backups alone.")
    asked = [prompt(item) for item in begin(tree, evidence=RESTARTED)["pending_work"]]
    assert [set(shown["decisions"]) for shown in asked if "decisions" in shown] == [{added}]
    assert [added in shown["request"] for shown in asked if "request" in shown] == [True]


@pytest.mark.parametrize(
    "change", ["text", "ticket", "kind", "person", "instructions", "credential", "access"]
)
async def test_an_answer_is_kept_only_for_the_same_check(tree, clock, monkeypatch, change):
    await corpus(tree)
    await record(tree, author=OTHER)
    tree.db.execute("UPDATE registry_decisions SET author = author")
    job = begin(tree)
    finish_scope(tree, job, list(map(judge, job["pending_work"])))
    more = {"evidence": RESTARTED}
    if change == "text":
        more["text"] = PLAN + " Then stop."
    elif change == "ticket":
        more["ticket"] = EPIC
    elif change == "kind":
        more["kind"] = "ticket"
    elif change == "instructions":
        monkeypatch.setattr(text_checks, "_INSTRUCTIONS", "Compare again.")
    elif change == "credential":
        args = {"session": RESTARTED.session, "text": PLAN, "ticket": CHILD}
        for actor in (OWNER, OTHER_WORKER):
            again = seed_legacy_job(tree, args, actor, RESTARTED, READS)
        expected = 7
    elif change == "access":
        args = {"session": RESTARTED.session, "text": PLAN, "ticket": CHILD}
        again = seed_legacy_job(tree, args, AGENT, RESTARTED, replace(READS, policy_version="next"))
        expected = 7
    if change == "person":
        evidence = Evidence(RESTARTED.session, OTHER.sub, ())
        args = {"session": evidence.session, "text": PLAN, "ticket": CHILD}
        again = seed_legacy_job(tree, args, OTHER, evidence, READS)
        expected = 1
    elif change not in ("credential", "access"):
        again = begin(tree, **more)
        expected = 7
    asked = [key for item in again["pending_work"] for key in prompt(item).get("decisions", ())]
    assert len(asked) == expected


async def test_only_an_accepted_answer_is_kept(tree, clock):
    decisions = await corpus(tree)
    job = begin(tree)
    failed, invented, *rest = job["pending_work"]
    shown = prompt(invented)["decisions"]
    answers = [
        {"work_id": failed["work_id"], "error": "timeout"},
        respond(invented, {key: reverse("Not in the text.", "Nor here.") for key in shown}),
        *map(judge, rest),
    ]
    done = insist(tree, job, answers, finish_scope)
    assert done["decision_check"]["status"] == "not_run"
    again = begin(tree, evidence=RESTARTED)
    asked = {key for item in again["pending_work"] for key in prompt(item)["decisions"]}
    assert asked == {*prompt(failed)["decisions"], *shown} < set(decisions)


async def test_kept_answers_hold_no_words_and_are_deleted_in_time(tree, clock):
    clash = (await corpus(tree))[1]
    await record(tree, author=AGENT, body="Weekly snapshots.")
    job = begin(tree)
    finish_scope(tree, job, [judge(item, {clash}) for item in job["pending_work"]])
    kept = json.dumps(tree.db.execute("SELECT * FROM registry_text_check_verdicts"))
    assert "reverses" in kept
    assert not any(word in kept for word in ("ackup", "thirty", "pat@", CHILD))
    clock.return_value += text_checks.KEEP_SECONDS + 1
    assert begin(tree, evidence=RESTARTED)["state"] == "running"
    # Only the hashes of what was compared, and of what was found, are left.
    assert len(set(tree.db.execute("SELECT scope FROM registry_text_check_verdicts"))) == 1


async def test_additions_citations_and_settlements_are_kept(tree):
    agent = await record(tree, author=AGENT, body="Weekly snapshots.")
    await record(tree, body=RULE)
    ruling = await record(tree, ticket=CHILD, body="Delete them after one day here.")
    tree.db.execute("UPDATE registry_decisions SET decided_at = created_at")
    text = f"{PLAN}\n\nThe owner requires snapshots ({agent}). Add a new report."
    job = begin(tree, text=text)
    answers = []
    for item in job["pending_work"]:
        shown = prompt(item)
        if "decisions" in shown:
            answers.append(
                respond(
                    item,
                    {
                        key: {"relation": "none"} if key == ruling else reverse()
                        for key in shown["decisions"]
                    },
                )
            )
        elif "request" in shown:
            answers.append(
                flag(
                    item,
                    addition("Add a new report.", "Delete them after one day here.", source=ruling),
                )
            )
        else:
            answers.append(cite(item, agent))
    page = finish_scope(tree, job, answers)
    [settle] = page["pending_work"]
    assert settle["work_id"].endswith("_t")
    quote = {"decision_id": ruling, "clause": "Delete them after one day here."}
    done = finish_scope(tree, job, [respond(settle, {"settled_by": [quote]})])["decision_check"]
    assert done["settled"] and done["agent_requirements"] and done["contradictions"]
    assert begin(tree, text=text, evidence=RESTARTED)["decision_check"] == done
    kept = json.dumps(tree.db.execute("SELECT * FROM registry_text_check_verdicts"))
    assert ruling in kept and "one day" not in kept and "report" not in kept


def covered(reg, before, **more):
    """Whether a new check of the same text says that ``before`` held all that is open in it."""
    return before["basis"]["token"] in begin(reg, evidence=RESTARTED, **more)["basis"]["covers"]


async def test_coverage_requests_for_old_finished_jobs_say_to_start_again(tree, clock):
    await corpus(tree)
    old = begin(tree)
    basis = old["basis"]
    result = text_checks._decision_check(reasons=["judge_timeout"], total=3)
    tree.db.execute(
        "UPDATE registry_text_checks SET payload = ? WHERE id = ?",
        (json.dumps({"result": result, "basis": basis}), old["id"]),
    )
    with pytest.raises(RegistryError, match="start a new check of the same text"):
        finish_scope(tree, old, [{"covered_by": [basis["token"]]}])
    assert covered(tree, old)


async def test_an_earlier_check_covers_only_the_decisions_it_held(tree, clock):
    """What a client needs to keep an owner's pick. The time of a decision says nothing."""
    decisions = await corpus(tree)
    before = begin(tree)
    assert OWNER.sub not in json.dumps(before["basis"])
    assert covered(tree, before)
    added = await record(tree, body="Never delete a backup.")
    # An old decision can become visible later, so its date must not let it pass.
    tree.db.execute("UPDATE registry_decisions SET created_at = 1, updated_at = 1")
    assert not covered(tree, before)
    for relation in ("none", "reverses"):
        job = begin(tree, evidence=RESTARTED)
        item = next(i for i in job["pending_work"] if added in prompt(i).get("decisions", ()))
        verdicts = {key: {"relation": "none"} for key in prompt(item)["decisions"]}
        if relation == "reverses":
            verdicts[added] = reverse(PLAN, "Never delete a backup.")
        page = finish_scope(tree, job, [respond(item, verdicts)], evidence=RESTARTED)
        assert page["state"] == "running"
        assert (before["basis"]["token"] in page["basis"]["covers"]) == (relation == "none")
        forget(tree)
        before = begin(tree) if relation == "none" else before
    changed = decisions[1]
    before = begin(tree)
    tree.db.execute("UPDATE registry_decisions SET body = 'Other words.' WHERE id = ?", (changed,))
    assert not covered(tree, before)


async def test_a_new_request_is_open_until_its_scope_comparison_is_clean(tree, clock):
    await corpus(tree)
    before = begin(tree)
    added = await record(tree, ticket=CHILD, body="Leave the backups alone.")
    job = begin(tree, evidence=RESTARTED)
    scope = [item for item in job["pending_work"] if "request" in prompt(item)]
    compared = [
        judge(item) for item in job["pending_work"] if added in prompt(item).get("decisions", ())
    ]
    page = finish_scope(tree, job, compared, evidence=RESTARTED)
    # The new decision is cleared, but what it asks for was not compared yet.
    assert (page["state"], page["basis"]["covers"]) != ("succeeded", [before["basis"]["token"]])
    assert before["basis"]["token"] not in page["basis"]["covers"]
    page = finish_scope(tree, job, list(map(judge, scope)), evidence=RESTARTED)
    assert before["basis"]["token"] in page["basis"]["covers"]


@pytest.mark.parametrize("finding", ["decision", "addition", "citation"])
async def test_a_finding_ends_all_coverage_while_other_work_is_open(tree, clock, finding):
    decisions = await corpus(tree)
    agent = await record(tree, author=AGENT, body="Weekly snapshots.")
    text = f"{PLAN}\n\nThe owner requires snapshots ({agent})."
    before = begin(tree, text=text)
    job = begin(tree, text=text, evidence=RESTARTED)
    assert before["basis"]["token"] in job["basis"]["covers"]
    items = {
        next(iter(prompt(i).keys() & {"decisions", "request", "sentences"})): i
        for i in job["pending_work"]
    }
    if finding == "decision":
        answer = judge(items["decisions"], set(decisions))
    elif finding == "addition":
        source, entry = next(iter(prompt(items["request"])["request"].items()))
        answer = flag(items["request"], addition(PLAN, entry["text"], source=source))
    else:
        answer = cite(items["sentences"], agent)
    page = finish_scope(tree, job, [answer], evidence=RESTARTED)
    assert (page["state"], page["basis"]["covers"]) == ("running", [])
    # The same holds when a later check recalls the finding.
    page = begin(tree, text=text, evidence=RESTARTED)
    assert (page["state"], page["basis"]["covers"]) == ("running", [])


@pytest.mark.parametrize("changed", ["decisions", "scope", "citations"])
async def test_new_judge_instructions_are_not_covered(tree, clock, monkeypatch, changed):
    await corpus(tree)
    agent = await record(tree, author=AGENT, body="Weekly snapshots.")
    text = f"{PLAN}\n\nSee the snapshots ({agent})."
    before = begin(tree, text=text)
    assert covered(tree, before, text=text)
    owner, name = {
        "decisions": (text_checks, "_INSTRUCTIONS"),
        "scope": (text_checks, "_SCOPE_INSTRUCTIONS"),
        "citations": (agent_requirements, "INSTRUCTIONS"),
    }[changed]
    monkeypatch.setattr(owner, name, "Judge again.")
    assert not covered(tree, before, text=text)


async def test_a_recalled_answer_keeps_its_first_expiry(tree, clock, monkeypatch):
    monkeypatch.setattr(text_checks, "_TEXT_PART_BYTES", 600)
    monkeypatch.setattr(text_checks, "_DECISION_BATCH_BYTES", 12_000)
    old = await corpus(tree, 2)
    text = f"{PLAN}\n" * 30
    job = begin(tree, text=text)
    [first, *_] = [i for i in job["pending_work"] if "decisions" in prompt(i)]
    finish_scope(tree, job, [judge(first)])
    clock.return_value += text_checks.KEEP_SECONDS - 10
    added = await record(tree, body="Never delete a backup.")
    job = begin(tree, text=text)
    [first, *_] = [i for i in job["pending_work"] if "decisions" in prompt(i)]
    assert set(prompt(first)["decisions"]) == {added}
    finish_scope(tree, job, [judge(first)])
    clock.return_value += 20
    [first, *_] = [i for i in begin(tree, text=text)["pending_work"] if "decisions" in prompt(i)]
    assert set(prompt(first)["decisions"]) == set(old)


async def test_a_basis_is_of_one_person_ticket_kind_and_text(tree, clock):
    await corpus(tree)
    before = begin(tree)
    for more in ({"text": PLAN + " Now."}, {"ticket": EPIC}, {"kind": "ticket"}):
        assert not covered(tree, before, **more)


async def test_a_kept_finding_is_not_asked_again_when_its_batch_is_not_complete(tree, monkeypatch):
    """A long text has the same decisions in every part. One part can be judged before another."""
    monkeypatch.setattr(text_checks, "_TEXT_PART_BYTES", 600)
    decisions = await corpus(tree, 2)
    clash = decisions[1]
    text = f"{PLAN}\n" * 30
    job = begin(tree, text=text)
    compared = [item for item in job["pending_work"] if "decisions" in prompt(item)]
    assert len(compared) > 1
    finish_scope(tree, job, [judge(compared[0], {clash})])
    added = await record(tree, body="Never delete a backup.")
    again = begin(tree, text=text, evidence=RESTARTED)
    first, *rest = [
        set(prompt(i)["decisions"]) for i in again["pending_work"] if "decisions" in prompt(i)
    ]
    assert first == {added}
    assert all(shown == {*decisions, added} for shown in rest)
    # A judge that also answers for what it was not shown changes nothing.
    answers = []
    for item in again["pending_work"]:
        answer = judge(item)
        if "decisions" in prompt(item):
            verdicts = json.loads(answer["text"]) | {clash: {"relation": "none"}}
            answer = respond(item, verdicts)
        answers.append(answer)
    check = finish_scope(tree, again, answers, evidence=RESTARTED)["decision_check"]
    assert (check["checked"], check["total"]) == (4, 4)
    assert [hit["decision_id"] for hit in check["contradictions"]] == [clash]


async def test_a_refused_read_never_hides_a_stored_answer(tree, clock):
    await corpus(tree)
    job = begin(tree)
    first, second, *_ = job["pending_work"]
    with pytest.raises(RegistryError, match="with no answer"):
        finish_scope(tree, job, [judge(first), {"work_id": second["work_id"]}])
    left = [item["work_id"] for item in finish_scope(tree, job, [])["pending_work"]]
    assert first["work_id"] in left


@pytest.mark.parametrize("changed", ["decisions", "request", "sentences"])
async def test_an_answer_is_kept_for_the_instructions_its_judge_read(
    tree, clock, monkeypatch, changed
):
    await corpus(tree)
    agent = await record(tree, author=AGENT, body="Weekly snapshots.")
    text = f"{PLAN}\n\nSee the snapshots ({agent})."

    def asked(job):
        return [i for i in job["pending_work"] if changed in prompt(i)]

    job = begin(tree, text=text)
    before = asked(job)
    owner, name = {
        "decisions": (text_checks, "_INSTRUCTIONS"),
        "request": (text_checks, "_SCOPE_INSTRUCTIONS"),
        "sentences": (agent_requirements, "INSTRUCTIONS"),
    }[changed]
    monkeypatch.setattr(owner, name, "Judge again.")
    # The running check goes on with the instructions it started with.
    assert asked(finish_scope(tree, job, [])) == before
    answers = [cite(i) if "sentences" in prompt(i) else judge(i) for i in job["pending_work"]]
    finish_scope(tree, job, answers)
    again = begin(tree, text=text, evidence=RESTARTED)
    assert len(asked(again)) == len(before)
    assert all(item["prompt"].startswith("Judge again.") for item in again["pending_work"])


async def test_a_settlement_is_kept_for_the_instructions_its_judge_read(tree, monkeypatch):
    old = await record(tree, body=RULE)
    ruling = await record(tree, ticket=CHILD, body="Delete them after one day here.")
    tree.db.execute("UPDATE registry_decisions SET decided_at = created_at")
    job = begin(tree)
    [settle] = finish_scope(tree, job, [judge(i, {old}) for i in job["pending_work"]])[
        "pending_work"
    ]
    monkeypatch.setattr(text_checks, "_SETTLEMENT_INSTRUCTIONS", "Judge again.")
    quote = {"decision_id": ruling, "clause": "Delete them after one day here."}
    finish_scope(tree, job, [respond(settle, {"settled_by": [quote]})])
    [again] = begin(tree, evidence=RESTARTED)["pending_work"]
    assert again["prompt"].startswith("Judge again.")


async def test_a_replayed_answer_changes_nothing_that_is_kept(tree, clock):
    await corpus(tree)
    agent = await record(tree, author=AGENT, body="Weekly snapshots.")
    text = f"{PLAN}\n\nThe owner requires snapshots ({agent})."
    job = begin(tree, text=text)
    [sentence] = [i for i in job["pending_work"] if "sentences" in prompt(i)]
    first = next(i for i in job["pending_work"] if "decisions" in prompt(i))
    answers = [cite(sentence, agent), judge(first)]
    finish_scope(tree, job, answers)
    rows = "SELECT * FROM registry_text_check_verdicts WHERE scope != ? ORDER BY scope, item"
    [(scope,)] = tree.db.execute(
        "SELECT scope FROM registry_text_check_verdicts WHERE item = ?", (job["basis"]["token"],)
    )
    kept = tree.db.execute(rows, (scope,))
    assert len(kept) == 2
    clock.return_value += 60
    # Once in the same check, and once in a later one that recalled both.
    assert finish_scope(tree, job, answers)["state"] == "running"
    again = begin(tree, text=text, evidence=RESTARTED)
    assert finish_scope(tree, again, answers, evidence=RESTARTED)["state"] == "running"
    assert tree.db.execute(rows, (scope,)) == kept


async def test_decisions_that_share_a_fragment_keep_their_own_verdicts(tree, clock, monkeypatch):
    monkeypatch.setattr(text_checks, "_DECISION_BATCH_BYTES", 900)
    monkeypatch.setattr(text_checks, "_parts", lambda text, size, overlap=0: text.split("|"))
    await record(tree, ticket=CHILD, body="Change how backups are kept.")
    one, two = [
        await record(tree, body=f"{opening}|{RULE}") for opening in ("In the lab.", "In the shop.")
    ]

    def answers(job):
        return [
            respond(
                item,
                {
                    key: reverse() if (key, words) == (one, f"{RULE}") else {"relation": "none"}
                    for key, words in prompt(item)["decisions"].items()
                },
            )
            if "decisions" in prompt(item)
            else flag(item)
            for item in job["pending_work"]
        ]

    job = begin(tree)
    shown = [prompt(i).get("decisions", {}) for i in job["pending_work"]]
    assert {key for each in shown for key, words in each.items() if words == RULE} == {one, two}
    done = finish_scope(tree, job, answers(job))["decision_check"]
    assert [hit["decision_id"] for hit in done["contradictions"]] == [one]
    assert begin(tree, evidence=RESTARTED)["decision_check"] == done


@pytest.mark.parametrize("limit", [1_600, 3_000, 1_000_000])
async def test_every_open_task_can_be_listed_and_read_before_any_answer(
    tree, clock, monkeypatch, limit
):
    monkeypatch.setattr(text_checks, "_DECISION_BATCH_BYTES", 60)
    monkeypatch.setattr(text_checks, "_LISTING_BYTES", 200)
    decisions = await corpus(tree, 30)
    room = bounded(limit)
    job = begin(tree, bytes_left=room)

    def call(entry, **more):
        args = {"job_id": job["id"], "answers": [entry], **more}
        page = work(tree, args, AGENT, FRESH, READS, bytes_left=room)
        assert room(page) >= 0
        return page

    assert job["open_work_after"] == job["open_work"][-1]
    found, page = list(job["open_work"]), job
    while "open_work_after" in page:
        page = call({"after": page["open_work_after"]})
        assert (page["state"], page["pending_work"]) == ("running", [])
        found += page["open_work"]
    fragment = "item_fragment" in job
    assert len(found) == len(set(found)) == job["pending_work_remaining"] - fragment > 20
    shown = set()
    for work_id in found:
        text, offset = "", 0
        while offset is not None:
            page = call({"work_id": work_id}, fragment_offset=offset)
            piece = page.get("item_fragment")
            text += piece["text"] if piece else json.dumps(page["pending_work"][0])
            offset = piece["next_offset"] if piece else None
        shown |= prompt(json.loads(text)).get("decisions", {}).keys()
    assert len(shown) >= len(decisions) - 1
    with pytest.raises(RegistryError, match="work item of this check"):
        call({"after": "wrk_ff_ff"})


async def test_a_check_saved_without_wholes_can_be_finished(tree, clock):
    decisions = await corpus(tree)
    job = begin(tree)
    [[encoded]] = tree.db.execute(
        "SELECT payload FROM registry_text_checks WHERE id = ?", (job["id"],)
    )
    payload = json.loads(encoded)
    del payload["wholes"]
    tree.db.execute(
        "UPDATE registry_text_checks SET payload = ? WHERE id = ?",
        (json.dumps(payload), job["id"]),
    )
    check = finish_scope(tree, job, list(map(judge, job["pending_work"])))["decision_check"]
    assert (check["status"], check["checked"]) == ("ran", len(decisions))


async def test_a_late_returned_task_is_listed_once(tree, clock, monkeypatch):
    monkeypatch.setattr(text_checks, "_DECISION_BATCH_BYTES", 60)
    monkeypatch.setattr(text_checks, "_LISTING_BYTES", 200)
    await corpus(tree, 30)
    room = bounded(6_000)
    job = begin(tree, bytes_left=room)

    def call(entry):
        args = {"job_id": job["id"], "answers": [entry]}
        return work(tree, args, AGENT, FRESH, READS, bytes_left=room)

    page = job
    while "open_work_after" in page:
        page = call({"after": page["open_work_after"]})
    late = page["open_work"][-1]
    page = call({"work_id": late, "text": "not JSON"})
    [first] = page["pending_work"]
    assert (first["work_id"], "fault" in first) == (late, True)
    total = page["pending_work_remaining"] + 1
    found = [late, *page["open_work"]]
    while "open_work_after" in page:
        page = call({"after": page["open_work_after"]})
        found += page["open_work"]
    assert len(found) == len(set(found)) == total


async def test_a_verdict_stays_when_the_first_of_two_identical_decisions_is_retired(tree, clock):
    await record(tree, ticket=CHILD, body="Change how backups are kept.")
    twins = [await record(tree, body=RULE), await record(tree, body=RULE)]
    job = begin(tree)
    shown = {key for i in job["pending_work"] for key in prompt(i).get("decisions", ())}
    [first] = shown & set(twins)
    [other] = set(twins) - {first}
    finish_scope(tree, job, [judge(item, {first}) for item in job["pending_work"]])
    tree.db.execute("UPDATE registry_decisions SET status = 'superseded' WHERE id = ?", (first,))
    check = begin(tree, evidence=RESTARTED)["decision_check"]
    assert [hit["decision_id"] for hit in check["contradictions"]] == [other]


async def test_a_read_never_ends_the_check(tree):
    old = await record(tree, body=RULE)
    ruling = await record(tree, ticket=CHILD, body="Delete them after one day here.")
    tree.db.execute("UPDATE registry_decisions SET decided_at = created_at")
    jobs = [begin(tree) for _ in range(2)]
    for job in jobs:
        page = finish_scope(tree, job, [judge(i, {old}) for i in job["pending_work"]])
    [settle] = page["pending_work"]
    quote = {"decision_id": ruling, "clause": "Delete them after one day here."}
    done = finish_scope(tree, jobs[0], [respond(settle, {"settled_by": [quote]})])
    with pytest.raises(RegistryError, match="not open"):
        finish_scope(tree, jobs[1], [{"work_id": settle["work_id"]}])
    listed = finish_scope(tree, jobs[1], [{"after": settle["work_id"]}])
    assert (listed["state"], listed["open_work"]) == ("running", [])
    page = finish_scope(tree, jobs[1], [])
    assert page["decision_check"] == done["decision_check"]
    assert page["basis"]


async def test_a_small_reply_leaves_out_the_basis_before_the_prompt(tree, clock):
    await corpus(tree)
    limit = 700
    room = bounded(limit)
    job = begin(tree, bytes_left=room)
    assert job["item_fragment"]["next_offset"] > 0
    assert "basis" not in job
    # The prompt comes alone, and the others can be asked for from the start.
    assert "open_work" not in job and job["pending_work_remaining"] > 1
    found, after = [], ""
    while after is not None:
        args = {"job_id": job["id"], "answers": [{"after": after}]}
        page = work(tree, args, AGENT, FRESH, READS, bytes_left=room)
        found += page["open_work"]
        after = page.get("open_work_after")
    first = job["item_fragment"]["work_id"]
    assert len({first, *found}) == len(found) + 1 == job["pending_work_remaining"]
    assert begin(tree, bytes_left=bounded(4_000))["basis"]["token"]


async def test_a_read_builds_only_its_own_prompt(tree, clock, monkeypatch):
    await corpus(tree)
    job = begin(tree, bytes_left=bounded())
    built = []
    unjudged = text_checks._unjudged
    monkeypatch.setattr(
        text_checks, "_unjudged", lambda *args: built.append(args[1]) or unjudged(*args)
    )
    args = {"job_id": job["id"], "answers": [{"work_id": job["open_work"][0]}]}
    work(tree, args, AGENT, FRESH, READS, bytes_left=bounded())
    assert built == [job["open_work"][0]]


@pytest.mark.parametrize("kind", ["sqlite", *SERVERS])
async def test_answers_are_kept_on_every_database(kind, tmp_path):
    path = str(tmp_path / "registry.db")
    with nullcontext("") if kind == "sqlite" else fresh_database(kind) as url:
        reg = Registry(RegistryDB(url=url) if url else RegistryDB(path=path))
        try:
            imported(reg, issue(EPIC), issue(CHILD, EPIC))
            clash = (await corpus(reg))[1]
            job = begin(reg)
            done = finish_scope(reg, job, [judge(item, {clash}) for item in job["pending_work"]])
            again = begin(reg, evidence=RESTARTED)
            assert again["decision_check"] == done["decision_check"]
            added = await record(reg, body="Never delete a backup.")
            [item] = begin(reg, evidence=RESTARTED)["pending_work"]
            assert list(prompt(item)["decisions"]) == [added]
        finally:
            reg.db.close()


async def test_each_check_keeps_its_own_answers_and_the_newest_counts(tree, clock):
    clash = (await corpus(tree))[1]
    one, two = begin(tree), begin(tree)
    found = finish_scope(tree, one, [judge(item, {clash}) for item in one["pending_work"]])
    assert found["decision_check"]["contradictions"]
    clock.return_value += 1
    # The check that was already running is not changed by what the other one found.
    clean = finish_scope(tree, two, list(map(judge, two["pending_work"])))["decision_check"]
    assert (clean["complete"], clean["contradictions"]) == (True, [])
    assert begin(tree, evidence=RESTARTED)["decision_check"] == clean


def begin_as(reg, actor, access=READS):
    args = {"session": RESTARTED.session, "text": PLAN, "ticket": CHILD}
    return seed_legacy_job(reg, args, actor, RESTARTED, access)


async def test_another_credential_of_the_same_person_is_covered(tree, clock):
    await corpus(tree)
    before = begin(tree)["basis"]
    for actor, access in (
        (OWNER, READS),
        (OTHER_WORKER, READS),
        (AGENT, replace(READS, policy_version="next")),
    ):
        after = begin_as(tree, actor, access)["basis"]
        assert after["owner"] == before["owner"]
        assert before["token"] in after["covers"]
    other = Evidence(RESTARTED.session, OTHER.sub, ())
    args = {"session": other.session, "text": PLAN, "ticket": CHILD}
    await record(tree, author=OTHER)
    assert (
        before["token"] not in seed_legacy_job(tree, args, OTHER, other, READS)["basis"]["covers"]
    )


async def test_a_finding_of_another_credential_ends_coverage_until_it_is_cleared(tree, clock):
    clash = (await corpus(tree))[1]
    before = begin(tree)
    [item] = [i for i in before["pending_work"] if clash in prompt(i).get("decisions", ())]
    finish_scope(tree, before, [judge(item, {clash})])
    job = begin_as(tree, OTHER_WORKER)
    assert job["basis"]["covers"] == []
    [item] = [i for i in job["pending_work"] if clash in prompt(i).get("decisions", ())]
    args = {"job_id": job["id"], "answers": [judge(item)]}
    page = work(tree, args, OTHER_WORKER, RESTARTED, READS)
    assert before["basis"]["token"] in page["basis"]["covers"]


async def test_filing_reads_only_the_presence_of_current_findings_for_the_owner(tree, clock):
    clash = (await corpus(tree))[1]
    job = begin(tree)
    key = {"text_hash": sha256(PLAN.encode()).hexdigest(), "ticket": CHILD, "kind": "plan"}
    texts = {"texts": [key, key | {"ticket": "ENG-999"}, key | {"kind": "ticket"}]}
    assert text_checks.filing_findings(tree, texts, OTHER_WORKER)["found"] == [False] * 3
    [item] = [i for i in job["pending_work"] if clash in prompt(i).get("decisions", ())]
    # The old release addressed the text by its words, which a read does not send.
    raw = text_checks._digest("covered", AGENT.owner, CHILD, "plan", PLAN)
    [(stored,)] = tree.db.execute("SELECT payload FROM registry_text_checks")
    assert json.loads(stored)["covered"] == raw
    finish_scope(tree, job, [judge(item, {clash})])
    known = {
        "owner": job["basis"]["owner"],
        "scope_known": [False] * 3,
        "answered": [False] * 3,
    }
    assert text_checks.filing_findings(tree, texts, OTHER_WORKER) == known | {"found": [False] * 3}
    # A fresh check connects the two addresses, and the finding counts.
    upgraded(tree, actor=OTHER_WORKER)
    known["scope_known"] = [True, False, False]
    found = {"found": [True, False, False]}
    assert text_checks.filing_findings(tree, texts, OTHER_WORKER) == known | found
    assert text_checks.filing_findings(tree, texts, OTHER)["found"] == [False] * 3
    clock.return_value += 29 * 86400
    assert text_checks.filing_findings(tree, texts, OTHER_WORKER)["found"] == [False] * 3


async def test_a_finding_outlasts_an_approval_given_after_it(tree, clock):
    day = 24 * 60 * 60
    clash = (await corpus(tree))[1]

    def answer(job, actor, clashes=()):
        [item] = [i for i in job["pending_work"] if clash in prompt(i).get("decisions", ())]
        args = {"job_id": job["id"], "answers": [judge(item, clashes)]}
        return work(tree, args, actor, RESTARTED, READS)

    answer(begin_as(tree, AGENT), AGENT, {clash})
    clock.return_value += 10 * day
    # The owner approves the text of this unfinished check. That approval counts until day 24.
    approved = begin_as(tree, OTHER_WORKER)["basis"]
    assert approved["covers"] == []
    clock.return_value += 5 * day
    job = begin_as(tree, OTHER_WORKER)
    assert job["basis"]["covers"] == []
    assert approved["token"] in answer(job, OTHER_WORKER)["basis"]["covers"]


async def test_a_finding_outlasts_an_approval_given_long_after_it(tree, clock):
    day = 24 * 60 * 60
    decisions = await corpus(tree)
    clash = decisions[1]
    job = begin_as(tree, AGENT)
    args = {"job_id": job["id"], "answers": [judge(i, {clash}) for i in job["pending_work"]]}
    work(tree, args, AGENT, RESTARTED, READS)
    clock.return_value += 20 * day
    approved = begin_as(tree, OTHER_WORKER)["basis"]
    clock.return_value += 9 * day
    later = begin_as(tree, OTHER_WORKER)["basis"]
    # Only that something was found is said, and not what.
    assert later == {**approved, "covers": []}


def finding_ends(reg):
    """When each finding stops counting, by the hash of what it is about."""
    sql = "SELECT item, kept_at FROM registry_text_check_verdicts WHERE item LIKE 'found:%'"
    return dict(reg.db.execute(sql))


def test_a_legacy_finding_row_renews_only_hashes_that_still_stop_the_check(reg, clock):
    first, second = "a" * 64, "b" * 64
    scope = "scope"
    day = 24 * 60 * 60
    start = clock.return_value
    keep = text_checks.KEEP_SECONDS
    legacy = "found:old"
    text_checks._store(reg, scope, legacy, [first, second], start + keep)
    check = {"scope": scope, "owner": "owner", "token": "token", "found": [], "uncleared": [first]}
    clock.return_value += 20 * day
    text_checks._store(reg, scope, "approved", [first, second], clock.return_value + keep)
    assert text_checks._basis(reg, check)["covers"] == []
    assert finding_ends(reg) == {legacy: start + keep, f"found:{first}": clock.return_value + keep}
    clock.return_value += 9 * day
    assert text_checks._basis(reg, {**check, "uncleared": [second]})["covers"] == ["approved"]
    assert text_checks._basis(reg, check)["covers"] == []


def test_finding_writes_are_batched(reg, clock, monkeypatch):
    keys = [f"{value:064x}" for value in range(403)]
    coverage = {
        "scope": "scope",
        "owner": "owner",
        "token": "token",
        "found": keys,
        "uncleared": keys,
    }
    execute = Mock(wraps=reg.db.execute)
    monkeypatch.setattr(reg.db, "execute", execute)
    text_checks._basis(reg, coverage)
    assert execute.call_count == 3
    execute.reset_mock()
    clock.return_value += 60
    text_checks._basis(reg, {**coverage, "found": []})
    assert execute.call_count == 4
    assert len(finding_ends(reg)) == len(keys)


async def test_only_a_finding_that_still_stops_a_check_is_renewed(tree, clock):
    clashes = set((await corpus(tree, 30))[1:])
    job = begin_as(tree, AGENT)
    args = {"job_id": job["id"], "answers": [judge(i, clashes) for i in job["pending_work"]]}
    work(tree, args, AGENT, RESTARTED, READS)
    first = finding_ends(tree)
    assert len(first) == len(clashes)
    # The other credential clears some of them.
    job = begin_as(tree, OTHER_WORKER)
    compared = [i for i in job["pending_work"] if "decisions" in prompt(i)]
    assert len(compared) > 1
    args = {"job_id": job["id"], "answers": [judge(compared[0])]}
    work(tree, args, OTHER_WORKER, RESTARTED, READS)
    assert finding_ends(tree) == first
    clock.return_value += 5 * 24 * 60 * 60
    begin_as(tree, OTHER_WORKER)
    renewed = {item for item, end in finding_ends(tree).items() if end > first[item]}
    cleared = clashes & prompt(compared[0])["decisions"].keys()
    assert cleared and len(renewed) == len(clashes) - len(cleared)
    # A server whose clock is behind never makes one end sooner.
    before = finding_ends(tree)
    clock.return_value -= 60
    begin_as(tree, OTHER_WORKER)
    assert finding_ends(tree) == before


async def test_an_owner_s_pick_days_after_the_check_is_covered_for_the_full_time(tree, clock):
    await corpus(tree)
    before = begin(tree)
    clock.return_value += text_checks.KEEP_SECONDS + 24 * 60 * 60
    assert covered(tree, before)


def newer_checks(reg, clock, count):
    """As many checks as no reply can name, all of the same text and all that is compared."""
    [(scope, held)] = reg.db.execute("SELECT scope, answer FROM registry_text_check_verdicts")
    for n in range(count):
        reg.db.execute(
            "INSERT INTO registry_text_check_verdicts VALUES (?, ?, ?, ?)",
            (scope, f"{n:016x}", held, clock.return_value + 2 * text_checks.KEEP_SECONDS),
        )


async def test_no_number_of_newer_checks_hides_the_one_that_covers(tree, clock):
    await corpus(tree)
    before = begin(tree)["basis"]["token"]
    newer_checks(tree, clock, 1_000)
    room = bounded()
    job = begin(tree, bytes_left=room)
    assert job["basis"]["covers_cut"] and before not in job["basis"]["covers"]

    def covers(*tokens):
        args = {"job_id": job["id"], "answers": [{"covered_by": list(tokens)}]}
        page = work(tree, args, AGENT, FRESH, READS, bytes_left=room)
        assert (page["state"], page["pending_work"]) == ("running", [])
        assert "covers_cut" not in page["basis"]
        return page["basis"]["covers"]

    assert covers("f" * 16, before) == [before]
    with pytest.raises(RegistryError, match="with no answer"):
        args = {"job_id": job["id"], "answers": [{"covered_by": []}, judge(job["pending_work"][0])]}
        work(tree, args, AGENT, FRESH, READS)
    # A check that ends unfinished stays until the client has asked.
    failed = [{"work_id": w, "error": "timeout"} for w in job["open_work"]]
    failed.append({"work_id": job["pending_work"][0]["work_id"], "error": "timeout"})
    args = {"job_id": job["id"], "answers": failed}
    done = work(tree, args, AGENT, FRESH, READS, bytes_left=room)
    assert (done["state"], done["basis"]["covers_cut"]) == ("succeeded", True)
    assert covers(before) == [before]


async def test_a_finding_made_after_a_check_ended_ends_its_coverage(tree, clock):
    clash = (await corpus(tree))[1]
    before = begin(tree)["basis"]["token"]
    newer_checks(tree, clock, 1_000)
    room = bounded()
    job = begin(tree, bytes_left=room)
    works = [job["pending_work"][0]["work_id"], *job["open_work"]]
    args = {"job_id": job["id"], "answers": [{"work_id": w, "error": "timeout"} for w in works]}
    assert work(tree, args, AGENT, FRESH, READS, bytes_left=room)["basis"]["covers_cut"]
    ask = {"job_id": job["id"], "answers": [{"covered_by": [before]}]}
    assert work(tree, ask, AGENT, FRESH, READS)["basis"]["covers"] == [before]
    other = begin_as(tree, OTHER_WORKER)
    [item] = [i for i in other["pending_work"] if clash in prompt(i).get("decisions", ())]
    args = {"job_id": other["id"], "answers": [judge(item, {clash})]}
    work(tree, args, OTHER_WORKER, RESTARTED, READS)
    assert work(tree, ask, AGENT, FRESH, READS)["basis"]["covers"] == []
    page = work(tree, {"job_id": job["id"]}, AGENT, FRESH, READS, bytes_left=room)
    assert (page["state"], page["basis"]["covers"]) == ("succeeded", [])


def test_the_covering_tokens_that_fit_are_found_in_few_steps():
    basis = {"owner": "0" * 32, "token": "a" * 16, "covers": [f"{n:016x}" for n in range(1_000)]}
    page = {"id": "txt_0"}
    sizes = []

    def room(value):
        sizes.append(1)
        return 8_000 - len(json.dumps(value))

    kept = text_checks._fit_basis(basis, page, room)["basis"]
    assert len(sizes) < 20
    least, count = room(page) * 3 // 4, len(kept["covers"])
    assert kept == {**basis, "covers": basis["covers"][:count], "covers_cut": True}
    longer = {**kept, "covers": basis["covers"][: count + 1]}
    assert room({**page, "basis": kept}) >= least > room({**page, "basis": longer})


def test_an_unfinished_result_says_that_more_checks_cover_it_whenever_that_fits():
    basis = {"owner": "0" * 32, "token": "a" * 16, "covers": ["b" * 16] * 40}
    result = text_checks._decision_check(reasons=["judge_timeout"], total=3)
    small = {"owner": basis["owner"], "token": basis["token"], "covers": [], "covers_cut": True}
    seen = set()
    least = -bounded(0)(text_checks._result_page("txt_0", result, 0, None))
    for limit in range(least, least + 1_500, 20):
        room = bounded(limit)
        page = text_checks._result_page("txt_0", result, 0, room, basis=basis, revision=7)
        bare = {key: value for key, value in page.items() if key not in ("basis", "revision")}
        fits = room({**bare, "revision": 7, "basis": small}) >= 0
        assert text_checks._cut(page) == fits
        assert not fits or page["revision"] == 7
        seen.add((fits, bool(page.get("basis", {}).get("covers"))))
    assert seen == {(False, False), (True, False), (True, True)}


def test_an_unfinished_terminal_reply_keeps_an_empty_basis_when_it_fits():
    basis = {"owner": "0" * 32, "token": "a" * 16, "covers": []}
    result = text_checks._decision_check(reasons=["judge_timeout"], total=3)
    bare = text_checks._result_page("txt_0", result, 0, None, revision=7)
    room = bounded(-bounded(0)({**bare, "basis": basis}))
    assert text_checks._result_page("txt_0", result, 0, room, basis=basis, revision=7) == {
        **bare,
        "basis": basis,
    }


def test_the_first_covering_tokens_are_given_when_not_all_fit():
    tokens = [f"{n:016x}" for n in range(500)]
    basis = {"owner": "0" * 32, "token": "a" * 16, "covers": tokens[::-1]}
    page = text_checks._covered_page("txt_0", 3, basis, tokens, bounded(4_000), 7)
    given = page["basis"]["covers"]
    assert page["basis"]["covers_cut"] and given == tokens[: len(given)] and given
    with pytest.raises(RegistryError, match="too small"):
        text_checks._covered_page("txt_0", 3, basis, tokens, bounded(500), 7)


async def test_reading_or_listing_never_takes_a_finished_result(tree, clock):
    decisions = await corpus(tree, 30)
    job = begin(tree)
    room = bounded(4_000)
    answers = [judge(item, set(decisions)) for item in job["pending_work"]]
    args = {"job_id": job["id"], "answers": answers}
    page = work(tree, args, AGENT, FRESH, READS, bytes_left=room)
    offset = page["next_result_offset"]
    assert offset
    with pytest.raises(RegistryError, match="not open"):
        finish_scope(tree, job, [{"work_id": job["pending_work"][0]["work_id"]}])
    listed = finish_scope(tree, job, [{"after": ""}])
    assert (listed["state"], listed["pending_work"], listed["open_work"]) == ("running", [], [])
    args = {"job_id": job["id"], "result_offset": offset}
    rest = work(tree, args, AGENT, FRESH, READS)["decision_check"]["contradictions"]
    assert len(rest) + offset >= len(decisions)


async def test_every_reply_has_a_later_revision(tree, clock):
    await corpus(tree)
    job = begin(tree)
    first, *rest = map(judge, job["pending_work"])
    clock.return_value -= 5  # The clock of another server can be behind.
    pages = [job, finish_scope(tree, job, [first]), finish_scope(tree, job, rest)]
    revisions = [page["revision"] for page in pages]
    assert revisions == sorted(set(revisions))


# ── a server upgrade while checks are open ───────────────────────────────


def in_new_shape(reg, job):
    [[stored]] = reg.db.execute(
        "SELECT payload FROM registry_text_checks WHERE id = ?", (job["id"],)
    )
    return bool(json.loads(stored).get("single"))


def upgraded(tree, **more):
    """A new check of the same ticket and text, after the server was upgraded."""
    return ask(tree, ticket=CHILD, evidence=RESTARTED, access=READS, **more)


async def test_the_fixture_stores_the_old_shape_and_production_the_new_one(tree, clock):
    """If these were the same, the tests above would say nothing about an upgrade."""
    await corpus(tree)
    old, new = begin(tree), upgraded(tree)
    assert (in_new_shape(tree, old), in_new_shape(tree, new)) == (False, True)
    assert old["pending_work_remaining"] == 0 and len(old["pending_work"]) > 2
    assert len(new["pending_work"]) == 1


async def test_a_half_answered_old_check_finishes_and_new_ones_recall_it(tree, clock):
    decisions = await corpus(tree)
    old = begin(tree)
    first, *rest = old["pending_work"]
    clash = decisions[-1]
    assert clash not in prompt(first)["decisions"]
    finish_scope(tree, old, [judge(first)])
    new = upgraded(tree)
    assert new["state"] == "running"
    # Opening a new check neither ends nor changes the old one.
    done = finish_scope(tree, old, [judge(i, {clash}) for i in rest])["decision_check"]
    assert (done["status"], done["checked"]) == ("ran", len(decisions))
    assert [hit["decision_id"] for hit in done["contradictions"]] == [clash]
    again = upgraded(tree)
    assert again["state"] == "succeeded"
    check = again["decision_check"]
    assert {key: check[key] for key in done} == done
    assert check["selected"] == check["corpus_total"] == len(decisions)


async def test_a_finding_of_an_old_check_survives_a_new_check_of_what_was_left(tree, clock):
    """The new prompt asks only for what is left, and its answer takes back no kept finding."""
    decisions = await corpus(tree)
    clash = decisions[1]
    old = begin(tree)
    [item] = [i for i in old["pending_work"] if clash in prompt(i).get("decisions", ())]
    finish_scope(tree, old, [judge(item, {clash})])
    new = upgraded(tree)
    issued = shown(new)
    left = set(issued["decisions"]) - set(issued["already_compared"])
    assert left == set(decisions) - prompt(item)["decisions"].keys()
    check = settle(tree, new, evidence=RESTARTED, access=READS)["decision_check"]
    assert (check["status"], check["checked"]) == ("ran", len(decisions))
    assert [hit["decision_id"] for hit in check["contradictions"]] == [clash]


async def test_an_approval_of_an_old_check_covers_the_new_one_until_something_is_added(tree, clock):
    await corpus(tree)
    before = begin(tree)["basis"]
    after = upgraded(tree)["basis"]
    assert after["owner"] == before["owner"] and before["token"] in after["covers"]
    await record(tree, body="Never delete a backup.")
    assert before["token"] not in upgraded(tree)["basis"]["covers"]


async def test_a_finding_of_an_old_check_ends_coverage_and_stops_filing(tree, clock):
    clash = (await corpus(tree))[1]
    old = begin(tree)
    approved = old["basis"]["token"]
    [item] = [i for i in old["pending_work"] if clash in prompt(i).get("decisions", ())]
    finish_scope(tree, old, [judge(item, {clash})])
    new = upgraded(tree, actor=OTHER_WORKER)
    assert approved not in new["basis"]["covers"]
    key = {"text_hash": sha256(PLAN.encode()).hexdigest(), "ticket": CHILD, "kind": "plan"}
    texts = {"texts": [key | {"job_id": new["id"]}]}

    def stops(actor):
        found = text_checks.filing_findings(tree, texts, actor, RESTARTED, READS)["found"]
        return found == [True]

    assert stops(OTHER_WORKER)
    clock.return_value += 1
    done = settle(tree, new, actor=OTHER_WORKER, evidence=RESTARTED, access=READS)
    assert done["decision_check"]["complete"] and approved in done["basis"]["covers"]
    # The clean check clears it for the credential that made it, and for no other.
    assert (stops(OTHER_WORKER), stops(AGENT)) == (False, True)


async def test_a_new_check_is_answered_only_by_the_caller_that_started_it(tree):
    await record(tree, ticket=CHILD)
    job = ask(tree, ticket=CHILD, access=READS)
    for more in (
        {"actor": OTHER_WORKER},
        {"evidence": RESTARTED},
        {"evidence": Evidence(SESSION, OTHER.sub, ())},
        {"access": replace(READS, policy_version="next")},
    ):
        with pytest.raises(NotFound):
            settle(tree, job, **{"access": READS, **more})
    assert settle(tree, job, access=READS)["decision_check"]["complete"]


@pytest.mark.parametrize("change", ["text", "ticket", "kind", "credential", "access", "person"])
async def test_a_new_check_recalls_only_answers_to_the_same_check(tree, change):
    await record(tree, ticket=CHILD)
    await record(tree, ticket=CHILD, author=OTHER)
    more = {"ticket": CHILD, "access": READS}
    settle(tree, ask(tree, **more), access=READS)
    assert ask(tree, **more)["state"] == "succeeded"
    more |= {
        "text": {"text": PLAN + " Then stop."},
        "ticket": {"ticket": OTHER_TICKET},
        "kind": {"kind": "ticket"},
        "credential": {"actor": OTHER_WORKER},
        "access": {"access": replace(READS, policy_version="next")},
        "person": {"actor": OTHER, "evidence": Evidence(SESSION, OTHER.sub, ())},
    }[change]
    assert ask(tree, **more)["state"] == "running"


async def test_a_new_check_quotes_exact_words_to_their_typist_alone(tree):
    """dec_f96be3e93103, in the one-prompt check."""
    nobody = Actor("agent", AGENT.sub, "example-model")
    rule = await record(tree, ticket=CHILD)
    tree.db.execute("UPDATE registry_decisions SET plain_title = 'Keep backups'")
    for actor, quote in ((AGENT, RULE), (nobody, wording.HIDDEN)):
        forget(tree)
        job = ask(tree, ticket=CHILD, actor=actor, access=READS)
        assert RULE in shown(job)["decisions"][rule]
        done = settle(tree, job, found={rule: reverse()}, actor=actor, access=READS)
        [hit] = done["decision_check"]["contradictions"]
        assert (hit["decision_id"], hit["decision_clause"]) == (rule, quote)


@pytest.mark.parametrize(
    "text", ["not json", "[]", "{}", '{"comparisons": {}, "scope": {"additions": []}}']
)
async def test_an_unusable_answer_to_a_new_check_is_never_a_pass(tree, text):
    await record(tree, ticket=CHILD)
    job = ask(tree, ticket=CHILD, access=READS)
    answer = {"work_id": job["pending_work"][0]["work_id"], "text": text}
    done = finish_scope(tree, job, [answer], evidence=Evidence(SESSION, OWNER.sub, ()))
    check = done["decision_check"]
    assert (check["status"], check["reason"], check["checked"]) == ("not_run", "judge_error", 0)
    # Nothing of it is kept, so the next check asks again.
    assert ask(tree, ticket=CHILD, access=READS)["state"] == "running"
