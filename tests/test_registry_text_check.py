"""Checks of synthetic ticket and plan text through the registry workload."""

from __future__ import annotations

import json
from unittest.mock import Mock

import pytest

from mira.registry import Actor, text_checks
from mira.registry.access import DENIED, AccessContext
from mira.registry.db import RegistryDB
from mira.registry.decision_evidence import Evidence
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
