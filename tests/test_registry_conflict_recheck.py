"""Background recheck of unfinished decision conflict checks (HAI-15559)."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Iterator
from threading import BoundedSemaphore

import pytest

from mira.registry import mcp
from mira.registry import service as registry_service
from mira.registry.db import RegistryDB
from mira.registry.model import Actor
from mira.registry.service import Registry
from tests.server_db import BACKENDS, fresh_database

PERSON = Actor("human", "person@example.com")
AGENT = Actor("agent", "example-agent")
FIELDS = {"repo": "example/widget", "session": "example-session", "branch": "feature"}
OLD = "Every shelf holds twelve widgets."
NEW = "Only the lower shelf holds twelve widgets."
NEW_CLAUSE = "Only the lower shelf"
OLD_CLAUSE = "Every shelf holds twelve widgets"


@pytest.fixture(params=BACKENDS)
def db(request, tmp_path) -> Iterator[RegistryDB]:
    if request.param == "sqlite":
        registry_db = RegistryDB(path=str(tmp_path / "registry.db"))
        yield registry_db
        registry_db.close()
        return
    with fresh_database(request.param) as url:
        registry_db = RegistryDB(url=url)
        try:
            yield registry_db
        finally:
            registry_db.close()


@pytest.fixture(autouse=True)
def fresh_slots(monkeypatch):
    monkeypatch.setattr(registry_service, "_write_judge_slots", BoundedSemaphore(2))
    monkeypatch.setattr(registry_service, "_recheck_slot", BoundedSemaphore(1))
    monkeypatch.setattr(mcp, "_search_slots", BoundedSemaphore(mcp._SEARCH_CONCURRENCY))
    monkeypatch.setattr(registry_service, "_recheck_skip_until", {})


class Judge:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.fail = False

    async def __call__(self, new: dict, existing: dict) -> dict:
        self.calls.append((new["id"], existing["id"]))
        if self.fail:
            raise RuntimeError("seat failed")
        if existing["title"] == OLD:
            return {
                "relation": "narrows",
                "new_clause": NEW_CLAUSE,
                "existing_clause": OLD_CLAUSE,
                "confidence": 0.9,
            }
        return {"relation": "none", "new_clause": "", "existing_clause": "", "confidence": 0.9}


async def _skipped_write(reg: Registry, title: str = NEW) -> str:
    """A decision whose write-time check found no judge capacity."""
    slots = registry_service._write_judge_slots
    assert slots.acquire(blocking=False) and slots.acquire(blocking=False)
    try:
        result = await reg.put_object({**FIELDS, "title": title}, AGENT)
    finally:
        slots.release()
        slots.release()
    assert result["conflict_check"] == "not_run"
    assert result["conflict_check_reason"] == "capacity_exhausted"
    return result["object"]["id"]


async def _registry(db: RegistryDB) -> tuple[Registry, Judge, str]:
    reg = Registry(db, judge=None)
    old = await reg.put_object({**FIELDS, "scope": "org", "title": OLD}, PERSON)
    judge = Judge()
    reg.judge = judge
    return reg, judge, old["object"]["id"]


async def test_skipped_check_is_judged_and_gains_its_conflict(db):
    reg, judge, old_id = await _registry(db)
    new_id = await _skipped_write(reg)
    assert reg.conflict_check_reason(new_id) == "capacity_exhausted"

    counts = await reg.recheck_conflicts()

    assert counts == {"pending": 1, "judged": 1, "still_pending": 0, "yielded": False}
    assert judge.calls == [(new_id, old_id)]
    row = reg.get(new_id)
    assert row["conflict_check"] == "done"
    assert reg.conflict_check_reason(new_id) == ""
    links = reg.relationships(new_id, direction="out", type="conflicts_with")
    assert [(link["target_id"], link["status"]) for link in links] == [(old_id, "active")]
    assert links[0]["created_by"] == "conflict-recheck"


async def test_finished_checks_are_not_judged_again(db):
    reg, judge, _ = await _registry(db)
    done = await reg.put_object({**FIELDS, "title": "Shelves are painted blue."}, AGENT)
    assert done["conflict_check"] == "done"
    new_id = await _skipped_write(reg)
    judge.calls.clear()

    await reg.recheck_conflicts()
    assert [call[0] for call in judge.calls] == [new_id]
    judge.calls.clear()
    counts = await reg.recheck_conflicts()
    assert judge.calls == []
    assert counts["pending"] == 0


@pytest.mark.parametrize("busy", ["write", "search"])
async def test_recheck_yields_to_foreground_work(db, busy):
    reg, judge, _ = await _registry(db)
    new_id = await _skipped_write(reg)
    slots = registry_service._write_judge_slots if busy == "write" else mcp._search_slots
    assert slots.acquire(blocking=False)
    try:
        counts = await reg.recheck_conflicts()
    finally:
        slots.release()
    assert judge.calls == []
    assert counts["yielded"] is True
    assert reg.get(new_id)["conflict_check"] == "not_run"
    assert registry_service._write_judge_slots._value == 2

    await reg.recheck_conflicts()
    assert reg.get(new_id)["conflict_check"] == "done"


@pytest.mark.parametrize("busy", ["write", "search"])
async def test_recheck_saves_an_admitted_record_before_yielding(db, busy):
    """HAI-15659: foreground work mid-record no longer discards that record's verdicts."""
    reg, judge, old_id = await _registry(db)
    other = await reg.put_object(
        {**FIELDS, "scope": "org", "title": "Each shelf holds widgets."}, PERSON
    )
    first_id = await _skipped_write(reg)
    second_id = await _skipped_write(reg, "Only the top shelf is painted.")
    judge.calls.clear()
    original = judge.__call__
    slots = registry_service._write_judge_slots if busy == "write" else mcp._search_slots

    async def foreground_starts_during_first(new, existing):
        if not judge.calls:
            assert slots.acquire(blocking=False)
        return await original(new, existing)

    reg.judge = foreground_starts_during_first
    try:
        counts = await reg.recheck_conflicts()
    finally:
        slots.release()

    # The admitted record was judged against every candidate and saved.
    assert {call[1] for call in judge.calls} == {old_id, other["object"]["id"]}
    assert {call[0] for call in judge.calls} == {first_id}
    assert reg.get(first_id)["conflict_check"] == "done"
    links = reg.relationships(first_id, direction="out", type="conflicts_with")
    assert [link["target_id"] for link in links] == [old_id]
    # The next record waited for the next pass.
    assert counts == {"pending": 2, "judged": 1, "still_pending": 0, "yielded": True}
    assert reg.get(second_id)["conflict_check"] == "not_run"
    assert registry_service._write_judge_slots._value == 2

    await reg.recheck_conflicts()
    assert reg.get(second_id)["conflict_check"] == "done"


