"""Jev's places after the usual eight candidates of a conflict check."""

from __future__ import annotations

import httpx
import pytest

from mira.registry import jev, jev_records
from mira.registry import service as registry_service
from mira.registry.conflicts import JEV_EXTRA_CANDIDATES, MAX_CANDIDATES
from mira.registry.service import Registry
from tests import registry_policy as rp
from tests.test_registry_conflict_recheck import (  # noqa: F401 - fixtures
    AGENT,
    FIELDS,
    PERSON,
    Scripted,
    _counts,
    _later,
    db,
    fresh_slots,
)


def _fields(title: str) -> dict:
    """A record that Jev may read: it sees only the plain title and summary."""
    topic = title.split()[0]
    return {**FIELDS, "title": title, "plain_title": topic, "plain_summary": f"About {topic}"}


NEW = _fields("No shelf rule.")


@pytest.fixture(autouse=True)
def index_dir(monkeypatch, tmp_path):
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    monkeypatch.setattr(jev, "key", lambda: "")


async def _records(db, usual: int, others: int) -> tuple[Registry, list[str], list[str]]:  # noqa: F811
    """``usual`` decisions that a new shelf rule shares words with, and ``others`` it does not."""
    reg = Registry(db, judge=None)

    async def add(title: str) -> str:
        return (await reg.put_object(_fields(title), PERSON))["object"]["id"]

    words = [await add(f"Shelf rule {n}.") for n in range(usual)]
    rest = [await add(f"Lantern {n} burns overnight.") for n in range(others)]
    db.execute("UPDATE registry_decisions SET conflict_check = 'done', conflict_check_reason = ''")
    return reg, words, rest


def _turn_on(monkeypatch, flag: str = "Lantern") -> list[int]:
    """Jev flags each excerpt that holds ``flag``. Returns the pool size of each request."""
    asked: list[int] = []

    def score(token, state, instruction, texts, timeout):
        assert (instruction, timeout) == (jev.CONFLICT, 0.45)
        asked.append(len(texts))
        return [0.9 if flag in text else 0.1 for text in texts]

    monkeypatch.setattr(jev, "request_scores", score)
    monkeypatch.setattr(jev, "key", lambda: "example")
    return asked


async def _save_queued(reg: Registry) -> str:
    oid = (await reg.put_object(NEW, AGENT))["object"]["id"]
    reg._set_conflict_check(oid, "pending", "queued")
    return oid


@pytest.mark.parametrize("flagged", [0, 1, 2, 5])
async def test_a_full_check_gains_at_most_two_and_judges_them_last(db, monkeypatch, flagged):  # noqa: F811
    reg, words, others = await _records(db, MAX_CANDIDATES, flagged)
    oid = await _save_queued(reg)
    usual = [c["id"] for c in reg.conflict_candidates(reg.get(oid), None)[0]]
    assert sorted(usual) == sorted(words)
    reg.judge = judge = Scripted()
    _turn_on(monkeypatch)
    assert await reg.recheck_conflicts() == _counts(picked=1, finished=1)
    assert judge.calls[:MAX_CANDIDATES] == usual
    extra = judge.calls[MAX_CANDIDATES:]
    assert len(extra) == min(flagged, JEV_EXTRA_CANDIDATES) and set(extra) <= set(others)
    assert reg.get(oid)["conflict_check"] == "done"


async def test_fewer_usual_candidates_fill_up_then_gain_two(db, monkeypatch):  # noqa: F811
    reg, words, _ = await _records(db, 5, 9)
    oid = await _save_queued(reg)
    reg.judge = judge = Scripted()
    _turn_on(monkeypatch)
    await reg.recheck_conflicts()
    assert set(judge.calls[:5]) == set(words)
    assert len(judge.calls) == MAX_CANDIDATES + JEV_EXTRA_CANDIDATES
    jev_records.flush()
    assert db.execute(
        "SELECT source, COUNT(*) FROM registry_conflict_judgments WHERE object_id = ? "
        "GROUP BY source ORDER BY source",
        (oid,),
    ) == [("jev", 5), ("word", 5)]


