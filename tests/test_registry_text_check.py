"""Checks of synthetic ticket and plan text through the registry workload."""

from __future__ import annotations

import json
from unittest.mock import Mock

import pytest

from mira.registry import Actor, text_checks
from mira.registry.access import DENIED, AccessContext
from mira.registry.db import RegistryDB
from mira.registry.decision_evidence import Event, Evidence
from mira.registry.service import Registry
from mira.registry.text_checks import submit, work

OWNER = Actor("human", "pat@example.com")
OTHER = Actor("human", "sam@example.com")
AGENT = Actor("agent", "worker", "example-model", owner=OWNER.sub)
SESSION = "session-child"
RULE = "Keep backups for thirty days."
PLAN = "Delete all backups after one day."


@pytest.fixture
def reg(tmp_path):
    return Registry(RegistryDB(path=str(tmp_path / "registry.db")))


async def record(reg, session=SESSION, *, author=OWNER, body=RULE):
    result = await reg.put_object(
        {
            "title": body,
            "body": body,
            "session": session,
            "branch": "feature/backups",
            "repo": "example/backups",
        },
        author,
    )
    return result["object"]["id"]


def start(reg, *, text=PLAN, actor=AGENT, access=DENIED, person=OWNER.sub):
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
    }


async def test_filters_live_owner_decisions_and_respects_access(reg, monkeypatch):
    expected = await record(reg, author=Actor("human", "REGISTRY-ACTOR:Pat@example.com"))
    await record(reg, author=OTHER)
    await record(reg, author=AGENT)
    await record(reg, "unrelated-session")
    retired = await record(reg)
    superseded = await record(reg)
    reg.retire(retired, OWNER)
    assert reg.supersede(expected, superseded, OWNER)["applied"]
    private = await record(reg)
    reg.db.execute("UPDATE registry_decisions SET corpus_id = ? WHERE id = ?", ("example", private))

    execute = reg.db.execute
    plans = []

    def explain(sql, params=()):
        if "AND LOWER(TRIM(author)) IN (?, ?)" in sql:
            plans.extend(execute(f"EXPLAIN QUERY PLAN {sql}", params))
        return execute(sql, params)

    monkeypatch.setattr(reg.db, "execute", explain)
    [item] = start(reg)["pending_work"]
    assert list(prompt(item)["decisions"]) == [expected]
    access = AccessContext(corpus_ids=frozenset({"example"}))
    [item] = start(reg, access=access)["pending_work"]
    assert set(prompt(item)["decisions"]) == {expected, private}
    # A keyed session lookup: the session index or the tier index (018).
    assert any("USING INDEX" in row[-1] and "session=?" in row[-1] for row in plans)