@pytest.mark.parametrize("reason", ["disabled", "candidate_limit"])
async def test_reasons_that_would_repeat_are_never_retried(db, reason):
    reg, judge, _ = await _registry(db)
    new_id = await _skipped_write(reg)
    status = "partial" if reason == "candidate_limit" else "not_run"
    reg._set_conflict_check(new_id, status, reason)

    counts = await reg.recheck_conflicts()
    assert judge.calls == []
    assert counts["pending"] == 0
    assert reg.get(new_id)["conflict_check"] == status


async def test_failed_retry_backs_off(db):
    reg, judge, _ = await _registry(db)
    new_id = await _skipped_write(reg)
    judge.fail = True

    counts = await reg.recheck_conflicts()
    assert counts == {"pending": 1, "judged": 0, "still_pending": 1, "yielded": False}
    assert reg.get(new_id)["conflict_check"] == "failed"
    assert reg.conflict_check_reason(new_id) == "judge_error"
    calls = len(judge.calls)
    await reg.recheck_conflicts()
    assert len(judge.calls) == calls

    registry_service._recheck_skip_until[new_id] = 0
    judge.fail = False
    await reg.recheck_conflicts()
    assert reg.get(new_id)["conflict_check"] == "done"


async def test_recheck_reads_candidates_with_the_records_own_corpus(db):
    reg, judge, old_id = await _registry(db)
    new_id = await _skipped_write(reg)
    seen: list = []
    original = reg._lexical_conflict_candidates

    def spy(obj, access=registry_service._UNFILTERED):
        seen.append(access)
        return original(obj, access)

    reg._lexical_conflict_candidates = spy
    await reg.recheck_conflicts()
    corpus = reg.get(new_id)["corpus_id"]
    assert len(seen) == 1
    assert seen[0].purpose == "read"
    assert seen[0].corpus_ids == (frozenset({corpus}) if corpus else frozenset())
    assert reg.get(new_id)["conflict_check"] == "done"


