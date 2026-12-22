"""The paired Jev-off and Jev-on benchmark, and Jev-off equality (HAI-16276).

No test here reaches the network. Hand-made scores below check the machinery
only; they say nothing about how good Jev is.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from mira.registry import jev, search_rank, set_registry
from tests import decision_search_corpus as corpus
from tests import registry_policy as rp

ROOT = Path(__file__).parents[1]
SCRIPT = ROOT / "scripts" / "measure_decision_search.py"
BASELINE = ROOT / "tests" / "fixtures" / "decision_search_baseline.json"
DASHBOARD = "https://source.example.com"
FILLERS = 60

_spec = importlib.util.spec_from_file_location("measure_decision_search", SCRIPT)
measure = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(measure)


@pytest.fixture
def network(monkeypatch):
    """Every attempted Jev call. Each fails as an unreachable host does."""
    calls = []

    def post(url, **kwargs):
        calls.append(url)
        raise httpx.ConnectError("unreachable")

    monkeypatch.setattr(jev, "_post", post)
    return calls


@pytest.fixture
def bench(tmp_path, monkeypatch, network):
    monkeypatch.setenv("REGISTRY_JWT_SECRET", measure.SECRET)
    monkeypatch.setenv("MIRA_DASHBOARD_URL", DASHBOARD)
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    with rp.policy():
        yield measure.Bench(str(tmp_path / "registry.db"), fillers=FILLERS)
    set_registry(None)


def perfect_answers(bench, seconds: float = 0.1) -> dict[str, dict]:
    """Made-up answers that flag exactly the labelled decision."""
    transport = measure.Transport({})
    rows = bench.run(transport)
    gold = {
        r["input"]: bench.texts[r["gold"]] for r in rows["search"] + rows["conflict"] if r["gold"]
    }
    answers = {}
    for digest, (state, _, texts) in transport.missing.items():
        want = gold.get(state) or gold.get(state.split("\n")[0])
        scores = [0.99 if text == want else 0.01 for text in texts]
        answers[digest] = {"scores": scores, "seconds": seconds}
    return answers


# ── labels ───────────────────────────────────────────────────────────────────


def test_every_label_names_a_worded_human_decision():
    keys = [key for key, *_ in [*corpus.OWNER, *corpus.BENCHMARK_OWNER]]
    assert len(keys) == len(set(keys))
    labels = {key for queries in corpus.SEARCH_CLASSES.values() for _, key in queries}
    labels |= {key for _, _, key in corpus.CONFLICT_PROPOSALS if key}
    assert labels <= set(keys)
    contradicting = [p for p in corpus.CONFLICT_PROPOSALS if p[2]]
    assert len(contradicting) * 2 == len(corpus.CONFLICT_PROPOSALS)


def test_a_paraphrase_shares_fewer_than_two_stems_with_its_decision():
    text = {
        key: search_rank.words(" ".join(rest))
        for key, *rest in [*corpus.OWNER, *corpus.BENCHMARK_OWNER]
    }
    for query, key in corpus.PARAPHRASE_QUERIES:
        terms = search_rank.query_terms(query)
        shared = [t for t in terms if any(word.startswith(t) for word in text[key])]
        assert len(shared) < 2, (query, shared)


def test_every_negation_query_has_a_negation():
    for query, _ in corpus.NEGATION_QUERIES:
        assert re.search(r"\b(no|not|never|without|cannot)\b", query), query


# ── Jev off ──────────────────────────────────────────────────────────────────


def test_the_default_output_is_what_it_was_before_the_benchmark():
    env = {**os.environ, "MIRA_DASHBOARD_URL": DASHBOARD}
    done = subprocess.run(
        [sys.executable, str(SCRIPT), "--json"], env=env, capture_output=True, text=True, check=True
    )
    assert json.loads(done.stdout) == json.loads(BASELINE.read_text())


def test_decision_tools_answer_the_same_with_jev_off_or_unreachable(bench, network):
    ids = [bench.ids["merge"], bench.ids["refunds"]]
    # A paraphrase matches no words, so Jev alone could change its answer.
    calls = [
        ("search_decisions", {"query": "merge upstream commit"}),
        ("search_decisions", {"query": "give someone their money back without review"}),
        ("search_decisions", {"query": "refund approval", "detail": "full"}),
        ("get_live_decisions", {"query": "merge upstream commit"}),
        ("get_live_decisions", {"ids": ids}),
        ("ask_source_question", {"question": "who approves a refund"}),
        ("get_context", {"ids": ids}),
    ]
    off = [bench.call(name, args) for name, args in calls]
    proposal, _ = bench.proposals[4]
    judged = bench.reg.conflict_candidates(proposal, bench.access)
    assert not network

    jev.save("example")
    assert [bench.call(name, args) for name, args in calls] == off
    assert bench.reg.conflict_candidates(proposal, bench.access) == judged
    assert network  # Jev was asked, and its failure changed nothing.

    jev.save("")
    assert [bench.call(name, args) for name, args in calls] == off


# ── replay ───────────────────────────────────────────────────────────────────


def test_replay_scores_both_arms_without_a_network_call(bench, network):
    report = measure.paired_report(bench, perfect_answers(bench))
    assert not network
    assert report["missing_answers"] == 0
    paraphrase = report["search"]["paraphrase"]
    pool = paraphrase["pool"]
    # With perfect scores, only pool coverage limits what Jev finds.
    gained = paraphrase["on"]["recall_at_10"] - paraphrase["off"]["recall_at_10"]
    assert gained == pytest.approx(pool["missed_by_words_in_pool"] / pool["inputs"], abs=1e-3)
    conflict = report["conflict"]
    assert conflict["jev_only"]["turns_ending_compatible"] == 0
    assert (
        conflict["on"]["contradictions_found"] - conflict["off"]["contradictions_found"]
        == report["conflict_pool"]["missed_by_words_in_pool"]
        > 0
    )


def test_a_slow_answer_counts_as_a_timeout_and_changes_nothing(bench):
    answers = perfect_answers(bench, seconds=5.0)
    report = measure.paired_report(bench, answers)
    for name in corpus.SEARCH_CLASSES:
        assert report["search"][name]["on"] == report["search"][name]["off"]
    assert report["conflict"]["on"] == report["conflict"]["off"]
    assert report["jev"]["search"]["timeout_share"] == 1
    loose = measure.paired_report(bench, answers, ignore_limits=True)
    assert loose["jev"]["search"]["timeouts"] == 0
    assert loose["search"]["paraphrase"]["on"] != loose["search"]["paraphrase"]["off"]


def test_missing_answers_leave_the_jev_on_arm_out(bench):
    report = measure.paired_report(bench, {})
    assert report["missing_answers"] > 0
    assert report["search"]["paraphrase"]["on"] is None
    assert "on" not in report["conflict"] and "jev" not in report
    assert report["search"]["paraphrase"]["pool"]["pool_records"] > 0


def test_displacement_counts_word_matches_pushed_out():
    words = [f"w{i}" for i in range(10)]
    off = [{"found": words}, {"found": ["a"]}, {"found": []}]
    on = [{"found": ["w0", "j", *words[1:]]}, {"found": ["j", "a"]}, {"found": ["j"]}]
    assert measure.displacement(off, on) == {
        "top_result_changed": 1,
        "queries_with_a_word_match_pushed_out_of_top_10": 1,
        "word_matches_pushed_out_of_top_10": 1,
    }


# ── live mode, with a stand-in for Jev ───────────────────────────────────────


def _live(monkeypatch, tmp_path, *extra: str) -> tuple[int, Path]:
    # ``main`` sets these. Setting them here first makes pytest restore them.
    monkeypatch.setenv("REGISTRY_JWT_SECRET", measure.SECRET)
    monkeypatch.setenv("MIRA_DASHBOARD_URL", DASHBOARD)
    monkeypatch.setattr(sys, "path", list(sys.path))
    saved = tmp_path / "answers.json"
    argv = ["measure", "--jev", "live", "--fillers", "20", "--answers", str(saved), *extra]
    monkeypatch.setattr(sys, "argv", argv)
    return measure.main(), saved


def test_live_mode_saves_answers_but_never_the_key(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv(measure.KEY_ENV, "example-live-key")
    tokens = set()

    def ask(token, state, instruction, texts, timeout):
        tokens.add(token)
        return [0.0] * len(texts)

    monkeypatch.setattr(jev, "request_scores", ask)
    status, saved = _live(monkeypatch, tmp_path)
    assert status == 0 and tokens == {"example-live-key"}
    out = capsys.readouterr()
    assert json.loads(out.out)["missing_answers"] == 0
    assert "example-live-key" not in saved.read_text() + out.out + out.err


def test_live_mode_keeps_answers_already_received_when_a_call_fails(monkeypatch, tmp_path):
    monkeypatch.setenv(measure.KEY_ENV, "example-live-key")
    calls = []

    def ask(token, state, instruction, texts, timeout):
        calls.append(state)
        if len(calls) == 3:
            raise httpx.ConnectError("unreachable")
        return [0.0] * len(texts)

    monkeypatch.setattr(jev, "request_scores", ask)
    with pytest.raises(httpx.ConnectError):
        _live(monkeypatch, tmp_path)
    assert len(json.loads((tmp_path / "answers.json").read_text())["answers"]) == 2


def test_live_mode_needs_a_key(monkeypatch, tmp_path, capsys):
    monkeypatch.delenv(measure.KEY_ENV, raising=False)
    status, saved = _live(monkeypatch, tmp_path)
    assert status == 2 and not saved.exists()
    assert measure.KEY_ENV in capsys.readouterr().err


# ── recorded answers ─────────────────────────────────────────────────────────


@pytest.mark.skipif(not measure.ANSWERS.exists(), reason="no Jev answers are recorded yet")
def test_recorded_answers_cover_the_whole_benchmark(tmp_path, monkeypatch, network):
    monkeypatch.setenv("REGISTRY_JWT_SECRET", measure.SECRET)
    monkeypatch.setenv("MIRA_DASHBOARD_URL", DASHBOARD)
    try:
        with rp.policy():
            bench = measure.Bench(str(tmp_path / "registry.db"), fillers=300)
            report = measure.paired_report(bench, measure.load_answers(measure.ANSWERS))
    finally:
        set_registry(None)
    assert report["missing_answers"] == 0, "record the changed requests with --jev live"
    assert not network