async def test_the_judge_decides_about_an_extra_candidate(db, monkeypatch):  # noqa: F811
    reg, _, others = await _records(db, MAX_CANDIDATES, 2)
    oid = await _save_queued(reg)
    reg.judge = Scripted(conflicts={others[0]})
    _turn_on(monkeypatch)
    await reg.recheck_conflicts()
    assert [link["target_id"] for link in reg._open_conflicts(oid)] == [others[0]]


@pytest.mark.parametrize("state", ["off", "timeout", "error", "busy"])
async def test_without_an_answer_from_jev_the_usual_eight_are_judged(db, monkeypatch, state):  # noqa: F811
    reg, words, _ = await _records(db, MAX_CANDIDATES, 3)
    oid = await _save_queued(reg)
    usual = reg.conflict_candidates(reg.get(oid), None)
    reg.judge = judge = Scripted()
    if state != "off":
        _turn_on(monkeypatch)

        def fail(*args):
            raise httpx.ReadTimeout("slow") if state == "timeout" else httpx.ConnectError("down")

        monkeypatch.setattr(jev, "request_scores", fail)
    if state == "busy":
        monkeypatch.setattr(jev, "_submit", _busy)
    assert reg.conflict_candidates(reg.get(oid), None) == usual
    assert await reg.recheck_conflicts() == _counts(picked=1, finished=1)
    assert judge.calls == [c["id"] for c in usual[0]]
    assert sorted(judge.calls) == sorted(words)


def _busy(token, state, instruction, public, budget, call):
    call.outcome = "busy"


@pytest.mark.parametrize("seat", [False, True])
async def test_a_save_with_eight_usual_candidates_reaches_jev_in_the_background(
    db,  # noqa: F811
    monkeypatch,
    seat,
):
    reg, words, others = await _records(db, MAX_CANDIDATES, 2)
    reg.judge = judge = Scripted()
    monkeypatch.setattr(registry_service, "defers_from_write", lambda _: seat)
    asked = _turn_on(monkeypatch)
    saved = await reg.put_object(NEW, AGENT)
    oid = saved["object"]["id"]
    # The save asked neither Jev nor, for a seat judge, the judge.
    assert not asked
    assert sorted(judge.calls) == ([] if seat else sorted(words))
    assert (saved["conflict_check"], saved["conflict_check_reason"]) == ("pending", "queued")

    judge.calls.clear()
    assert await reg.recheck_conflicts() == _counts(picked=1, finished=1)
    assert asked == [2]
    assert set(judge.calls[MAX_CANDIDATES:]) == set(others)
    assert reg.get(oid)["conflict_check"] == "done"
    # Queued once: nothing is left for the next pass.
    assert await reg.recheck_conflicts() == _counts()
    assert asked == [2]


async def test_a_save_with_eight_usual_candidates_is_unchanged_with_jev_off(db):  # noqa: F811
    reg, words, _ = await _records(db, MAX_CANDIDATES, 2)
    reg.judge = judge = Scripted()
    saved = await reg.put_object(NEW, AGENT)
    assert saved["conflict_check"] == "done"
    assert sorted(judge.calls) == sorted(words)
    assert await reg.recheck_conflicts() == _counts()


@pytest.mark.parametrize("found_by", ["word", "anchor", "concept"])
@pytest.mark.parametrize(("over", "left"), [(2, 0), (3, 1)])
async def test_a_judged_record_past_the_cap_is_no_longer_left_out(
    db,  # noqa: F811
    monkeypatch,
    found_by,
    over,
    left,
):
    """Jev can pick a record that the cap dropped. Once judged, it was not left out."""
    reg = Registry(db, judge=None)
    link = {
        "word": {},
        "anchor": {"anchors": [{"repo": "example/widget", "path": "a.py"}]},
        "concept": {"concepts": ["shelving"]},
    }[found_by]
    for n in range(MAX_CANDIDATES + over):
        await reg.put_object({**_fields(f"Shelf rule {n}."), **link}, PERSON)
    db.execute("UPDATE registry_decisions SET conflict_check = 'done', conflict_check_reason = ''")
    oid = (await reg.put_object({**NEW, **link}, AGENT))["object"]["id"]
    obj = reg.get(oid)
    usual, remainder = reg.conflict_candidates(obj, None)
    assert (len(usual), remainder) == (MAX_CANDIDATES, over)
    _turn_on(monkeypatch, "Shelf")
    ranked, remainder = reg.conflict_candidates(obj, None)
    assert ranked[:MAX_CANDIDATES] == usual
    assert (len(ranked), remainder) == (MAX_CANDIDATES + JEV_EXTRA_CANDIDATES, left)


