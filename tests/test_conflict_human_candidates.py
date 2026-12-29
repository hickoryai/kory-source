"""The write-time conflict check reads a person's live records that share its words.

Every session, person, and source here is synthetic.
"""

from __future__ import annotations

import asyncio
import time
from contextlib import ExitStack

import pytest

from mira.registry import search_words
from mira.registry import service as svc
from mira.registry.conflicts import MAX_CANDIDATES
from mira.registry.db import RegistryDB
from mira.registry.model import Actor
from mira.registry.service import Registry
from tests import registry_policy as rp
from tests.screening_steps import LARGE
from tests.server_db import BACKENDS, fresh_database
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
                "screening": LARGE,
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
    reg.retire(retired, Actor("human", "someone@example.test"), rp.page_admin(rp.reader()))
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
    # Each write indexed its record; the check reads the index and writes nothing.
    started = time.monotonic()
    ranked, remainder = reg.conflict_candidates(obj, rp.reader())
    elapsed = time.monotonic() - started
    # Every sharing record past the cap is counted, so the check reads as partial.
    assert len(ranked) == MAX_CANDIDATES and remainder == 10_001 - MAX_CANDIDATES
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


async def _none(statement: dict, cand: dict) -> dict:
    return {"relation": "none", "new_clause": "", "existing_clause": ""}


def _over_cap(reg: Registry) -> list[str]:
    return [_human(reg, f"{QUOTE} Extra {i} applies.", f"x{i}") for i in range(MAX_CANDIDATES + 2)]


async def test_human_matches_past_the_cap_save_the_check_as_partial(reg):
    _over_cap(reg)
    reg.judge = _none
    out = await reg.put_object(dict(CONTRADICTS), AGENT, access=rp.reader())
    row = reg.get(out["object"]["id"])
    assert (row["conflict_check"], reg.conflict_check_reason(row["id"])) == (
        "partial",
        "candidate_limit",
    )
    ranked, remainder = reg.conflict_candidates(row, rp.reader())
    assert len(ranked) == MAX_CANDIDATES and remainder == 2


async def test_human_matches_with_every_slot_taken_still_count(reg):
    humans = _over_cap(reg)
    mine = svc._words(f"{CONTRADICTS['title']} {CONTRADICTS['body']}")
    assert reg._human_word_candidates(mine, set(), 0, rp.reader()) == ([], len(humans))
    assert reg._human_word_candidates(mine, set(humans), 3, rp.reader()) == ([], 0)


async def test_a_recheck_with_human_matches_past_the_cap_ends_partial(reg):
    humans = _over_cap(reg)
    obj = (await reg.put_object(dict(CONTRADICTS), AGENT, access=rp.reader()))["object"]
    # The recheck reads only the record's own corpus: put it in the people's.
    reg.db.execute(
        "UPDATE registry_decisions SET conflict_check = 'partial', "
        "conflict_check_reason = 'timeout', corpus_id = ? WHERE id = ?",
        (reg.get(humans[0])["corpus_id"], obj["id"]),
    )
    reg.judge = _none
    counts = await reg.recheck_conflicts()
    assert (counts["picked"], counts["over_cap"], counts["waiting"]) == (1, 1, 0)
    row = reg.get(obj["id"])
    assert (row["conflict_check"], reg.conflict_check_reason(row["id"])) == (
        "partial",
        "candidate_limit",
    )


def _statements(reg: Registry) -> list[str]:
    seen: list[str] = []
    real = reg.db.execute

    def execute(sql, params=()):
        seen.append(sql)
        return real(sql, params)

    reg.db.execute = execute
    return seen


async def test_a_check_reads_ids_and_counts_not_every_persons_text(reg):
    humans = [_human(reg, f"{QUOTE} Note {i} applies.", f"h{i}") for i in range(30)]
    _human(reg, "Use tabs in the build scripts always.", "tabs")
    search_words.catch_up(reg.db)
    obj = reg._blank("decision", AGENT)
    obj.update(title=CONTRADICTS["title"], body=CONTRADICTS["body"])
    seen = _statements(reg)
    ranked, remainder = reg.conflict_candidates(obj, rp.reader())
    assert len(ranked) == MAX_CANDIDATES and remainder == len(humans) - MAX_CANDIDATES
    text_reads = [s for s in seen if "body" in s and search_words.WORDS not in s]
    # Only the winners' full rows, read by id.
    assert text_reads and all(" id IN (" in s for s in text_reads)


