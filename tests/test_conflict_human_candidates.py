"""The write-time conflict check reads a person's live records that share its words.

Every session, person, and source here is synthetic.
"""

from __future__ import annotations

import asyncio
import time

import pytest

from mira.registry import service as svc
from mira.registry.conflicts import MAX_CANDIDATES
from mira.registry.db import RegistryDB
from mira.registry.model import Actor
from mira.registry.service import Registry
from tests import registry_policy as rp
from tests.test_import_provenance import _session_run, _store_quote

AGENT = Actor("agent", "writer", "example/model")
QUOTE = "Keep the nightly export disabled for the payments ledger."
CONTRADICTS = {
    "kind": "decision",
    "title": "Enable the nightly export",
    "body": "Turn the nightly export on for the payments ledger.",
    "repo": "example/widget",
    "session": "agent-session",
    "branch": "feat/export",
}


@pytest.fixture
def reg(tmp_path):
    with rp.policy():
        yield Registry(
            RegistryDB(path=str(tmp_path / "registry.db")), judge=None, clock=lambda: 1.7e9
        )


def _human(reg: Registry, quote: str = QUOTE, identity: str = "q1") -> str:
    [oid] = _store_quote(
        reg,
        _session_run(reg),
        quote,
        source_url=f"https://example.test/messages/{identity}",
        identity=identity,
    )
    assert reg.get(oid)["authority_tier"] == "explicit_human"
    return oid


def _legacy_rule(reg: Registry, title: str) -> str:
    obj = reg._blank("decision", Actor("human", "someone@example.test"))
    obj.update(title=title, scope="org", authority_tier="legacy", source_system="mira_learned_rule")
    reg._write(obj, insert=True)
    return obj["id"]


async def test_agent_decision_with_no_anchor_or_concept_is_judged_against_a_session_import(reg):
    human_id = _human(reg)
    seen: list[str] = []

    async def judge(statement: dict, cand: dict) -> dict:
        seen.append(cand["id"])
        if cand["id"] == human_id:
            return {
                "relation": "reverses",
                "new_clause": "Turn the nightly export on",
                "existing_clause": "Keep the nightly export disabled",
            }
        return {"relation": "none", "new_clause": "", "existing_clause": ""}

    reg.judge = judge
    result = await reg.put_object(dict(CONTRADICTS), AGENT, access=rp.reader())
    obj = result["object"]
    assert reg.anchors(obj["id"]) == [] and reg._linked(obj["id"], "belongs_to") == []
    assert human_id in seen
    edges = reg.relationships(obj["id"], direction="out", type="conflicts_with")
    assert [e["target_id"] for e in edges] == [human_id]


async def test_human_records_fill_slots_after_anchors_and_ahead_of_legacy_rules(reg):
    humans = [_human(reg, f"{QUOTE} Note {i} applies.", f"h{i}") for i in range(3)]
    legacy = _legacy_rule(reg, "Nightly export rules for the payments ledger")
    obj = (await reg.put_object(dict(CONTRADICTS), AGENT, access=rp.reader()))["object"]
    ranked, remainder = reg.conflict_candidates(obj, rp.reader())
    ids = [c["id"] for c in ranked]
    assert set(ids[:3]) == set(humans)
    assert ids[3] == legacy
    assert remainder == 0 and len(ids) <= MAX_CANDIDATES

    for i in range(MAX_CANDIDATES):
        _human(reg, f"{QUOTE} Extra {i} applies.", f"x{i}")
    ranked, _ = reg.conflict_candidates(obj, rp.reader())
    assert len(ranked) == MAX_CANDIDATES
    assert legacy not in {c["id"] for c in ranked}
    assert all(c["authority_tier"] == "explicit_human" for c in ranked)


async def test_a_human_record_the_caller_cannot_read_is_not_a_candidate(reg):
    human_id = _human(reg)
    obj = (await reg.put_object(dict(CONTRADICTS), AGENT, access=rp.reader()))["object"]
    stranger = rp.reader("stranger-uuid")
    assert human_id not in {c["id"] for c in reg.conflict_candidates(obj, stranger)[0]}
    assert human_id in {c["id"] for c in reg.conflict_candidates(obj, rp.reader())[0]}
    assert human_id in {c["id"] for c in reg.conflict_candidates(obj)[0]}


async def test_inactive_agent_tier_and_unrelated_records_are_left_out(reg):
    retired = _human(reg, identity="old")
    reg.retire(retired, Actor("human", "someone@example.test"), rp.reader())
    unrelated = _human(reg, "Use tabs in the build scripts always.", "tabs")
    agent_rec = (await reg.put_object(dict(CONTRADICTS, title="Export ledger"), AGENT))["object"]
    obj = (await reg.put_object(dict(CONTRADICTS), AGENT, access=rp.reader()))["object"]
    ids = {c["id"] for c in reg.conflict_candidates(obj, rp.reader())[0]}
    assert not ids & {retired, unrelated, agent_rec["id"]}


def test_cap_and_lookup_hold_with_ten_thousand_human_records(reg):
    human_id = _human(reg)
    row = reg.get(human_id)
    for i in range(10_000):
        # Fewer shared words than the quote, so the quote ranks first.
        copy = dict(
            row,
            id=f"dec_bulk{i:06d}",
            source_id=f"bulk-{i}",
            title=f"Payments ledger note {i}",
            summary="",
            body="",
        )
        reg._write(copy, insert=True)
    obj = reg._blank("decision", AGENT)
    obj.update(title=CONTRADICTS["title"], body=CONTRADICTS["body"])
    started = time.monotonic()
    ranked, remainder = reg.conflict_candidates(obj, rp.reader())
    elapsed = time.monotonic() - started
    assert len(ranked) == MAX_CANDIDATES and remainder == 0
    assert ranked[0]["id"] == human_id
    assert elapsed < svc.WRITE_JUDGE_TIMEOUT_SECONDS


async def test_a_slow_lookup_is_queued_and_never_blocks_the_write(reg, monkeypatch):
    _human(reg)
    monkeypatch.setattr(svc, "_WRITE_CHECK_SECONDS", 0.3)
    monkeypatch.setattr(svc, "_WRITE_CHECK_SAVE_SECONDS", 0.1)
    real = Registry._human_word_candidates

    def slow(self, *args):
        time.sleep(0.5)
        return real(self, *args)

    monkeypatch.setattr(Registry, "_human_word_candidates", slow)

    async def judge(statement: dict, cand: dict) -> dict:
        return {"relation": "none", "new_clause": "", "existing_clause": ""}

    reg.judge = judge
    result = await asyncio.wait_for(
        reg.put_object(dict(CONTRADICTS), AGENT, access=rp.reader()), timeout=5
    )
    assert result["object"]["status"] == "recorded"
    assert result["object"]["conflict_check"] == "pending"
    assert result["conflict_check_reason"] == "queued"