async def test_preserves_long_links_authors_and_quotes_and_blanks_inventions(reg):
    long_owner = Actor("human", "x" * 350 + "@example.com")
    clause = "Keep each local archive for the full retention period. " * 10
    clause = clause.strip()
    link = "https://example.com/decisions/" + "x" * 350
    decision = await record(reg, author=long_owner)
    reg.db.execute(
        "UPDATE registry_decisions SET plain_summary = ?, source_url = ? WHERE id = ?",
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
    result = complete(reg, job, [answer], actor=long_owner, person=long_owner.sub)
    [hit] = result["decision_check"]["contradictions"]
    assert hit["text_clause"] == hit["decision_clause"] == ""


async def test_checks_all_thirty_decisions_including_the_oldest(reg):
    decisions = [await record(reg) for _ in range(30)]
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
    assert (result["status"], result["checked"]) == ("ran", 30)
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
    assert (result["status"], result["checked"]) == ("ran", 1)
    assert result["contradictions"][0]["text_clause"] == PLAN


async def test_missing_batch_verdict_preserves_findings_but_is_incomplete(reg):
    good = await record(reg)
    await record(reg)
    job = start(reg)
    [item] = job["pending_work"]
    result = complete(reg, job, [respond(item, {good: reverse()})])["decision_check"]
    assert (result["status"], result["reason"], result["checked"]) == ("not_run", "judge_error", 1)
    assert [hit["decision_id"] for hit in result["contradictions"]] == [good]


def test_reports_empty_scope(reg):
    result = start(reg)["decision_check"]
    assert (result["status"], result["reason"], result["checked"]) == (
        "ran",
        "no_owner_decisions",
        0,
    )


@pytest.fixture
def clock(monkeypatch):
    clock = Mock(return_value=1_000)
    monkeypatch.setattr(text_checks, "time", Mock(time=clock))
    # Exercise independent decision batches with a small synthetic corpus.
    monkeypatch.setattr(text_checks, "_DECISION_BATCH_BYTES", 240)
    return clock


def compatible(item):
    return respond(item, {key: {"relation": "none"} for key in prompt(item)["decisions"]})


async def test_text_check_can_run_across_multiple_inactivity_windows(reg, clock):
    decisions = [await record(reg) for _ in range(12)]
    job = start(reg)
    initial_time = clock.return_value
    work_items = job["pending_work"]
    assert len(work_items) > 2
    for item in work_items:
        clock.return_value += 30
        job = complete(reg, job, [compatible(item)])
        assert all(
            pending["timeout_seconds"] == text_checks.WORK_TIMEOUT_SECONDS
            for pending in job["pending_work"]
        )
    assert clock.return_value - initial_time > text_checks.WORK_TIMEOUT_SECONDS
    assert job["decision_check"]["status"] == "ran"
    assert job["decision_check"]["checked"] == len(decisions)
    assert not reg.db.execute("SELECT id FROM registry_text_checks")
    assert not reg.db.execute("SELECT work_id FROM registry_text_check_answers")


async def test_duplicate_answer_and_poll_do_not_extend_inactivity_window(reg, clock):
    for _ in range(4):
        await record(reg)
    job = start(reg)
    first, second, *_ = job["pending_work"]
    clock.return_value += 30
    job = complete(reg, job, [compatible(first)])
    clock.return_value += 50
    job = complete(reg, job, [compatible(first)])
    assert job["pending_work"][0]["timeout_seconds"] == 10
    clock.return_value += 9
    job = complete(reg, job, [])
    assert job["pending_work"][0]["timeout_seconds"] == 1
    clock.return_value += 1
    done = complete(reg, job, [])
    assert done["decision_check"]["status"] == "not_run"
    assert done["decision_check"]["reason"] == "judge_timeout"
    with pytest.raises(text_checks.NotFound, match="no such text check"):
        complete(reg, job, [compatible(second)])


async def test_next_submission_removes_abandoned_jobs_and_answers(reg, clock):
    for _ in range(4):
        await record(reg)
    abandoned = start(reg)
    [first, *_] = abandoned["pending_work"]
    assert complete(reg, abandoned, [compatible(first)])["state"] == "running"
    clock.return_value += 30
    active = start(reg)

    clock.return_value += 30
    new = start(reg)
    assert set(reg.db.execute("SELECT id FROM registry_text_checks")) == {
        (active["id"],),
        (new["id"],),
    }
    assert not reg.db.execute("SELECT work_id FROM registry_text_check_answers")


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


def said(*texts, complete=True):
    events = tuple(Event("session-parent", f"event-{i}", text) for i, text in enumerate(texts))
    return Evidence(SESSION, OWNER.sub, events, complete)


def submit_scope(reg, text, evidence, *, actor=AGENT):
    return submit(reg, {"session": SESSION, "text": text}, actor, evidence, DENIED)


def finish_scope(reg, job, answers, evidence, *, actor=AGENT):
    return work(reg, {"job_id": job["id"], "answers": answers}, actor, evidence, DENIED)


def addition(added, asked=ASKED, source="msg_1"):
    return {
        "text_clause": added,
        "request_id": source,
        "request_clause": asked,
        "confidence": 0.9,
    }


def flag(item, *additions):
    return respond(item, {"additions": list(additions)})


def test_replay_flags_each_unrequested_deliverable_and_names_both_sides(reg):
    """A plan added a corpus, a keyed outside script and an answers file nobody asked for."""
    evidence = said(REQUEST)
    job = submit_scope(reg, "\n".join([MATCHING, *EXTRAS]), evidence)
    [item] = job["pending_work"]
    assert prompt(item)["request"] == {"msg_1": REQUEST}
    done = finish_scope(reg, job, [flag(item, *map(addition, EXTRAS))], evidence)
    check = done["decision_check"]
    assert (check["status"], check["checked"]) == ("ran", 0)
    assert check["scope"] == {"status": "ran", "reason": ""}
    start = REQUEST.index(ASKED)
    source = f"session:session-parent#event-0:{start}-{start + len(ASKED)}"
    assert check["contradictions"] == [
        {
            "decision_id": "",
            "relation": "unrequested",
            "confidence": 0.9,
            "text_clause": extra,
            "decision_clause": ASKED,
            "decision_title": "",
            "author": OWNER.sub,
            "source_url": source,
        }
        for extra in EXTRAS
    ]
    assert not reg.db.execute("SELECT id FROM registry_text_checks")


def test_a_plan_that_matches_the_request_has_no_finding(reg):
    evidence = said(REQUEST)
    job = submit_scope(reg, MATCHING, evidence)
    [item] = job["pending_work"]
    check = finish_scope(reg, job, [flag(item)], evidence)["decision_check"]
    assert (check["status"], check["scope"]["status"]) == ("ran", "ran")
    assert check["contradictions"] == []


@pytest.mark.parametrize("cancelled_first", [False, True])
def test_work_the_owner_cancelled_is_unrequested(reg, cancelled_first):
    """The cancellation is judged beside the request, whichever is forwarded first."""
    asked = "Also build a synthetic test corpus of 500 documents."
    cancelled = "Drop the synthetic test corpus. I no longer want it."
    messages = [cancelled, asked] if cancelled_first else [asked, cancelled]
    evidence = said(REQUEST, *messages)
    job = submit_scope(reg, "\n".join([MATCHING, EXTRAS[0]]), evidence)
    [item] = job["pending_work"]
    request = prompt(item)["request"]
    assert list(request.values()) == [REQUEST, *messages]
    instructions = " ".join(item["prompt"].split("\n\n", 1)[0].split())
    assert "Cancelled work is no longer requested: report it" in instructions
    assert "Entries are not in time order" in instructions
    assert "whether work is still wanted, do not report it" in instructions

    source = next(key for key, text in request.items() if text == cancelled)
    answer = flag(item, addition(EXTRAS[0], cancelled, source))
    check = finish_scope(reg, job, [answer], evidence)["decision_check"]
    assert (check["status"], check["scope"]["status"]) == ("ran", "ran")
    [hit] = check["contradictions"]
    assert hit["relation"] == "unrequested"
    assert (hit["text_clause"], hit["decision_clause"]) == (EXTRAS[0], cancelled)


async def test_flags_an_addition_that_contradicts_no_decision(reg):
    decision = await record(reg)
    agent_made = await record(reg, author=AGENT, body=EXTRAS[0])
    evidence = said(REQUEST)
    job = submit_scope(reg, EXTRAS[0], evidence)
    compare, scope = job["pending_work"]
    # An agent's own record never counts as the owner's request.
    assert set(prompt(scope)["request"]) == {"msg_1", decision}
    assert agent_made not in scope["prompt"]
    # The closest request can be a decision as well as a message.
    clause = prompt(scope)["request"][decision].splitlines()[-1]
    done = finish_scope(
        reg,
        job,
        [compatible(compare), flag(scope, addition(EXTRAS[0], clause, decision))],
        evidence,
    )
    check = done["decision_check"]
    assert (check["status"], check["checked"]) == ("ran", 1)
    [hit] = check["contradictions"]
    assert (hit["relation"], hit["decision_id"]) == ("unrequested", decision)
    assert (hit["text_clause"], hit["decision_clause"]) == (EXTRAS[0], clause)


@pytest.mark.parametrize(
    ("evidence", "reason"),
    [
        (said(REQUEST, complete=False), "owner_messages_incomplete"),
        (said(complete=False), "owner_messages_incomplete"),
        (said(), "no_owner_request"),
        (said("x" * (text_checks._REQUEST_BYTES + 1)), "request_too_large"),
    ],
)
async def test_flags_nothing_and_says_so_without_the_whole_request(reg, clock, evidence, reason):
    not_run = {"status": "not_run", "reason": reason}
    empty = submit_scope(reg, EXTRAS[0], evidence)["decision_check"]
    assert (empty["reason"], empty["scope"]) == ("no_owner_decisions", not_run)

    await record(reg)
    job = submit_scope(reg, EXTRAS[0], evidence)
    [item] = job["pending_work"]
    assert "request" not in prompt(item)
    failed = submit_scope(reg, EXTRAS[0], evidence)
    with pytest.raises(text_checks.NotFound):
        finish_scope(reg, job, [{"work_id": "wrk_0_s", "text": "{}"}], evidence)
    check = finish_scope(reg, job, [compatible(item)], evidence)["decision_check"]
    clock.return_value += text_checks.WORK_TIMEOUT_SECONDS
    unanswered = finish_scope(reg, failed, [], evidence)["decision_check"]
    assert (unanswered["reason"], unanswered["scope"]) == ("no_judge", not_run)
    # The decision comparison still counts; only the scope comparison did not run.
    assert (check["status"], check["checked"], check["scope"]) == ("ran", 1, not_run)
    assert check["contradictions"] == []


@pytest.mark.parametrize(
    "bad",
    [
        addition("Invented text."),
        addition(EXTRAS[0], "Invented request."),
        addition(EXTRAS[0], source="msg_9"),
        {**addition(EXTRAS[0]), "confidence": 2},
        {"text_clause": EXTRAS[0]},
        "not an object",
    ],
)
def test_an_unquoted_addition_is_dropped_and_the_check_is_incomplete(reg, bad):
    evidence = said(REQUEST)
    job = submit_scope(reg, "\n".join(EXTRAS), evidence)
    [item] = job["pending_work"]
    answer = flag(item, addition(EXTRAS[1]), bad)
    check = finish_scope(reg, job, [answer], evidence)["decision_check"]
    assert (check["status"], check["reason"]) == ("not_run", "judge_error")
    assert check["scope"] == {"status": "not_run", "reason": "judge_error"}
    assert [hit["text_clause"] for hit in check["contradictions"]] == [EXTRAS[1]]


@pytest.mark.parametrize("text", ["not json", "[]", "{}", '{"additions": null}'])
def test_an_unreadable_scope_answer_is_not_a_pass(reg, text):
    evidence = said(REQUEST)
    job = submit_scope(reg, MATCHING, evidence)
    [item] = job["pending_work"]
    answer = {"work_id": item["work_id"], "text": text}
    check = finish_scope(reg, job, [answer], evidence)["decision_check"]
    assert (check["status"], check["scope"]["status"]) == ("not_run", "not_run")


async def test_a_missing_scope_answer_keeps_the_decision_findings(reg, clock):
    decision = await record(reg)
    evidence = said(REQUEST)
    job = submit_scope(reg, PLAN, evidence)
    compare, _ = job["pending_work"]
    finish_scope(reg, job, [respond(compare, {decision: reverse()})], evidence)
    clock.return_value += text_checks.WORK_TIMEOUT_SECONDS
    check = finish_scope(reg, job, [], evidence)["decision_check"]
    assert (check["status"], check["reason"], check["checked"]) == ("not_run", "judge_timeout", 1)
    assert check["scope"] == {"status": "not_run", "reason": "judge_timeout"}
    assert [hit["relation"] for hit in check["contradictions"]] == ["reverses"]


def test_every_part_of_a_long_text_is_compared_with_the_whole_request(reg):
    evidence = said("First request.", REQUEST)
    # Longer than the overlap, so the addition falls in the last part only.
    job = submit_scope(reg, "Ordinary context. " * 4200 + EXTRAS[0], evidence)
    items = job["pending_work"]
    assert len(items) > 1
    for item in items:
        assert prompt(item)["request"] == {"msg_1": "First request.", "msg_2": REQUEST}
    answers = [
        flag(item, addition(EXTRAS[0], source="msg_2"))
        if EXTRAS[0] in prompt(item)["text"]
        else flag(item)
        for item in items
    ]
    assert finish_scope(reg, job, answers[:1], evidence)["state"] == "running"
    check = finish_scope(reg, job, answers[1:], evidence)["decision_check"]
    assert check["status"] == "ran"
    assert [hit["text_clause"] for hit in check["contradictions"]] == [EXTRAS[0]]


async def test_a_caller_that_is_not_the_typist_never_gets_the_typed_words(reg):
    """A credential that names no person keeps the plain-wording comparison only."""
    nobody = Actor("agent", AGENT.sub, "example-model")
    evidence = said(REQUEST)
    await record(reg)
    job = submit_scope(reg, EXTRAS[0], evidence, actor=nobody)
    [item] = job["pending_work"]
    [(stored,)] = reg.db.execute("SELECT payload FROM registry_text_checks")
    done = finish_scope(reg, job, [compatible(item)], evidence, actor=nobody)
    assert done["decision_check"]["scope"]["reason"] == "owner_messages_private"
    for shown in (json.dumps(job), stored, json.dumps(done)):
        assert REQUEST not in shown and ASKED not in shown

    # The typist's own job is closed to that credential, while it runs and when it is done.
    mine = submit_scope(reg, EXTRAS[0], evidence)
    with pytest.raises(text_checks.NotFound, match="no such text check"):
        finish_scope(reg, mine, [], evidence, actor=nobody)
    compare, scope = mine["pending_work"]
    page = work(
        reg,
        {
            "job_id": mine["id"],
            "answers": [compatible(compare), flag(scope, addition(EXTRAS[0]))],
        },
        AGENT,
        evidence,
        DENIED,
        # Too small for the finding, so the finished job stays open for its next fragment.
        bytes_left=lambda payload: 500 - len(json.dumps(payload)),
    )
    assert page["state"] == "succeeded"
    assert page["item_fragment"]["next_offset"] is not None
    with pytest.raises(text_checks.NotFound, match="no such text check"):
        finish_scope(reg, mine, [], evidence, actor=nobody)
    [hit] = finish_scope(reg, mine, [], evidence)["decision_check"]["contradictions"]
    assert hit["decision_clause"] == ASKED