async def test_the_index_follows_an_edit_and_matches_the_old_ranking(reg):
    first = _human(reg, identity="a")
    second = _human(reg, "Use tabs in the build scripts always.", "b")
    obj = reg._blank("decision", AGENT)
    obj.update(title=CONTRADICTS["title"], body=CONTRADICTS["body"])
    assert [c["id"] for c in reg.conflict_candidates(obj, rp.reader())[0]] == [first]
    # Same clock, new text: the write reindexes the row in its own transaction.
    row = reg.get(second)
    reg._write(dict(row, title="Nightly export for the payments ledger", body=""))
    ids = [c["id"] for c in reg.conflict_candidates(obj, rp.reader())[0]]
    assert set(ids) == {first, second}
    mine = svc._words(f"{obj['title']} {obj['summary']} {obj['body']}")

    def shared(oid: str) -> int:
        c = reg.get(oid)
        return len(mine & svc._words(f"{c['title']} {c['summary']} {c['body']}"))

    want = sorted(ids, key=lambda oid: (-shared(oid), -reg.get(oid)["confidence"], oid))
    assert ids == want


def test_records_the_index_has_not_reached_count_as_unread(reg):
    human_id = _human(reg)
    # A row copied in or written by an older release: no index rows yet.
    reg.db.execute(f"DELETE FROM {search_words.WORDS} WHERE object_id = ?", (human_id,))
    reg.db.execute(f"DELETE FROM {search_words.DOCS} WHERE object_id = ?", (human_id,))
    obj = reg._blank("decision", AGENT)
    obj.update(title=CONTRADICTS["title"], body=CONTRADICTS["body"])
    assert reg.conflict_candidates(obj, rp.reader()) == ([], 1)
    # The registry jobs' pass indexes it.
    search_words.catch_up(reg.db)
    ranked, remainder = reg.conflict_candidates(obj, rp.reader())
    assert [c["id"] for c in ranked] == [human_id] and remainder == 0


def test_an_identifier_matches_on_its_indexed_parts(reg):
    human_id = _human(reg, "Keep can_edit false for ledger viewers.", "ident")
    search_words.catch_up(reg.db)
    obj = reg._blank("decision", AGENT)
    obj.update(title="Set can_edit for ledger viewers", body="")
    assert [c["id"] for c in reg.conflict_candidates(obj, rp.reader())[0]] == [human_id]


def test_words_from_an_older_version_never_rank(reg):
    human_id = _human(reg)
    obj = reg._blank("decision", AGENT)
    obj.update(title=CONTRADICTS["title"], body=CONTRADICTS["body"])
    assert [c["id"] for c in reg.conflict_candidates(obj, rp.reader())[0]] == [human_id]
    # An older release rewrites the text without reindexing: the old words stay indexed.
    reg.db.execute(
        "UPDATE registry_decisions SET title = ?, summary = '', body = ?, "
        "updated_at = updated_at + 1 WHERE id = ?",
        ("Use tabs in the build scripts", "Always.", human_id),
    )
    # Not ranked on its old words, and counted once as unread.
    assert reg.conflict_candidates(obj, rp.reader()) == ([], 1)
    search_words.catch_up(reg.db)
    assert reg.conflict_candidates(obj, rp.reader()) == ([], 0)


def test_only_unindexed_records_the_caller_may_read_count(reg):
    human_id = _human(reg)
    reg.db.execute(f"DELETE FROM {search_words.DOCS} WHERE object_id = ?", (human_id,))
    obj = reg._blank("decision", AGENT)
    obj.update(title=CONTRADICTS["title"], body=CONTRADICTS["body"])
    assert reg.conflict_candidates(obj, rp.reader("stranger-uuid")) == ([], 0)
    assert reg.conflict_candidates(obj, rp.reader()) == ([], 1)


def test_a_decision_with_more_words_than_any_driver_binds(reg):
    humans = _over_cap(reg)
    obj = reg._blank("decision", AGENT)
    filler = " ".join(f"zq{i:05d}" for i in range(40_000))
    obj.update(title=CONTRADICTS["title"], body=f"{CONTRADICTS['body']} {filler}")
    seen = _statements(reg)
    ranked, remainder = reg.conflict_candidates(obj, rp.reader())
    assert len(ranked) == MAX_CANDIDATES and remainder == len(humans) - MAX_CANDIDATES
    # One ranking statement, whatever the length.
    assert len([sql for sql in seen if "COUNT(*) OVER ()" in sql]) == 1


