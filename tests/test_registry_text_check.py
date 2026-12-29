"""Checks of synthetic ticket and plan text through the registry workload."""

from __future__ import annotations

import json
from itertools import product
from unittest.mock import Mock

import pytest

from mira.registry import Actor, agent_requirements, text_checks, wording
from mira.registry.access import DENIED, AccessContext
from mira.registry.db import RegistryDB
from mira.registry.decision_evidence import Evidence
from mira.registry.model import NotFound
from mira.registry.service import Registry
from mira.registry.text_checks import submit, work
from tests import registry_policy as rp
from tests.screening_steps import LARGE, PROHIBITION

OWNER = Actor("human", "pat@example.com")
OTHER = Actor("human", "sam@example.com")
AGENT = Actor("agent", "worker", "example-model", owner=OWNER.sub)
SESSION = "session-child"
RULE = "Keep backups for thirty days."
PLAN = "Delete all backups after one day."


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
    return submit(reg, {"session": SESSION, "text": text}, actor, evidence, access)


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
    expected = await record(reg, author=Actor("human", "REGISTRY-ACTOR:Pat@example.com"))
    await record(reg, author=OTHER)
    await record(reg, author=AGENT)
    elsewhere = await record(reg, "unrelated-session", body="Encrypt backups.")
    retired = await record(reg)
    superseded = await record(reg)
    reg.retire(retired, OWNER, access=rp.page_admin())
    assert reg.supersede(expected, superseded, OWNER)["applied"]
    private = await record(reg, body="Archive backups.")
    reg.db.execute("UPDATE registry_decisions SET corpus_id = ? WHERE id = ?", ("example", private))

    execute = reg.db.execute
    plans = []

    def explain(sql, params=()):
        if "AND LOWER(TRIM(author)) IN (?, ?)" in sql:
            plans.extend(execute(f"EXPLAIN QUERY PLAN {sql}", params))
        return execute(sql, params)

    monkeypatch.setattr(reg.db, "execute", explain)
    [item] = start(reg)["pending_work"]
    assert set(prompt(item)["decisions"]) == {expected, elsewhere}
    access = AccessContext(corpus_ids=frozenset({"example"}))
    [item] = start(reg, access=access)["pending_work"]
    assert set(prompt(item)["decisions"]) == {expected, elsewhere, private}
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


async def test_only_the_closest_decisions_are_compared(reg):
    """A check reads the 24 closest decisions, whatever their size, and counts the rest."""
    unrelated = [await record(reg, body=f"Paint door {n} green.") for n in range(200)]
    decisions = [await record(reg, body=RULE + " x" * 4000 + f" {n}") for n in range(30)]
    closest = await record(reg, body="Never delete backups after one day.")
    job = start(reg)
    seen = []
    answers = []
    for item in job["pending_work"]:
        included = prompt(item)["decisions"]
        seen.extend(included)
        found = {closest: reverse(existing="Never delete backups after one day.")}
        answers.append(
            respond(item, {key: found.get(key, {"relation": "none"}) for key in included})
        )
    assert seen[0] == closest
    assert set(seen) < {closest, *decisions} and not set(seen) & set(unrelated)
    assert len(seen) == text_checks.MAX_DECISIONS == 24
    result = complete(reg, job, answers)["decision_check"]
    assert (result["status"], result["complete"]) == ("not_run", False)  # No ticket.
    assert result["checked"] == result["total"] == len(seen)
    assert result["left_out"] == 231 - len(seen)
    assert [hit["decision_id"] for hit in result["contradictions"]] == [closest]


async def test_a_text_that_shares_no_word_is_still_compared(reg):
    """A check never reports a pass over nothing while there are decisions."""
    decisions = {await record(reg, body=f"Paint door {n} green.") for n in range(3)}
    job = start(reg)
    [item] = job["pending_work"]
    assert set(prompt(item)["decisions"]) == decisions
    result = complete(reg, job, [compatible(item)])["decision_check"]
    assert (result["checked"], result["total"], result["left_out"]) == (3, 3, 0)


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
    result = start(reg)["decision_check"]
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
    assert len(work_items) > 1
    assert all("timeout_seconds" not in item for item in work_items)
    for item in work_items:
        # Polling counts as a call, and each call keeps the job.
        clock.return_value += text_checks.JOB_SECONDS - 1
        assert complete(reg, job, [])["state"] == "running"
        clock.return_value += text_checks.JOB_SECONDS - 1
        job = complete(reg, job, [compatible(item)])
    check = job["decision_check"]
    assert (check["reasons"], check["checked"] + check["left_out"]) == (
        ["no_ticket"],
        len(decisions),
    )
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
    clock.return_value += text_checks.JOB_SECONDS // 2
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
    newest = repeats[-1]
    assert set(decisions) == {newest, other}
    # ``record`` stores the same words as title and body.
    assert decisions[newest].count(RULE) == 1
    job = start(reg)
    answer = respond(item, {newest: reverse(), other: {"relation": "none"}})
    check = complete(reg, job, [answer])["decision_check"]
    assert (check["checked"], check["total"]) == (5, 5)
    assert {hit["decision_id"] for hit in check["contradictions"]} == {first, *repeats}


