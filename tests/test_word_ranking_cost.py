"""The ranking of people's decisions by shared words, which every save runs.

It gives the same rows, order and total on every database, for short and long texts.
On PostgreSQL it reads only the words of the decisions that people made: reading the
whole word index beside each save slowed the decision searches that ran with it.
"""

from __future__ import annotations

import json
import random
import re
from collections import Counter
from contextlib import ExitStack

import pytest

from mira.registry import search_words
from mira.registry import service as svc
from mira.registry.db import RegistryDB
from mira.registry.model import Actor
from mira.registry.service import Registry
from tests import registry_policy as rp
from tests.server_db import BACKENDS, SERVERS, fresh_database
from tests.test_conflict_human_candidates import _human

WORDS = [f"topic{i:03d}" for i in range(80)]
PEOPLE, AGENTS = 30, 120
# An index condition that takes the decision from the row being counted.
_BOUND = re.compile(r"\bobject_id = \w+\.id\b")


@pytest.fixture
def filled(request, tmp_path):
    """People's decisions and many more agent decisions that share their words."""
    with ExitStack() as stack:
        connection = (
            {"path": str(tmp_path / "registry.db")}
            if request.param == "sqlite"
            else {"url": stack.enter_context(fresh_database(request.param))}
        )
        stack.enter_context(rp.policy())
        reg = Registry(RegistryDB(**connection), judge=None, clock=lambda: 1.7e9)
        stack.callback(reg.db.close)
        rng = random.Random(3)
        person = reg.get(_human(reg))
        agent = reg._blank("decision", Actor("agent", "writer", "example/model"))
        for i in range(PEOPLE + AGENTS):
            row = dict(
                person if i < PEOPLE else agent,
                id=f"dec_{'human' if i < PEOPLE else 'agent'}{i:07d}",
                source_id=f"row-{i}",
                title=" ".join(rng.sample(WORDS, 4)),
                summary="",
                body=" ".join(rng.sample(WORDS, 12)),
                confidence=rng.choice((0.4, 0.9)),
            )
            reg._write(row, insert=True)
        yield reg


def _expected(reg: Registry, words: list[str], skip: set[str], slots: int) -> tuple[list, int]:
    shared = Counter(
        oid
        for oid, word in reg.db.execute(
            f"SELECT object_id, word FROM {search_words.WORDS} WHERE original > 0"
        )
        if word in words and oid.startswith("dec_human") and oid not in skip
    )
    confidence = dict(reg.db.execute("SELECT id, confidence FROM registry_decisions"))
    best = sorted(shared, key=lambda oid: (-shared[oid], -confidence[oid], oid))
    return best[:slots], len(best)


@pytest.mark.parametrize("filled", BACKENDS, indirect=True)
@pytest.mark.parametrize("versioned", [False, True])
@pytest.mark.parametrize("count", [1, svc._LOOKED_UP_WORDS, svc._LOOKED_UP_WORDS + 1, 70])
def test_the_ranking_is_the_plain_count_of_shared_words(filled, count, versioned):
    words = random.Random(count).sample(WORDS, count)
    where, params = filled._live_human_where(rp.reader(), None)
    everyone = _expected(filled, words, set(), PEOPLE)[0]
    for skip in (set(), set(everyone[:2]), set(everyone)):
        with filled.db.transaction(snapshot=True):
            got = filled._rank_word_matches(words, skip, 5, where, params, versioned=versioned)
        assert got == _expected(filled, words, skip, 5)


@pytest.mark.parametrize("filled", BACKENDS, indirect=True)
def test_a_decision_indexed_at_an_older_version_is_not_ranked_by_version(filled):
    words = WORDS[:40]
    [first, second], total = _expected(filled, words, set(), 2)
    filled.db.execute(
        "UPDATE registry_decisions SET updated_at = updated_at + 1 WHERE id = ?", (first,)
    )
    where, params = filled._live_human_where(rp.reader(), None)
    with filled.db.transaction(snapshot=True):
        got = filled._rank_word_matches(words, set(), 1, where, params, versioned=True)
    assert got == ([second], total - 1)


def _nodes(node):
    yield node
    for child in node.get("Plans", []):
        yield from _nodes(child)


def _unbound_word_reads(plan: dict) -> list[dict]:
    """The scans in ``plan`` that read word rows without naming the decision they belong to."""
    unbound = []
    for node in _nodes(plan):
        if node.get("Relation Name") != search_words.WORDS:
            continue
        # A bitmap scan names its index conditions on the index scans below it.
        scans = [n for n in _nodes(node) if "Index Name" in n]
        if not scans or not all(_BOUND.search(n.get("Index Cond", "")) for n in scans):
            unbound.append(node)
    return unbound