def test_identifier_parts_match_even_when_short(reg):
    human_id = _human(reg, "Never call get_acl from the request path.", "acl")
    obj = reg._blank("decision", AGENT)
    obj.update(title="Cache get_acl", body="")
    assert [c["id"] for c in reg.conflict_candidates(obj, rp.reader())[0]] == [human_id]
    long_id = "load_" + "_".join(["segment"] * 7)  # 60 characters, parts under 48
    other = _human(reg, f"Keep {long_id} out of startup.", "long")
    obj.update(title=f"Call {long_id} at startup", body="")
    assert other in [c["id"] for c in reg.conflict_candidates(obj, rp.reader())[0]]


def test_a_stale_record_counts_once_and_not_when_already_seen(reg):
    stale = _human(reg)
    reg.db.execute(
        "UPDATE registry_decisions SET updated_at = updated_at + 1 WHERE id = ?", (stale,)
    )
    mine = svc._words(f"{CONTRADICTS['title']} {CONTRADICTS['body']}")
    assert reg._human_word_candidates(mine, set(), 0, rp.reader()) == ([], 1)
    assert reg._human_word_candidates(mine, set(), 3, rp.reader()) == ([], 1)
    assert reg._human_word_candidates(mine, {stale}, 0, rp.reader()) == ([], 0)


def test_many_stale_records_rank_by_version_instead(reg, monkeypatch):
    monkeypatch.setattr(svc, "_STALE_WORD_IDS", 1)
    current = _human(reg, "Export the payments ledger weekly.", "weekly")
    stale = [_human(reg, identity=f"s{i}") for i in range(3)]
    for oid in stale:
        reg.db.execute(
            "UPDATE registry_decisions SET updated_at = updated_at + 1 WHERE id = ?", (oid,)
        )
    obj = reg._blank("decision", AGENT)
    obj.update(title=CONTRADICTS["title"], body=CONTRADICTS["body"])
    ranked, remainder = reg.conflict_candidates(obj, rp.reader())
    assert [c["id"] for c in ranked] == [current] and remainder == len(stale)


def test_a_stale_winner_gives_its_slot_to_a_current_record(reg):
    stale = _human(reg)
    current = _human(reg, "Export the payments ledger weekly.", "weekly")
    obj = reg._blank("decision", AGENT)
    obj.update(title=CONTRADICTS["title"], body=CONTRADICTS["body"])
    assert [c["id"] for c in reg.conflict_candidates(obj, rp.reader())[0]] == [stale, current]
    reg.db.execute(
        "UPDATE registry_decisions SET updated_at = updated_at + 1 WHERE id = ?", (stale,)
    )
    ranked, remainder = reg.conflict_candidates(obj, rp.reader())
    assert [c["id"] for c in ranked] == [current] and remainder == 1


@pytest.mark.parametrize("backend", BACKENDS)
def test_ranking_and_winners_read_one_snapshot(backend, tmp_path, monkeypatch):
    with ExitStack() as stack:
        connection = (
            {"path": str(tmp_path / "registry.db")}
            if backend == "sqlite"
            else {"url": stack.enter_context(fresh_database(backend))}
        )
        stack.enter_context(rp.policy())
        reg = Registry(RegistryDB(**connection), judge=None, clock=lambda: 1.7e9)
        stack.callback(reg.db.close)
        other = Registry(RegistryDB(**connection), judge=None, clock=lambda: 1.7e9)
        stack.callback(other.db.close)
        human_id = _human(reg)
        title = reg.get(human_id)["title"]
        obj = reg._blank("decision", AGENT)
        obj.update(title=CONTRADICTS["title"], body=CONTRADICTS["body"])
        real = Registry._stale_word_ids

        def then_an_old_release_edits(self, *args):
            found = real(self, *args)
            # Committed on another connection between the stale check and ranking.
            other.db.execute(
                "UPDATE registry_decisions SET title = ?, body = ?, "
                "updated_at = updated_at + 1 WHERE id = ?",
                ("Use tabs in the build scripts", "Always.", human_id),
            )
            return found

        monkeypatch.setattr(Registry, "_stale_word_ids", then_an_old_release_edits)
        ranked, remainder = reg.conflict_candidates(obj, rp.reader())
        # The winner is the version its indexed words came from, not the later edit.
        assert [(c["id"], c["title"]) for c in ranked] == [(human_id, title)]
        assert remainder == 0
