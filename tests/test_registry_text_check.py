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
    """Submit, and answer the scope items, so only decision comparisons are left."""
    evidence = Evidence(SESSION, person, ())
    job = submit(reg, {"session": SESSION, "text": text}, actor, evidence, access)
    scope = [flag(item) for item in job["pending_work"] if "request" in prompt(item)]
    if not scope:
        return job
    return complete(reg, job, scope, actor=actor, access=access, person=person)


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
    elsewhere = await record(reg, "unrelated-session")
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
    assert list(prompt(item)["decisions"]) == [expected, elsewhere]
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
        "not_run",
        "no_owner_decisions",
        0,
    )
    assert result["scope"] == {"status": "not_run", "reason": "no_owner_decisions"}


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
    kept = {active["id"], new["id"]}
    assert {i for (i,) in reg.db.execute("SELECT id FROM registry_text_checks")} == kept
    answered = reg.db.execute("SELECT DISTINCT job_id FROM registry_text_check_answers")
    assert {i for (i,) in answered} == kept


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


FRESH = Evidence("session-new", OWNER.sub, ())


def submit_scope(reg, text, *, evidence=FRESH, actor=AGENT):
    """A check from a new session: its evidence holds no message and no parent session."""
    return submit(reg, {"session": evidence.session, "text": text}, actor, evidence, DENIED)


def finish_scope(reg, job, answers, *, evidence=FRESH, actor=AGENT):
    return work(reg, {"job_id": job["id"], "answers": answers}, actor, evidence, DENIED)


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


async def test_replay_flags_each_unrequested_deliverable_from_a_fresh_session(reg):
    """A plan added a corpus, a keyed outside script and an answers file nobody asked for."""
    asked = await record(reg, body=REQUEST)
    agent_made = await record(reg, author=AGENT, body="\n".join(EXTRAS))
    job = submit_scope(reg, "\n".join([MATCHING, *EXTRAS]))
    compared, [item] = split(job)
    # An agent's own record authorizes nothing, so the judge never sees it as a request.
    assert list(prompt(item)["request"]) == [asked]
    assert agent_made not in json.dumps(job)
    additions = [addition(extra, source=asked) for extra in EXTRAS]
    check = finish_scope(reg, job, [*compared, flag(item, *additions)])["decision_check"]
    assert (check["status"], check["checked"]) == ("ran", 1)
    assert check["scope"] == {"status": "ran", "reason": ""}
    assert [
        (hit["decision_id"], hit["relation"], hit["text_clause"], hit["decision_clause"])
        for hit in check["contradictions"]
    ] == [(asked, "unrequested", extra, ASKED) for extra in EXTRAS]
    assert not reg.db.execute("SELECT id FROM registry_text_checks")


async def test_a_plan_that_matches_the_request_has_no_finding(reg):
    await record(reg, body=REQUEST)
    job = submit_scope(reg, MATCHING)
    compared, [item] = split(job)
    check = finish_scope(reg, job, [*compared, flag(item)])["decision_check"]
    assert (check["status"], check["scope"]["status"]) == ("ran", "ran")
    assert check["contradictions"] == []


async def test_only_an_agent_record_is_not_a_request_or_a_pass(reg):
    await record(reg, author=AGENT, body=EXTRAS[0])
    await record(reg, author=OTHER, body=EXTRAS[0])
    check = submit_scope(reg, EXTRAS[0])["decision_check"]
    assert (check["status"], check["reason"]) == ("not_run", "no_owner_decisions")
    assert check["scope"] == {"status": "not_run", "reason": "no_owner_decisions"}