async def test_five_hundred_decisions_need_few_judge_runs(tree, monkeypatch):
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
    page = submit(tree, args, AGENT, FRESH, READS, bytes_left=room)
    seen: dict[str, str] = {}
    calls = 1
    compared = 0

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
            compared += 1
            seen |= shown["decisions"]
            page = call(answers=[compatible(item)])
    check = page["decision_check"]
    assert (check["status"], check["reasons"]) == ("ran", [])
    assert check["checked"] == check["total"] == len(seen) == text_checks.MAX_DECISIONS
    assert (check["complete"], check["left_out"]) == (True, 507 - len(seen))
    assert all(typed[ids.index(key)].strip() in seen[key] for key in seen)
    assert "hidden" not in json.dumps(seen)
    assert compared <= text_checks.MAX_DECISIONS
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
    return submit(reg, args, actor, evidence, access)


def finish_scope(reg, job, answers, *, evidence=FRESH, actor=AGENT, access=READS):
    return work(reg, {"job_id": job["id"], "answers": answers}, actor, evidence, access)


def unscoped(reg, **kwargs):
    """The finished check of a job that has no scope item to answer."""
    job = submit_scope(reg, EXTRAS[0], **kwargs)
    compared, scope = split(job)
    assert scope == []
    kwargs.pop("ticket", None)
    if job["decision_check"]:
        return job["decision_check"]
    return finish_scope(reg, job, compared, **kwargs)["decision_check"]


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
    assert (check["status"], check["complete"]) == ("ran", True)
    assert check["scope"] == {"status": "ran", "reason": "", "tickets": [CHILD, EPIC]}
    assert [
        (note["decision_id"], note["relation"], note["text_clause"], note["step"])
        for note in check["notes"]
    ] == [(asked, "unrequested", extra, "not_requested") for extra in EXTRAS]
    # Unrequested work is a note. It asks nobody anything and stops nothing.
    assert check["contradictions"] == []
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
    [note] = check["notes"]
    assert (note["relation"], note["decision_id"]) == ("unrequested", withdrawn)
    assert note["text_clause"] == EXTRAS[0]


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

    job = submit_scope(tree, "\n".join([MATCHING, EXTRAS[0]]), ticket="eng-2")
    compared, [item] = split(job)
    assert set(prompt(item)["request"]) == {on_epic, on_child, linked}
    assert not {unrelated, untied, below, agent_made} & set(prompt(item)["request"])
    # The epic's statement asks for the plan. Nothing on these tickets asks for the addition.
    answer = flag(item, addition(EXTRAS[0], source=on_epic))
    check = finish_scope(tree, job, [*compared, answer])["decision_check"]
    assert check["scope"] == {"status": "ran", "reason": "", "tickets": [CHILD, EPIC]}
    [note] = check["notes"]
    assert (note["decision_id"], note["text_clause"]) == (on_epic, EXTRAS[0])

    _, [item] = split(submit_scope(tree, MATCHING, ticket="ENG-3"))
    assert set(prompt(item)["request"]) == {on_epic, on_child, linked, below}


@pytest.mark.parametrize("ticket", [None, "", "  "])
async def test_no_ticket_is_not_a_pass(tree, ticket):
    await record(tree, body=REQUEST, ticket=CHILD)
    check = unscoped(tree, ticket=ticket)
    assert (check["status"], check["reason"], check["checked"]) == ("not_run", "no_ticket", 1)
    assert (check["total"], check["complete"]) == (1, False)
    assert check["scope"] == not_run("no_ticket")


async def test_a_ticket_with_no_owner_record_is_not_a_pass(tree):
    await record(tree, body=EXTRAS[0], ticket=OTHER_TICKET)
    await record(tree, author=AGENT, body=EXTRAS[0], ticket=CHILD)
    await record(tree, author=OTHER, body=EXTRAS[0], ticket=EPIC)
    check = unscoped(tree)
    assert check["scope"] == not_run("no_owner_request", CHILD, EPIC)
    assert (check["status"], check["contradictions"]) == ("not_run", [])