async def test_a_retry_asks_only_the_extra_candidate_without_a_verdict(db, monkeypatch):  # noqa: F811
    monkeypatch.setattr(registry_service, "RECHECK_JUDGE_TIMEOUT_SECONDS", 0.05)
    reg, _, others = await _records(db, MAX_CANDIDATES, 2)
    oid = await _save_queued(reg)
    _turn_on(monkeypatch)
    reg.judge = judge = Scripted(stuck={others[0]})
    assert await reg.recheck_conflicts() == _counts(picked=1, unfinished=1, waiting=1)
    assert len(judge.calls) == MAX_CANDIDATES + JEV_EXTRA_CANDIDATES
    reg.judge = judge = Scripted()
    _later(reg, 3700)
    assert await reg.recheck_conflicts() == _counts(picked=1, finished=1)
    assert judge.calls == [others[0]]
    assert reg.get(oid)["conflict_check"] == "done"


def _rank_only(monkeypatch, *ids: str) -> None:
    """Return a successful ranking containing these ids in order."""

    async def rank(_token, _state, _instruction, public, _budget, call):
        scores = {oid: 0.99 - n * 0.01 for n, oid in enumerate(ids)}
        assert scores.keys() <= {row["id"] for row in public}
        return jev._flagged(public, [scores.get(row["id"], 0.0) for row in public], call)

    monkeypatch.setattr(jev, "key", lambda: "example")
    monkeypatch.setattr(jev, "rank_async", rank)


@pytest.mark.parametrize(
    ("unanswered", "retire", "expected"),
    [(1, False, [0, 2]), (2, False, [0, 1]), (2, True, [1, 2])],
    ids=["one-place-left", "both-places-carried", "retired-candidate"],
)
async def test_retry_keeps_eligible_unanswered_jev_candidates_first(
    db,  # noqa: F811
    monkeypatch,
    unanswered,
    retire,
    expected,
):
    monkeypatch.setattr(registry_service, "RECHECK_JUDGE_TIMEOUT_SECONDS", 0.05)
    reg, _, extras = await _records(db, MAX_CANDIDATES, 4)
    oid = await _save_queued(reg)
    _rank_only(monkeypatch, *extras[:2])
    reg.judge = Scripted(stuck=set(extras[:unanswered]))
    assert await reg.recheck_conflicts() == _counts(picked=1, unfinished=1, waiting=1)

    if retire:
        reg.retire(extras[0], PERSON, rp.page_admin())
    _rank_only(monkeypatch, *extras[2:])
    # The next worker only has the shared database and a fresh ranking.
    retry = Registry(db, judge=Scripted())
    _later(retry, 3700)
    assert await retry.recheck_conflicts() == _counts(picked=1, finished=1)
    assert retry.judge.calls == [extras[n] for n in expected]
    assert retry.get(oid)["conflict_check"] == "done"
    assert registry_service._recheck_state.jev_candidates(db, oid) == []


@pytest.mark.parametrize("state", ["off", "timeout", "error", "busy"])
async def test_retry_without_a_fresh_jev_ranking_uses_the_usual_fallback(
    db,  # noqa: F811
    monkeypatch,
    state,
):
    monkeypatch.setattr(registry_service, "RECHECK_JUDGE_TIMEOUT_SECONDS", 0.05)
    reg, _, extras = await _records(db, MAX_CANDIDATES, 1)
    oid = await _save_queued(reg)
    _turn_on(monkeypatch)
    reg.judge = Scripted(stuck=set(extras))
    assert await reg.recheck_conflicts() == _counts(picked=1, unfinished=1, waiting=1)

    def fail(*args):
        raise httpx.ReadTimeout("slow") if state == "timeout" else httpx.ConnectError("down")

    if state == "off":
        monkeypatch.setattr(jev, "key", lambda: "")
    elif state == "busy":
        monkeypatch.setattr(jev, "_submit", _busy)
    else:
        monkeypatch.setattr(jev, "request_scores", fail)
    reg.judge = judge = Scripted()
    _later(reg, 3700)
    assert await reg.recheck_conflicts() == _counts(picked=1, finished=1)
    assert judge.calls == []
    assert reg.get(oid)["conflict_check"] == "done"
    assert reg.conflict_check_reason(oid) == ""