async def test_edited_record_is_not_overwritten(db):
    reg, judge, _ = await _registry(db)
    new_id = await _skipped_write(reg)
    original = judge.__call__

    async def edit_during_judgment(new, existing):
        reg._set_conflict_check(new_id, "failed", "judge_error")
        return await original(new, existing)

    reg.judge = edit_during_judgment
    counts = await reg.recheck_conflicts()
    assert counts["judged"] == 0
    assert reg.get(new_id)["conflict_check"] == "failed"
    assert reg.relationships(new_id, direction="out", type="conflicts_with") == []


async def test_write_time_timeout_queues_the_check(db, monkeypatch):
    reg, judge, _ = await _registry(db)

    async def slow(new, existing):
        await asyncio.sleep(1)

    reg.judge = slow
    monkeypatch.setattr(registry_service, "_WRITE_CHECK_SECONDS", 0.3)
    monkeypatch.setattr(registry_service, "_WRITE_CHECK_SAVE_SECONDS", 0.1)
    result = await reg.put_object({**FIELDS, "title": NEW}, AGENT)
    assert result["conflict_check"] == "pending"
    assert result["conflict_check_reason"] == "queued"
    await asyncio.sleep(0.2)
    assert reg.conflict_check_reason(result["object"]["id"]) == "queued"


async def test_background_pass_runs_only_with_judging_enabled(monkeypatch, tmp_path):
    from mira import registry as registry_pkg
    from mira.registry import conflicts

    reg = Registry(RegistryDB(path=str(tmp_path / "registry.db")), judge=None)
    monkeypatch.setattr(registry_pkg, "get_registry", lambda create=True: reg)
    assert await registry_pkg._recheck_conflicts_once() is None

    reg.judge = conflicts.requester_judge()
    monkeypatch.delenv(conflicts._WORKER_FLAG, raising=False)
    monkeypatch.setattr("mira.review_api.service.current", lambda: None)
    assert await registry_pkg._recheck_conflicts_once() is None

    monkeypatch.setenv(conflicts._WORKER_FLAG, "1")
    assert await registry_pkg._recheck_conflicts_once() == {
        "pending": 0,
        "judged": 0,
        "still_pending": 0,
        "yielded": False,
    }


async def test_slow_judge_write_returns_pending_and_recheck_stores_the_verdict(db, monkeypatch):
    """HAI-15659: a write never waits on a slow judge; the recheck records its verdict."""
    from mira import registry as registry_pkg

    woken: list[bool] = []
    monkeypatch.setattr(registry_pkg, "wake_recheck", lambda: woken.append(True))
    reg, judge, old_id = await _registry(db)
    slow = asyncio.Event()
    slow.set()

    async def judge_slowly_on_write(new: dict, existing: dict) -> dict:
        if slow.is_set():
            await asyncio.sleep(30)
        return await judge(new, existing)

    reg.judge = judge_slowly_on_write
    started = time.monotonic()
    written = await reg.put_object({**FIELDS, "title": NEW}, AGENT)
    assert time.monotonic() - started < 2
    new_id = written["object"]["id"]
    assert written["conflict_check"] == "pending"
    assert written["conflict_check_reason"] == "queued"
    assert written["conflicts"] == []
    assert woken == [True]
    assert reg.session_conflicts(FIELDS["session"])["pending_checks"] == [new_id]

    slow.clear()
    counts = await reg.recheck_conflicts()

    assert counts == {"pending": 1, "judged": 1, "still_pending": 0, "yielded": False}
    stored = reg.detail(new_id)
    assert stored["conflict_check"] == "done"
    (conflict,) = stored["conflicts"]
    assert conflict["target_id"] == old_id
    assert conflict["relation"] == "narrows"
    assert conflict["new_clause"] == NEW_CLAUSE
    assert conflict["existing_clause"] == OLD_CLAUSE
    session = reg.session_conflicts(FIELDS["session"])
    assert session["pending_checks"] == []
    assert session["unresolved"] is True