async def test_an_unknown_parent_is_not_no_parent(tree):
    """A ticket imported before its parent is stored without the link, marked pending."""
    await record(tree, body=REQUEST, ticket="ENG-6")
    imported(tree, issue("ENG-6", "ENG-5"))
    check = unscoped(tree, ticket="ENG-6")
    assert (check["status"], check["scope"]) == ("not_run", not_run("parent_unresolved", "ENG-6"))

    # The parent arrives, itself waiting on its own parent.
    imported(tree, issue("ENG-5", "ENG-4"))
    imported(tree, issue("ENG-6", "ENG-5", version=2))
    assert unscoped(tree, ticket="ENG-6")["scope"] == not_run("parent_unresolved", "ENG-6", "ENG-5")
    imported(tree, issue("ENG-4"))
    imported(tree, issue("ENG-5", "ENG-4", version=2))
    _, [item] = split(submit_scope(tree, MATCHING, ticket="ENG-6"))
    assert len(prompt(item)["request"]) == 1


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
    job = submit_scope(tree, MATCHING, access=reader)
    compared, [item] = split(job)
    check = finish_scope(tree, job, [*compared, flag(item)], access=reader)["decision_check"]
    assert check["scope"]["tickets"] == [CHILD, EPIC]


@pytest.mark.parametrize("confidence", [0, 1, 0.5])
async def test_a_whole_number_confidence_is_accepted(tree, confidence):
    asked = await record(tree, ticket=CHILD, body=REQUEST)
    job = submit_scope(tree, EXTRAS[0])
    compared, [item] = split(job)
    found = {**addition(EXTRAS[0], source=asked), "confidence": confidence}
    check = finish_scope(tree, job, [*compared, flag(item, found)])["decision_check"]
    assert (check["status"], check["scope"]["status"]) == ("ran", "ran")
    assert [note["text_clause"] for note in check["notes"]] == [EXTRAS[0]]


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
    assert [note["text_clause"] for note in check["notes"]] == [EXTRAS[1]]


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
    assert [note["text_clause"] for note in check["notes"]] == [EXTRAS[0]]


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
    assert [note["text_clause"] for note in check["notes"]] == [EXTRAS[1], EXTRAS[0]]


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
    assert [note["text_clause"] for note in check["notes"]] == [EXTRAS[0]]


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
    asked = await record(tree)
    tree.db.execute("UPDATE registry_decisions SET plain_title = 'Keep old copies'")

    def finding(actor):
        job = submit_scope(tree, PLAN, actor=actor)
        [item] = job["pending_work"]
        assert RULE in prompt(item)["decisions"][asked]
        assert "Quote them only in this answer" in " ".join(item["prompt"].split())
        answers = [respond(item, {asked: reverse()})]
        check = finish_scope(tree, job, answers, actor=actor)["decision_check"]
        assert (check["checked"], check["reasons"]) == (1, ["no_owner_request"])
        [hit] = check["contradictions"]
        assert (hit["decision_id"], hit["text_clause"]) == (asked, PLAN)
        return hit

    assert finding(AGENT)["decision_clause"] == RULE
    hidden = finding(nobody)
    assert hidden["decision_clause"] == wording.HIDDEN
    assert hidden["decision_title"] == "Keep old copies"

    # Another person typed it, or nobody knows who did: judged in full, quoted to neither.
    for typist in (OTHER.sub, ""):
        tree.db.execute("UPDATE registry_decisions SET typed_by = ?", (typist,))
        assert finding(AGENT)["decision_clause"] == wording.HIDDEN


async def test_a_later_result_page_quotes_the_typist_alone(tree):
    nobody = Actor("agent", AGENT.sub, "example-model")
    rule = RULE + " Every copy counts." * 20
    asked = await record(tree, body=rule)
    # Whoever finished the check, each reader gets what that reader may read.
    for actor, later in product((AGENT, nobody), repeat=2):
        job = submit_scope(tree, PLAN)
        [item] = job["pending_work"]
        answers = [respond(item, {asked: reverse(existing=rule)})]
        [hit] = read_in_fragments(tree, job, answers, actor=actor, later=later)
        assert hit["decision_clause"] == (rule if later is AGENT else wording.HIDDEN)
        assert (RULE in json.dumps(hit)) == (later is AGENT)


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
    job = submit(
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
            key: {**reverse(new=clause or text, existing=rules[key]), "screening": LARGE}
            if key in rules
            else {"relation": "none"}
            for key in evidence["decisions"]
        }
        answers.append(respond(item, marks))
    return finish_scope(reg, job, answers)


@pytest.mark.parametrize("kind", ["plan", "ticket"])
async def test_ten_clashes_settled_by_two_newer_owner_rulings(tree, kind, monkeypatch):
    monkeypatch.setenv("KORY_SOURCE_DECISION_CHECKS", "on")  # Oldest decisions first.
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


async def test_duplicate_clashes_use_each_records_date_and_page_separately(tree, monkeypatch):
    monkeypatch.setenv("KORY_SOURCE_DECISION_CHECKS", "on")  # Oldest decisions first.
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