async def test_work_the_owner_cancelled_is_unrequested(reg):
    """The judge sees both records with their dates, and quotes the cancellation."""
    asked = await record(reg, body="Also build a synthetic test corpus of 500 documents.")
    cancelled = "Drop the synthetic test corpus. I no longer want it."
    withdrawn = await record(reg, body=cancelled)
    reg.db.execute("UPDATE registry_decisions SET decided_at = 86400 WHERE id = ?", (asked,))
    reg.db.execute("UPDATE registry_decisions SET decided_at = 172800 WHERE id = ?", (withdrawn,))
    job = submit_scope(reg, "\n".join([MATCHING, EXTRAS[0]]))
    compared, [item] = split(job)
    request = prompt(item)["request"]
    assert request[asked]["date"] == "1970-01-02T00:00:00+00:00"
    assert request[withdrawn]["date"] == "1970-01-03T00:00:00+00:00"
    instructions = " ".join(item["prompt"].split("\n\n", 1)[0].split())
    assert "Cancelled work is no longer requested, unless an entry asks" in instructions
    assert "Report cancelled work, with the cancelling entry" in instructions
    assert "whether work is still wanted, do not report it" in instructions

    answer = flag(item, addition(EXTRAS[0], cancelled, source=withdrawn))
    check = finish_scope(reg, job, [*compared, answer])["decision_check"]
    assert (check["status"], check["scope"]["status"]) == ("ran", "ran")
    [hit] = check["contradictions"]
    assert (hit["relation"], hit["decision_id"]) == ("unrequested", withdrawn)
    assert (hit["text_clause"], hit["decision_clause"]) == (EXTRAS[0], cancelled)


async def test_signed_messages_are_extra_evidence_only(reg):
    decision = await record(reg)
    evidence = Evidence(SESSION, OWNER.sub, (Event("session-parent", "event-0", REQUEST),))
    job = submit_scope(reg, EXTRAS[0], evidence=evidence)
    compared, [item] = split(job)
    request = prompt(item)["request"]
    assert set(request) == {decision, "msg_1"}
    assert request["msg_1"] == {"text": REQUEST}
    answer = flag(item, addition(EXTRAS[0], source="msg_1"))
    check = finish_scope(reg, job, [*compared, answer], evidence=evidence)["decision_check"]
    start = REQUEST.index(ASKED)
    assert check["contradictions"] == [
        {
            "decision_id": "",
            "relation": "unrequested",
            "confidence": 0.9,
            "text_clause": EXTRAS[0],
            "decision_clause": ASKED,
            "decision_title": "",
            "author": OWNER.sub,
            "source_url": f"session:session-parent#event-0:{start}-{start + len(ASKED)}",
        }
    ]


@pytest.mark.parametrize("confidence", [0, 1, 0.5])
async def test_a_whole_number_confidence_is_accepted(reg, confidence):
    asked = await record(reg, body=REQUEST)
    job = submit_scope(reg, EXTRAS[0])
    compared, [item] = split(job)
    found = {**addition(EXTRAS[0], source=asked), "confidence": confidence}
    check = finish_scope(reg, job, [*compared, flag(item, found)])["decision_check"]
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
async def test_an_unquoted_addition_is_dropped_and_the_check_is_incomplete(reg, bad):
    asked = await record(reg, body=REQUEST)
    job = submit_scope(reg, "\n".join(EXTRAS))
    compared, [item] = split(job)
    good = addition(EXTRAS[1], source=asked)
    answer = flag(item, good, {**addition(EXTRAS[0], source=asked), **bad})
    check = finish_scope(reg, job, [*compared, answer])["decision_check"]
    assert (check["status"], check["reason"]) == ("not_run", "judge_error")
    assert check["scope"] == {"status": "not_run", "reason": "judge_error"}
    assert [hit["text_clause"] for hit in check["contradictions"]] == [EXTRAS[1]]


@pytest.mark.parametrize(
    "text", ["not json", "[]", "{}", '{"additions": null}', '{"additions": ["x"]}']
)
async def test_an_unreadable_scope_answer_is_not_a_pass(reg, text):
    await record(reg, body=REQUEST)
    job = submit_scope(reg, MATCHING)
    compared, [item] = split(job)
    answer = {"work_id": item["work_id"], "text": text}
    check = finish_scope(reg, job, [*compared, answer])["decision_check"]
    assert (check["status"], check["scope"]["status"]) == ("not_run", "not_run")