async def test_write_never_calls_a_seat_judge(db, monkeypatch):
    """A worker seat judgment takes a model turn; the write leaves it to the recheck."""
    from mira.registry import conflicts

    reg, judge, old_id = await _registry(db)
    monkeypatch.setenv(conflicts._WORKER_FLAG, "1")
    monkeypatch.setattr(conflicts, "_WORKER_WRITE_JUDGE", judge)
    reg.judge = conflicts.requester_judge()

    written = await reg.put_object({**FIELDS, "title": NEW}, AGENT)
    assert written["conflict_check"] == "pending"
    assert written["conflict_check_reason"] == "queued"
    assert judge.calls == []

    counts = await reg.recheck_conflicts()
    assert counts["judged"] == 1
    assert [existing for _, existing in judge.calls] == [old_id]
    assert reg.get(written["object"]["id"])["conflict_check"] == "done"


async def test_queued_checks_are_rechecked_before_older_retries(db):
    reg, judge, _ = await _registry(db)
    older = await _skipped_write(reg, "Only the upper shelf holds twelve widgets.")
    reg.judge = None
    queued = (await reg.put_object({**FIELDS, "title": NEW}, AGENT))["object"]["id"]
    reg._set_conflict_check(queued, "pending", "queued")
    assert [obj["id"] for obj in reg._recheck_queue(2)] == [queued, older]


async def test_a_queued_write_wakes_the_recheck_loop(monkeypatch):
    from mira import registry as registry_pkg

    passes: list[int] = []

    async def once():
        passes.append(1)

    monkeypatch.setattr(registry_pkg, "_recheck_conflicts_once", once)
    loop_task = asyncio.create_task(registry_pkg._recheck_conflicts_loop(interval=3600))
    try:
        async with asyncio.timeout(2):
            while not passes:
                await asyncio.sleep(0.01)
            registry_pkg.wake_recheck()
            while len(passes) < 2:
                await asyncio.sleep(0.01)
    finally:
        loop_task.cancel()
        await asyncio.gather(loop_task, return_exceptions=True)
    assert registry_pkg._recheck_wake is None