@pytest.mark.parametrize("disabled", [False, True])
async def test_a_retry_keeps_earlier_jev_selections_that_no_longer_fit(
    db,  # noqa: F811
    monkeypatch,
    disabled,
):
    monkeypatch.setattr(registry_service, "RECHECK_JUDGE_TIMEOUT_SECONDS", 0.05)
    reg, words, extras = await _records(db, 6, 4)
    oid = await _save_queued(reg)
    _rank_only(monkeypatch, *extras)
    reg.judge = Scripted(stuck=set(extras))
    assert await reg.recheck_conflicts() == _counts(
        picked=1, unfinished=1, waiting=1, stopped="repeated_timeout"
    )

    reg.judge = None
    new_words = []
    for n in (6, 7):
        added = (await reg.put_object(_fields(f"Shelf rule {n}."), PERSON))["object"]["id"]
        reg._set_conflict_check(added, "done")
        new_words.append(added)
    usual = [c["id"] for c in reg.conflict_candidates(reg.get(oid), None)[0]]
    assert set(usual) == set(words + new_words)

    _rank_only(monkeypatch)
    _later(reg, 3700)
    if disabled:
        calls = []

        async def disabled_judge(new, existing):
            calls.append(existing["id"])
            raise registry_service.ServerJudgeDisabled

        reg.judge = disabled_judge
        assert await reg.recheck_conflicts() == _counts(picked=1, unfinished=1, stopped="disabled")
        assert calls == [next(oid for oid in usual if oid in new_words)]
        assert reg.conflict_check_reason(oid) == "disabled"
        assert await reg.recheck_conflicts() == _counts()
        return

    reg.judge = judge = Scripted()
    assert await reg.recheck_conflicts() == _counts(picked=1, unfinished=1, waiting=1)
    assert judge.calls == [oid for oid in usual if oid in new_words] + extras[:2]
    assert reg.get(oid)["conflict_check"] == "partial"

    retry = Registry(db, judge=Scripted(), clock=reg.clock)
    _later(retry, 3700)
    assert await retry.recheck_conflicts() == _counts(picked=1, finished=1)
    assert retry.judge.calls == extras[2:]
    assert retry.get(oid)["conflict_check"] == "done"


@pytest.mark.parametrize("ranking", ["empty", "timeout", "too_few_public_records", "off"])
async def test_an_omitted_jev_verdict_still_covers_lexical_overflow(
    db,  # noqa: F811
    monkeypatch,
    ranking,
):
    monkeypatch.setattr(registry_service, "RECHECK_JUDGE_TIMEOUT_SECONDS", 0.05)
    reg, words, extras = await _records(db, MAX_CANDIDATES + 1, 1)
    oid = await _save_queued(reg)
    usual, remainder = reg.conflict_candidates(reg.get(oid), None)
    assert remainder == 1
    (overflow,) = set(words) - {row["id"] for row in usual}
    (unanswered,) = extras
    with monkeypatch.context() as first_pass:
        _rank_only(first_pass, overflow, unanswered)
        reg.judge = first_judge = Scripted(stuck={unanswered})
        assert await reg.recheck_conflicts() == _counts(picked=1, unfinished=1, waiting=1)
        assert first_judge.calls[-2:] == [overflow, unanswered]

    if ranking == "empty":
        _rank_only(monkeypatch)
    elif ranking == "timeout":

        def fail(*args):
            raise httpx.ReadTimeout("slow")

        monkeypatch.setattr(jev, "key", lambda: "example")
        monkeypatch.setattr(jev, "request_scores", fail)
    elif ranking == "too_few_public_records":

        async def unexpected_rank(*args):
            pytest.fail("Jev needs another public record to rank")

        monkeypatch.setattr(jev, "key", lambda: "example")
        monkeypatch.setattr(jev, "rank_async", unexpected_rank)
        monkeypatch.setattr(registry_service._wording, "public_records", lambda db, rows: rows[:1])
    else:

        async def unexpected_rank(*args):
            pytest.fail("Jev is off")

        monkeypatch.setattr(jev, "rank_async", unexpected_rank)
    _later(reg, 3700)
    reg.judge = judge = Scripted()
    assert await reg.recheck_conflicts() == _counts(picked=1, finished=1)
    assert judge.calls == ([unanswered] if ranking == "empty" else [])
    assert reg.get(oid)["conflict_check"] == "done"
    assert reg.conflict_check_reason(oid) == ""