async def test_a_missing_scope_answer_keeps_the_decision_findings(reg, clock):
    decision = await record(reg)
    job = submit_scope(reg, PLAN)
    compare = next(item for item in job["pending_work"] if "decisions" in prompt(item))
    finish_scope(reg, job, [respond(compare, {decision: reverse()})])
    clock.return_value += text_checks.WORK_TIMEOUT_SECONDS
    check = finish_scope(reg, job, [])["decision_check"]
    assert (check["status"], check["reason"], check["checked"]) == ("not_run", "judge_timeout", 1)
    assert check["scope"] == {"status": "not_run", "reason": "judge_timeout"}
    assert [hit["relation"] for hit in check["contradictions"]] == ["reverses"]


async def test_every_part_of_a_long_text_is_compared_with_the_whole_request(reg):
    first = await record(reg, body="First request.")
    asked = await record(reg, body=REQUEST)
    # Longer than the overlap, so the addition falls in the last part only.
    job = submit_scope(reg, "Ordinary context. " * 4200 + EXTRAS[0])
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
    assert finish_scope(reg, job, [*compared, *answers[:1]])["state"] == "running"
    check = finish_scope(reg, job, answers[1:])["decision_check"]
    assert check["status"] == "ran"
    assert [hit["text_clause"] for hit in check["contradictions"]] == [EXTRAS[0]]


@pytest.fixture
def grouped(monkeypatch):
    """Each owner record is a prompt of its own, as when an owner has very many."""
    monkeypatch.setattr(text_checks, "_REQUEST_BYTES", 1)
    monkeypatch.setattr(text_checks, "_DECISION_BATCH_BYTES", 12_000)


async def test_an_addition_stands_only_when_no_other_group_asks_for_it(reg, grouped):
    corpus = "Build a synthetic test corpus of 500 documents for me."
    asked = await record(reg, body=corpus)
    close = await record(reg, body=REQUEST)
    # Shares the most words with the text, so it is read first.
    text = "\n".join([REQUEST, EXTRAS[0], EXTRAS[2]])
    job = submit_scope(reg, text)
    compared, [first] = split(job)
    assert list(prompt(first)["request"]) == [close]
    # The other group is no work item until the first one finds an addition.
    early = {"work_id": "wrk_0_s1", "text": '{"requested": []}'}
    with pytest.raises(text_checks.NotFound):
        finish_scope(reg, job, [early])
    found = [addition(EXTRAS[0], source=close), addition(EXTRAS[2], source=close)]
    job = finish_scope(reg, job, [*compared, flag(first, *found)])
    [confirm] = job["pending_work"]
    assert confirm["work_id"] == "wrk_0_s1"
    assert list(prompt(confirm)["request"]) == [asked]
    assert prompt(confirm)["additions"]["add_1"] == {"text": EXTRAS[0], "closest": ASKED}
    requested = {"addition_id": "add_1", "request_id": asked, "request_clause": corpus}
    done = finish_scope(reg, job, [respond(confirm, {"requested": [requested]})])
    check = done["decision_check"]
    assert (check["status"], check["scope"]["status"]) == ("ran", "ran")
    assert [hit["text_clause"] for hit in check["contradictions"]] == [EXTRAS[2]]


