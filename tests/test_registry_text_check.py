"""Read-only checks of synthetic ticket and plan text against owner decisions."""

from __future__ import annotations

import asyncio

import pytest

from mira.registry import Actor, set_registry
from mira.registry.access import DENIED, AccessContext
from mira.registry.db import RegistryDB
from mira.registry.service import Registry
from mira.registry.wording import HIDDEN, NOBODY, viewer_for_actor

OWNER = Actor("human", "pat@example.com")
OTHER = Actor("human", "sam@example.com")
AGENT = Actor("agent", "worker", "example-model", owner=OWNER.sub)
SESSION = "session-child"
RULE = "Keep backups for thirty days."
PLAN = "Delete all backups after one day."


@pytest.fixture
def reg(tmp_path):
    registry = Registry(RegistryDB(path=str(tmp_path / "registry.db")))
    set_registry(registry)
    yield registry
    set_registry(None)


async def record(reg, session=SESSION, *, author=OWNER, body=RULE, evidence=None):
    result = await reg.put_object(
        {
            "title": body,
            "body": body,
            "session": session,
            "branch": "feature/backups",
            "repo": "example/backups",
        },
        author,
        evidence=evidence,
    )
    return result["object"]["id"]


async def reverse(statement, candidate):
    return {
        "relation": "reverses",
        "confidence": 0.9,
        "new_clause": statement["body"],
        "existing_clause": RULE * 20,
    }


async def check(reg, text=PLAN, *, judge=reverse, access=DENIED, viewer=NOBODY, kind="plan"):
    return await reg.text_decision_check(
        text, (SESSION,), owner=OWNER.sub, judge=judge, access=access, viewer=viewer, kind=kind
    )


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
        if "ORDER BY created_at DESC, id DESC LIMIT" in sql:
            plans.extend(execute(f"EXPLAIN QUERY PLAN {sql}", params))
        return execute(sql, params)

    monkeypatch.setattr(reg.db, "execute", explain)
    result = await check(reg)
    assert result["status"] == "ran"
    assert result["checked"] == 1
    assert [hit["decision_id"] for hit in result["contradictions"]] == [expected]
    access = AccessContext(corpus_ids=frozenset({"example"}))
    with_access = await check(reg, access=access)
    assert {hit["decision_id"] for hit in with_access["contradictions"]} == {expected, private}
    assert any("USING INDEX registry_decisions_session" in row[-1] for row in plans)


async def test_returns_bounded_clauses_with_viewer_privacy(reg):
    decision = await record(reg, body=RULE * 20)
    visible = await check(reg, PLAN * 1000, viewer=viewer_for_actor(AGENT))
    assert visible["truncated"]
    assert visible["contradictions"] == [
        {
            "decision_id": decision,
            "relation": "reverses",
            "confidence": 0.9,
            "text_clause": (PLAN * 1000)[:300],
            "decision_clause": (RULE * 20)[:300],
            "decision_title": (RULE * 20)[:300],
            "author": OWNER.sub,
            "source_url": "",
        }
    ]
    hidden = await check(reg, viewer=viewer_for_actor(OTHER))
    [hit] = hidden["contradictions"]
    assert hit["decision_clause"] == HIDDEN
    assert RULE not in hit["decision_title"]

    async def hallucinated_quote(statement, candidate):
        assert RULE not in candidate["summary"]
        return {**await reverse(statement, candidate), "new_clause": RULE}

    hidden = await check(reg, judge=hallucinated_quote, viewer=viewer_for_actor(OTHER))
    assert hidden["contradictions"][0]["text_clause"] == ""


@pytest.mark.parametrize("reason", ["judge_error", "judge_timeout"])
async def test_a_failed_comparison_preserves_partial_results(reg, reason):
    good = await record(reg)
    bad = await record(reg)

    async def judge(statement, candidate):
        if candidate["id"] == bad:
            return reason
        return await reverse(statement, candidate)

    result = await check(reg, judge=judge)
    assert (result["status"], result["reason"], result["checked"]) == ("not_run", reason, 1)
    assert [hit["decision_id"] for hit in result["contradictions"]] == [good]


async def test_reports_empty_scope(reg):
    empty = await check(reg)
    assert (empty["status"], empty["reason"], empty["checked"]) == ("ran", "no_owner_decisions", 0)


async def test_caps_candidates_and_concurrency(reg):
    ids = [await record(reg) for _ in range(10)]
    seen = set()
    active = 0
    peak = 0

    async def compatible(statement, candidate):
        nonlocal active, peak
        assert statement["title"] == "Ticket"
        assert len(statement["body"]) == 20_000
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0)
        active -= 1
        seen.add(candidate["id"])
        return {"relation": "none"}

    result = await check(reg, PLAN * 1000, judge=compatible, kind="ticket")
    assert (result["status"], result["reason"]) == ("not_run", "candidates_omitted")
    assert (result["checked"], result["omitted"], result["truncated"]) == (8, 1, True)
    assert result["contradictions"] == []
    assert seen == set(ids[-8:])
    assert peak == 2