async def test_without_jev_selection_history_lexical_overflow_still_counts(db, monkeypatch):  # noqa: F811
    reg, _, _ = await _records(db, MAX_CANDIDATES + 1, 0)
    oid = await _save_queued(reg)
    usual, remainder = reg.conflict_candidates(reg.get(oid), None)
    assert remainder == 1

    async def unexpected_rank(*args):
        pytest.fail("Jev is off")

    monkeypatch.setattr(jev, "rank_async", unexpected_rank)
    reg.judge = judge = Scripted()
    assert await reg.recheck_conflicts() == _counts(picked=1, over_cap=1)
    assert judge.calls == [row["id"] for row in usual]
    assert reg.get(oid)["conflict_check"] == "partial"
    assert reg.conflict_check_reason(oid) == "candidate_limit"


async def test_large_jev_history_reuses_verdicts_and_keeps_selection_order(
    db,  # noqa: F811
    monkeypatch,
):
    reg, words, extras = await _records(db, MAX_CANDIDATES + 1, 3)
    oid = await _save_queued(reg)
    usual, _ = reg.conflict_candidates(reg.get(oid), None)
    (overflow,) = set(words) - {row["id"] for row in usual}
    reg.judge = judge = Scripted()
    state = registry_service._recheck_state
    digests = reg._judge_inputs(reg.get(oid), [*usual, reg.get(overflow)])
    for candidate, digest in digests.items():
        state.keep_verdict(db, oid, candidate, digest, "none", reg.clock())

    gone = [f"retired-{i}" for i in range(1000)]
    history = [extras[1], *gone, overflow, extras[0], extras[2]]
    state.remember_jev(db, oid, history)
    execute = db.execute

    def bounded_execute(sql, params=()):
        assert len(params) <= 999
        return execute(sql, params)

    monkeypatch.setattr(db, "execute", bounded_execute)
    _rank_only(monkeypatch)
    assert await reg.recheck_conflicts() == _counts(picked=1, unfinished=1, waiting=1)
    assert judge.calls == [extras[1], extras[0]]
    assert state.jev_candidates(db, oid) == [extras[1], overflow, extras[0], extras[2]]

    _later(reg, 3700)
    assert await reg.recheck_conflicts() == _counts(picked=1, finished=1)
    assert judge.calls == [extras[1], extras[0], extras[2]]
    assert reg.get(oid)["conflict_check"] == "done"


async def test_extra_candidates_stay_under_the_hourly_limit(db, monkeypatch):  # noqa: F811
    reg, _, extras = await _records(db, MAX_CANDIDATES, 3)
    await _save_queued(reg)
    _rank_only(monkeypatch, *extras[:2])
    monkeypatch.setattr(
        registry_service._recheck_state, "RECHECK_CALLS_PER_HOUR", MAX_CANDIDATES + 1
    )
    reg.judge = judge = Scripted()
    assert await reg.recheck_conflicts() == _counts(picked=1, waiting=1, stopped="hourly_limit")
    assert len(judge.calls) == MAX_CANDIDATES + 1
    assert judge.calls[-1] == extras[0]

    monkeypatch.setattr(
        registry_service._recheck_state, "RECHECK_CALLS_PER_HOUR", MAX_CANDIDATES + 3
    )
    _rank_only(monkeypatch, extras[2])
    reg.judge = judge = Scripted()
    assert await reg.recheck_conflicts() == _counts(picked=1, finished=1)
    assert judge.calls == extras[1:]