@pytest.mark.parametrize("filled", SERVERS[:1], indirect=True)
def test_the_guard_refuses_a_read_by_word_alone(filled):
    db = filled.db
    db.execute("ANALYZE")
    db.execute("SET enable_seqscan = off")
    for bitmap in ("on", "off"):
        db.execute(f"SET enable_bitmapscan = {bitmap}")
        # One word: far fewer rows than people's decisions have.
        [(plan,)] = db.execute(
            f"EXPLAIN (FORMAT JSON) SELECT object_id FROM {search_words.WORDS} WHERE word = ?",
            (WORDS[0],),
        )
        [plan] = json.loads(plan) if isinstance(plan, str) else plan
        assert _unbound_word_reads(plan["Plan"])


@pytest.mark.parametrize("filled", SERVERS[:1], indirect=True)
@pytest.mark.parametrize("jit", ["on", "off"])
def test_the_ranking_gives_the_transaction_its_jit_setting_back(filled, jit):
    where, params = filled._live_human_where(rp.reader(), None)
    with filled.db.transaction(snapshot=True):
        filled.db.execute(f"SET LOCAL jit = {jit}")
        filled._rank_word_matches(WORDS[:10], set(), 5, where, params)
        assert filled.db.execute("SHOW jit") == [(jit,)]
        assert filled._rank_word_matches(["absent"], set(), 5, where, params) == ([], 0)
        assert filled.db.execute("SHOW jit") == [(jit,)]


@pytest.mark.parametrize("filled", SERVERS[:1], indirect=True)
def test_invalid_ranking_input_leaves_jit_alone_inside_the_transaction(filled):
    where, params = filled._live_human_where(rp.reader(), None)
    with filled.db.transaction(snapshot=True):
        filled.db.execute("SET LOCAL jit = on")
        with pytest.raises(ValueError, match="not an index word"):
            filled._rank_word_matches(["invalid-word"], set(), 5, where, params)
        assert filled.db.execute("SHOW jit") == [("on",)]


@pytest.mark.parametrize("filled", SERVERS[:1], indirect=True)
@pytest.mark.parametrize("count", [10, 70])
@pytest.mark.parametrize("hit", [False, True])
def test_ranking_probes_once_and_counts_only_eligible_decisions(filled, count, hit, monkeypatch):
    db, real, plans = filled.db, RegistryDB.execute, []

    def explained(self, sql, params=()):
        if "COUNT(*) OVER ()" in sql:
            [(plan,)] = real(self, f"EXPLAIN (ANALYZE, FORMAT JSON) {sql}", params)
            plans.append(json.loads(plan) if isinstance(plan, str) else plan)
        return real(self, sql, params)

    monkeypatch.setattr(RegistryDB, "execute", explained)
    db.execute("ANALYZE")
    # Compile any statement, unless the ranking says not to.
    db.execute("SET jit = on")
    db.execute("SET jit_above_cost = 0")
    # The planner may join all rows of the matching words, as it did in production sizes.
    # A count inside each decision leaves it no such choice.
    db.execute("SET enable_nestloop = off")
    # On so small a table reading all of it is the cheapest plan. It never is in production.
    db.execute("SET enable_seqscan = off")
    where, params = filled._live_human_where(rp.reader(), None)
    # A word present only in plain wording cannot trigger the counts.
    db.execute(
        f"INSERT INTO {search_words.WORDS} (object_id, word, plain) VALUES (?, ?, 1)",
        ("dec_human0000000", "plainonly"),
    )
    words = ["plainonly", *(f"absent{i}" for i in range(count - 1))]
    if hit:
        words[1 : 1 + count // 2] = WORDS[: count // 2]
    skip = {"dec_human0000000"}
    with db.transaction(snapshot=True):
        got = filled._rank_word_matches(words, skip, 5, where, params)
    assert got == _expected(filled, words, skip, 5)
    # Off for the ranking alone: the shared connection keeps its setting.
    assert db.execute("SHOW jit") == [("on",)]

    [[plan]] = plans
    assert "JIT" not in plan
    [probe] = _unbound_word_reads(plan["Plan"])
    assert probe["Alias"] == "probe"
    assert probe["Index Name"] == "registry_search_words_word"
    assert "word = term.word" in probe["Index Cond"]
    [once] = [
        n
        for n in _nodes(plan["Plan"])
        if n.get("Parent Relationship") == "InitPlan" and probe in list(_nodes(n))
    ]
    assert once["Actual Loops"] == 1
    assert once["Actual Rows"] == int(hit)
    read = sum(
        (n["Actual Rows"] + n.get("Rows Removed by Filter", 0)) * n["Actual Loops"]
        for n in _nodes(plan["Plan"])
        if n.get("Relation Name") == search_words.WORDS and n.get("Alias") != "probe"
    )
    if not hit:
        assert probe["Actual Loops"] == count
        assert read == 0
        assert all(n["Actual Loops"] == 0 for n in _nodes(plan["Plan"]) if n.get("Alias") == "w")
        return
    [(theirs,)] = db.execute(
        f"SELECT COUNT(*) FROM {search_words.WORDS} WHERE object_id NOT LIKE ?", ("dec_agent%",)
    )
    assert 0 < read <= theirs