@pytest.mark.parametrize(
    "answer",
    [
        "not json",
        '{"requested": [{"addition_id": "add_1", "request_id": "x", "request_clause": "y"}]}',
        '{"requested": [{"addition_id": "add_9", "request_id": "%s", "request_clause": "%s"}]}',
        None,
    ],
)
async def test_an_unconfirmed_addition_is_neither_reported_nor_a_pass(reg, clock, grouped, answer):
    other = await record(reg)
    close = await record(reg, body=REQUEST)
    job = submit_scope(reg, "\n".join([REQUEST, EXTRAS[0]]))
    compared, [first] = split(job)
    job = finish_scope(reg, job, [*compared, flag(first, addition(EXTRAS[0], source=close))])
    [confirm] = job["pending_work"]
    if answer is None:
        clock.return_value += text_checks.WORK_TIMEOUT_SECONDS
        answers = []
    else:
        text = answer % (other, RULE) if "%s" in answer else answer
        answers = [{"work_id": confirm["work_id"], "text": text}]
    check = finish_scope(reg, job, answers)["decision_check"]
    assert (check["status"], check["scope"]["status"]) == ("not_run", "not_run")
    assert check["contradictions"] == []


async def test_a_plan_with_no_addition_needs_one_scope_item_however_long_the_request(reg, grouped):
    for _ in range(5):
        await record(reg, body=REQUEST)
    job = submit_scope(reg, MATCHING)
    compared, [item] = split(job)
    check = finish_scope(reg, job, [*compared, flag(item)])["decision_check"]
    assert (check["status"], check["scope"]["status"]) == ("ran", "ran")


async def test_a_caller_that_is_not_the_typist_never_gets_the_typed_words(reg):
    """A credential that names no person compares the public wording, or says it cannot."""
    nobody = Actor("agent", AGENT.sub, "example-model")
    asked = await record(reg, body=REQUEST)
    unworded = submit_scope(reg, EXTRAS[0], actor=nobody)["decision_check"]
    assert (unworded["status"], unworded["reason"]) == ("not_run", "wording_unavailable")

    public = "The owner wants the ranking helper measured inside the service."
    reg.db.execute(
        "UPDATE registry_decisions SET plain_title = ?, plain_summary = ? WHERE id = ?",
        ("Measure the ranking helper", public, asked),
    )
    evidence = Evidence("session-new", OWNER.sub, (Event("session-parent", "event-0", REQUEST),))
    job = submit_scope(reg, EXTRAS[0], actor=nobody, evidence=evidence)
    _, [item] = split(job)
    assert list(prompt(item)["request"]) == [asked]
    assert public in item["prompt"]
    [(stored,)] = reg.db.execute("SELECT payload FROM registry_text_checks")
    for shown in (json.dumps(job), stored):
        assert REQUEST not in shown and ASKED not in shown

    # One record without public wording may hold the request, so scope is not judged.
    await record(reg)
    job = submit_scope(reg, EXTRAS[0], actor=nobody)
    compared, scope = split(job)
    assert scope == []
    check = finish_scope(reg, job, compared, actor=nobody)["decision_check"]
    assert (check["status"], check["reason"], check["checked"]) == (
        "not_run",
        "wording_unavailable",
        1,
    )
    assert check["scope"] == {"status": "not_run", "reason": "wording_unavailable"}

    # The typist's own job is closed to that credential, while it runs and when it is done.
    mine = submit_scope(reg, EXTRAS[0])
    with pytest.raises(text_checks.NotFound, match="no such text check"):
        finish_scope(reg, mine, [], actor=nobody)
    compared, [item] = split(mine)
    page = work(
        reg,
        {
            "job_id": mine["id"],
            "answers": [*compared, flag(item, addition(EXTRAS[0], source=asked))],
        },
        AGENT,
        FRESH,
        DENIED,
        # Too small for the finding, so the finished job stays open for its next fragment.
        bytes_left=lambda payload: 500 - len(json.dumps(payload)),
    )
    assert page["state"] == "succeeded"
    assert page["item_fragment"]["next_offset"] is not None
    with pytest.raises(text_checks.NotFound, match="no such text check"):
        finish_scope(reg, mine, [], actor=nobody)
    [hit] = finish_scope(reg, mine, [])["decision_check"]["contradictions"]
    assert hit["decision_clause"] == ASKED