async def test_recheck_slower_than_its_own_budget_stays_pending(db, monkeypatch):
    reg, judge, _ = await _registry(db)
    monkeypatch.setattr(registry_service, "WRITE_JUDGE_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(registry_service, "RECHECK_JUDGE_TIMEOUT_SECONDS", 0.05)

    async def stuck(new: dict, existing: dict) -> dict:
        await asyncio.Event().wait()
        raise AssertionError

    reg.judge = stuck
    written = await reg.put_object({**FIELDS, "title": NEW}, AGENT)
    new_id = written["object"]["id"]
    assert written["conflict_check_reason"] == "queued"
    counts = await reg.recheck_conflicts()
    assert counts == {"pending": 1, "judged": 0, "still_pending": 1, "yielded": False}
    assert reg.conflict_check_reason(new_id) == "timeout"
    assert new_id in registry_service._recheck_skip_until


def test_writes_stay_fast_and_the_recheck_fits_measured_worker_latency():
    from mira.registry import conflicts

    # Datadog pages at 3 s; a write's whole check must end well before that.
    assert conflicts.WRITE_JUDGE_TIMEOUT_SECONDS <= 2
    assert registry_service._WRITE_CHECK_SECONDS <= 2
    # Measured worker p99 19.3 s, max 24.8 s (HAI-15659).
    assert conflicts.RECHECK_JUDGE_TIMEOUT_SECONDS >= 2 * 19.3
    assert conflicts.SEAT_JUDGE_TIMEOUT_SECONDS >= conflicts.RECHECK_JUDGE_TIMEOUT_SECONDS


async def test_job_seat_write_without_a_background_recheck_is_not_queued(db, monkeypatch):
    """No recheck can reach the requester judge outside a job, so nothing is queued."""
    from mira.llm.kory import job_llm
    from mira.registry import conflicts

    reg, _, _ = await _registry(db)
    monkeypatch.delenv(conflicts._WORKER_FLAG, raising=False)
    monkeypatch.setattr("mira.review_api.service.current", lambda: None)
    monkeypatch.setattr("mira.registry.get_registry", lambda create=True: reg)
    reg.judge = conflicts.requester_judge()

    class SlowSeat:
        async def complete(self, messages, json_mode=True):  # type: ignore[no-untyped-def]
            await asyncio.sleep(30)

    token = job_llm.set(SlowSeat())
    try:
        started = time.monotonic()
        written = await reg.put_object({**FIELDS, "title": NEW}, AGENT)
    finally:
        job_llm.reset(token)
    assert time.monotonic() - started < 2
    assert written["conflict_check"] == "failed"
    assert written["conflict_check_reason"] == "timeout"
    assert reg.session_conflicts(FIELDS["session"])["pending_checks"] == []


async def test_slow_lookup_without_a_judge_is_not_queued(db, monkeypatch):
    reg, _, _ = await _registry(db)
    reg.judge = None
    monkeypatch.setattr(registry_service, "WRITE_JUDGE_TIMEOUT_SECONDS", 0.05)
    real = reg._lexical_conflict_candidates

    def slow(*args):
        time.sleep(0.3)
        return real(*args)

    monkeypatch.setattr(reg, "_lexical_conflict_candidates", slow)
    written = await reg.put_object({**FIELDS, "title": NEW}, AGENT)
    assert written["conflict_check"] == "failed"
    assert written["conflict_check_reason"] == "timeout"


async def test_a_never_saved_pending_check_is_rechecked_once_stale(db):
    reg, judge, old_id = await _registry(db)
    new_id = (await reg.put_object({**FIELDS, "title": NEW}, AGENT))["object"]["id"]
    # A write whose save failed leaves its own blank ``pending`` behind.
    reg._set_conflict_check(new_id, "pending", "")
    assert reg._recheck_queue(5) == []
    clock = reg.clock
    reg.clock = lambda: clock() + registry_service.STALE_PENDING_SECONDS + 1
    try:
        assert [obj["id"] for obj in reg._recheck_queue(5)] == [new_id]
        counts = await reg.recheck_conflicts()
    finally:
        reg.clock = clock
    assert counts["judged"] == 1
    assert reg.get(new_id)["conflict_check"] == "done"


async def test_session_conflicts_tells_a_given_up_check_from_a_clean_one(db, monkeypatch):
    reg, judge, _ = await _registry(db)
    judge.fail = True
    written = await reg.put_object({**FIELDS, "title": NEW}, AGENT)
    new_id = written["object"]["id"]
    session = reg.session_conflicts(FIELDS["session"])
    assert session["pending_checks"] == []
    assert session["unfinished_checks"] == [
        {"object_id": new_id, "conflict_check": "failed", "reason": "judge_error"}
    ]
    assert session["unresolved"] is False


def test_late_worker_answers_outlive_the_recheck_wait_and_its_backoff():
    from mira import registry as registry_pkg
    from mira.auto_review import store as auto_store
    from mira.registry import conflicts

    # The seat call stays open past the recheck's wait, so a late answer is stored.
    assert conflicts.SEAT_JUDGE_TIMEOUT_SECONDS >= conflicts.RECHECK_JUDGE_TIMEOUT_SECONDS + 10
    # The stored answer survives until the backed-off retry reuses it.
    assert auto_store.LATE_ANSWER_KEEP_SECONDS > (
        registry_service.RECHECK_BACKOFF_SECONDS + registry_pkg.RECHECK_INTERVAL_SECONDS
    )


async def test_jev_flags_without_word_overlap_but_judge_decides(db, monkeypatch, tmp_path):
    from mira.registry import jev

    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    reg, judge, old_id = await _registry(db)
    title = "Store inventory outdoors."
    calls = []

    def score(token, state, instruction, texts, timeout):
        calls.append((instruction, texts))
        return [0.9] * len(texts)

    monkeypatch.setattr(jev, "request_scores", score)

    # A high score alone cannot create a conflict.
    async def dismiss(new, existing):
        judge.calls.append((new["id"], existing["id"]))
        return {"relation": "none", "new_clause": "", "existing_clause": "", "confidence": 0.9}

    reg.judge = dismiss
    monkeypatch.setattr(jev, "key", lambda: "example")
    result = await reg.put_object({**FIELDS, "title": title}, AGENT)
    oid = result["object"]["id"]
    assert not calls and not judge.calls
    assert result["conflict_check"] == "pending"
    await reg.recheck_conflicts()
    assert calls and calls[0][0] == jev.CONFLICT
    assert judge.calls == [(oid, old_id)]
    assert not reg.relationships(oid, direction="out", type="conflicts_with")
    monkeypatch.setattr(jev, "key", lambda: "")
    assert reg.conflict_candidates(reg.get(oid), None) == ([], 0)
