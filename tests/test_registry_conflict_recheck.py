"""Background recheck of unfinished decision conflict checks (HAI-15559)."""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Iterator
from threading import BoundedSemaphore

import pytest

from mira.exceptions import LLMError
from mira.registry import mcp, recheck_state
from mira.registry import service as registry_service
from mira.registry.db import RegistryDB
from mira.registry.model import Actor
from mira.registry.service import Registry
from tests.screening_steps import ACCESS_RULE, LARGE, SMALL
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
    for name in ("_search_slots", "_grouped_search_slots"):
        monkeypatch.setattr(mcp, name, BoundedSemaphore(mcp._SEARCH_CONCURRENCY))


def _slots(busy: str) -> BoundedSemaphore:
    if busy == "write":
        return registry_service._write_judge_slots
    return mcp._search_slots if busy == "search" else mcp._grouped_search_slots


def _counts(**changed) -> dict:
    """A pass that found nothing, with ``changed``."""
    return {
        "picked": 0,
        "finished": 0,
        "over_cap": 0,
        "unfinished": 0,
        "waiting": 0,
        "stopped": "",
        **changed,
    }


def _later(reg: Registry, seconds: float) -> None:
    clock = reg.clock
    reg.clock = lambda: clock() + seconds


def _take_over(db: RegistryDB) -> str:
    """Another pass claims the lease of one that stopped renewing it."""
    db.execute(
        "UPDATE registry_sync_state SET updated_at = updated_at - ? "
        "WHERE stream = 'conflict_recheck'",
        (recheck_state.LEASE_SECONDS + 1,),
    )
    owner = recheck_state.claim_lease(db)
    assert owner
    return owner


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
                "screening": ACCESS_RULE,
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

    assert counts == _counts(picked=1, finished=1)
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
    assert counts == _counts()


@pytest.mark.parametrize("busy", ["write", "search", "grouped search"])
async def test_recheck_yields_to_foreground_work(db, busy):
    reg, judge, _ = await _registry(db)
    new_id = await _skipped_write(reg)
    slots = _slots(busy)
    assert slots.acquire(blocking=False)
    try:
        counts = await reg.recheck_conflicts()
    finally:
        slots.release()
    assert judge.calls == []
    assert counts == _counts(waiting=1, stopped="foreground")
    assert reg.get(new_id)["conflict_check"] == "not_run"
    assert registry_service._write_judge_slots._value == 2

    await reg.recheck_conflicts()
    assert reg.get(new_id)["conflict_check"] == "done"


@pytest.mark.parametrize("busy", ["write", "search"])
async def test_recheck_yields_between_candidates_and_keeps_the_verdict(db, busy):
    reg, judge, old_id = await _registry(db)
    other = await reg.put_object(
        {**FIELDS, "scope": "org", "title": "Each shelf holds widgets."}, PERSON
    )
    new_id = await _skipped_write(reg)
    judge.calls.clear()
    slots = _slots(busy)

    async def foreground_starts(new, existing):
        assert slots.acquire(blocking=False)
        return await judge(new, existing)

    reg.judge = foreground_starts
    try:
        counts = await reg.recheck_conflicts()
    finally:
        slots.release()
    assert counts == _counts(picked=1, waiting=1, stopped="foreground")
    assert len(judge.calls) == 1
    assert reg.get(new_id)["conflict_check"] == "not_run"

    # Nothing failed, so the next pass goes on at once with the other candidate.
    reg.judge = judge
    assert await reg.recheck_conflicts() == _counts(picked=1, finished=1)
    assert sorted(existing for _, existing in judge.calls) == sorted(
        [old_id, other["object"]["id"]]
    )
    assert reg.get(new_id)["conflict_check"] == "done"
    links = reg.relationships(new_id, direction="out", type="conflicts_with")
    assert [link["target_id"] for link in links] == [old_id]


@pytest.mark.parametrize("reason", ["disabled", "candidate_limit"])
async def test_reasons_that_would_repeat_are_never_retried(db, reason):
    reg, judge, _ = await _registry(db)
    new_id = await _skipped_write(reg)
    status = "partial" if reason == "candidate_limit" else "not_run"
    reg._set_conflict_check(new_id, status, reason)

    counts = await reg.recheck_conflicts()
    assert judge.calls == []
    assert counts == _counts()
    assert reg.get(new_id)["conflict_check"] == status


async def test_failed_retry_backs_off(db):
    reg, judge, _ = await _registry(db)
    new_id = await _skipped_write(reg)
    judge.fail = True

    counts = await reg.recheck_conflicts()
    assert counts == _counts(picked=1, unfinished=1, waiting=1)
    assert reg.get(new_id)["conflict_check"] == "failed"
    assert reg.conflict_check_reason(new_id) == "judge_error"
    calls = len(judge.calls)
    await reg.recheck_conflicts()
    assert len(judge.calls) == calls

    # A failure waits five minutes the first time, and an hour after that.
    _later(reg, recheck_state.FIRST_RETRY_SECONDS + 1)
    await reg.recheck_conflicts()
    assert len(judge.calls) == calls + 1
    _later(reg, recheck_state.FIRST_RETRY_SECONDS + 1)
    await reg.recheck_conflicts()
    assert len(judge.calls) == calls + 1
    _later(reg, recheck_state.RECHECK_BACKOFF_SECONDS)
    judge.fail = False
    await reg.recheck_conflicts()
    assert reg.get(new_id)["conflict_check"] == "done"


async def test_recheck_reads_candidates_with_the_records_own_corpus(db, monkeypatch):
    reg, judge, old_id = await _registry(db)
    new_id = await _skipped_write(reg)
    seen: list = []
    original = Registry._lexical_conflict_candidates

    def spy(self, obj, access=registry_service._UNFILTERED, *args):
        seen.append(access)
        return original(self, obj, access, *args)

    monkeypatch.setattr(Registry, "_lexical_conflict_candidates", spy)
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
    assert counts["finished"] == 0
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
    assert await registry_pkg._recheck_conflicts_once() == _counts()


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

    assert counts == _counts(picked=1, finished=1)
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
    assert counts["finished"] == 1
    assert [existing for _, existing in judge.calls] == [old_id]
    assert reg.get(written["object"]["id"])["conflict_check"] == "done"


async def test_queued_checks_are_rechecked_before_older_retries(db):
    reg, judge, _ = await _registry(db)
    older = await _skipped_write(reg, "Only the upper shelf holds twelve widgets.")
    reg.judge = None
    queued = (await reg.put_object({**FIELDS, "title": NEW}, AGENT))["object"]["id"]
    reg._set_conflict_check(queued, "pending", "queued")
    assert reg._recheck_queue(2) == [queued, older]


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
    assert counts == _counts(picked=1, unfinished=1, waiting=1)
    assert reg.conflict_check_reason(new_id) == "timeout"
    assert reg._recheck_queue(5) == []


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
    real = Registry._lexical_conflict_candidates

    def slow(*args):
        time.sleep(0.3)
        return real(*args)

    monkeypatch.setattr(Registry, "_lexical_conflict_candidates", slow)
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
        assert reg._recheck_queue(5) == [new_id]
        counts = await reg.recheck_conflicts()
    finally:
        reg.clock = clock
    assert counts["finished"] == 1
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
    # The first retry comes after a late answer can no longer be on its way.
    assert recheck_state.FIRST_RETRY_SECONDS > (
        2 * conflicts.SEAT_JUDGE_TIMEOUT_SECONDS + auto_store.LATE_ANSWER_GRACE_SECONDS
    )
    # So does the lease a crashed pass leaves behind.
    assert recheck_state.LEASE_SECONDS > (
        2 * conflicts.SEAT_JUDGE_TIMEOUT_SECONDS + auto_store.LATE_ANSWER_GRACE_SECONDS
    )
    # The stored answer survives until the backed-off retry reuses it.
    assert auto_store.LATE_ANSWER_KEEP_SECONDS > (
        recheck_state.RECHECK_BACKOFF_SECONDS + registry_pkg.RECHECK_INTERVAL_SECONDS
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


async def _many(db: RegistryDB, count: int) -> tuple[Registry, list[str], str]:
    """A registry with ``count`` org rules and one unchecked decision they all match."""
    reg = Registry(db, judge=None)
    old = [
        (await reg.put_object({**FIELDS, "scope": "org", "title": f"Shelf rule {n}."}, PERSON))[
            "object"
        ]["id"]
        for n in range(count)
    ]
    db.execute("UPDATE registry_decisions SET conflict_check = 'done'")
    new = (await reg.put_object({**FIELDS, "title": "No shelf rule."}, AGENT))["object"]["id"]
    reg._set_conflict_check(new, "pending", "queued")
    return reg, old, new


class Scripted:
    """Answers each candidate with a relation, or hangs on those in ``stuck``."""

    def __init__(self, stuck: set[str] = frozenset(), conflicts: set[str] = frozenset()) -> None:
        self.stuck, self.conflicts = set(stuck), set(conflicts)
        self.calls: list[str] = []

    async def __call__(self, new: dict, existing: dict) -> dict:
        self.calls.append(existing["id"])
        if existing["id"] in self.stuck:
            await asyncio.Event().wait()
        if existing["id"] in self.conflicts:
            clauses = {"new_clause": "No shelf rule", "existing_clause": "Shelf rule"}
            clauses["screening"] = ACCESS_RULE
            return {"relation": "reverses", **clauses, "confidence": 0.9}
        return {"relation": "none", "new_clause": "", "existing_clause": "", "confidence": 0.9}


def _rows(db: RegistryDB, table: str) -> int:
    return db.execute(f"SELECT COUNT(*) FROM {table}")[0][0]


def _nothing_kept(db: RegistryDB) -> bool:
    return not _rows(db, "registry_conflict_verdicts") and not _rows(
        db, "registry_conflict_rechecks"
    )


async def test_a_timeout_costs_only_its_own_candidate(db, monkeypatch):
    monkeypatch.setattr(registry_service, "RECHECK_JUDGE_TIMEOUT_SECONDS", 0.05)
    reg, old, new = await _many(db, 4)
    reg.judge = judge = Scripted(stuck={old[1]}, conflicts={old[3]})

    assert await reg.recheck_conflicts() == _counts(picked=1, unfinished=1, waiting=1)
    # The one after the timeout was asked, and its conflict is already visible.
    assert sorted(judge.calls) == sorted(old)
    row = reg.get(new)
    assert (row["conflict_check"], reg.conflict_check_reason(new)) == ("partial", "timeout")
    assert [link["target_id"] for link in reg._open_conflicts(new)] == [old[3]]

    # A restart keeps both the wait and the verdicts.
    judge = Scripted()
    reg = Registry(db, judge=judge)
    assert await reg.recheck_conflicts() == _counts(waiting=1)
    _later(reg, recheck_state.FIRST_RETRY_SECONDS + 1)
    assert await reg.recheck_conflicts() == _counts(picked=1, finished=1)
    assert judge.calls == [old[1]]
    assert reg.get(new)["conflict_check"] == "done"
    assert _nothing_kept(db)


async def test_a_reused_verdict_never_reopens_an_answered_link(db, monkeypatch):
    monkeypatch.setattr(registry_service, "RECHECK_JUDGE_TIMEOUT_SECONDS", 0.05)
    reg, old, new = await _many(db, 2)
    reg.judge = Scripted(stuck={old[1]}, conflicts={old[0]})
    await reg.recheck_conflicts()
    reg._set_rel_status(new, old[0], "conflicts_with", "kept_existing", PERSON.sub)

    reg.judge = Scripted()
    _later(reg, recheck_state.FIRST_RETRY_SECONDS + 1)
    assert (await reg.recheck_conflicts())["finished"] == 1
    assert reg._open_conflicts(new) == []


@pytest.mark.parametrize("edited", [False, True])
@pytest.mark.parametrize(
    ("status", "reopened"),
    [
        ("active", True),  # not answered; "defer" leaves a link like this
        ("kept_both", False),
        ("kept_existing", False),
        ("superseded_existing", False),
    ],
)
async def test_a_new_verdict_opens_only_an_unanswered_link(db, status, reopened, edited):
    """An answer holds for the pair, also when the record's text is edited later."""
    reg, old, new = await _many(db, 2)
    reg._add_rel(new, old[0], "conflicts_with", PERSON, status=status, relation="narrows")
    if edited:
        db.execute("UPDATE registry_decisions SET body = 'Shelf rule edit.' WHERE id = ?", (new,))
    reg.judge = judge = Scripted(conflicts=set(old))

    assert (await reg.recheck_conflicts())["finished"] == 1
    assert old[0] in judge.calls
    # The other pair was never answered, so its conflict opens as before.
    assert {r["target_id"] for r in reg._open_conflicts(new)} == {
        old[1],
        *([old[0]] if reopened else []),
    }


async def test_a_deferred_conflict_is_still_reported_after_a_recheck(db):
    reg, (old,), new = await _many(db, 1)
    reg.judge = Scripted(conflicts={old})
    await reg.recheck_conflicts()
    reg.resolve_conflict(new, "defer", PERSON)
    reg._set_conflict_check(new, "pending", "queued")

    assert (await reg.recheck_conflicts())["finished"] == 1
    session = reg.session_conflicts(FIELDS["session"])
    assert session["unresolved"] is True
    assert [c["object_id"] for c in session["conflicts"]] == [new]
    assert {r["target_id"] for r in reg._open_conflicts(new)} == {old}


@pytest.mark.parametrize("edited", ["record", "candidate"])
async def test_an_edit_asks_again_and_a_status_change_does_not(db, monkeypatch, edited):
    monkeypatch.setattr(registry_service, "RECHECK_JUDGE_TIMEOUT_SECONDS", 0.05)
    reg, old, new = await _many(db, 3)
    reg.judge = Scripted(stuck={old[2]})
    await reg.recheck_conflicts()

    target = new if edited == "record" else old[0]
    db.execute(
        "UPDATE registry_decisions SET decision_revision = decision_revision + 1, "
        "realization = 'merged' WHERE id = ?",
        (old[1],),
    )
    db.execute("UPDATE registry_decisions SET body = 'Shelf rule edit.' WHERE id = ?", (target,))
    reg.judge = judge = Scripted()
    _later(reg, recheck_state.FIRST_RETRY_SECONDS + 1)
    await reg.recheck_conflicts()
    assert sorted(judge.calls) == sorted(old if edited == "record" else [old[0], old[2]])


async def test_a_candidate_that_changes_while_judged_saves_nothing(db):
    reg, old, new = await _many(db, 1)
    judge = Scripted(conflicts={old[0]})

    async def edit_then_answer(record, existing):
        db.execute("UPDATE registry_decisions SET body = 'Other.' WHERE id = ?", (old[0],))
        return await judge(record, existing)

    reg.judge = edit_then_answer
    assert await reg.recheck_conflicts() == _counts(picked=1, waiting=1)
    assert reg._open_conflicts(new) == []
    assert _nothing_kept(db)


@pytest.mark.parametrize("retired", ["record", "candidate"])
async def test_a_superseded_decision_leaves_no_rows_behind(db, monkeypatch, retired):
    monkeypatch.setattr(registry_service, "RECHECK_JUDGE_TIMEOUT_SECONDS", 0.05)
    reg, old, new = await _many(db, 3)
    reg.judge = Scripted(stuck={old[2]})
    await reg.recheck_conflicts()
    assert _rows(db, "registry_conflict_verdicts") == 2

    target = new if retired == "record" else old[0]
    db.execute("UPDATE registry_decisions SET status = 'superseded' WHERE id = ?", (target,))
    reg.judge = judge = Scripted()
    _later(reg, recheck_state.FIRST_RETRY_SECONDS + 1)
    counts = await reg.recheck_conflicts()
    if retired == "record":
        assert (counts, judge.calls) == (_counts(), [])
    else:
        assert (counts, judge.calls) == (_counts(picked=1, finished=1), [old[2]])
    assert _nothing_kept(db)


async def test_over_the_cap_is_counted_apart_and_not_judged_again(db, caplog):
    reg, _, new = await _many(db, 11)
    reg.judge = judge = Scripted()
    with caplog.at_level("INFO"):
        assert await reg.recheck_conflicts() == _counts(picked=1, over_cap=1)
    assert len(judge.calls) == 8
    assert reg.conflict_check_reason(new) == "candidate_limit"
    assert (
        "Registry conflict recheck picked=1 finished=0 over_cap=1 unfinished=0 "
        "waiting=0 stopped=no" in caplog.text
    )
    assert await reg.recheck_conflicts() == _counts()
    assert _nothing_kept(db)


async def test_three_timeouts_in_a_row_stop_the_pass_and_say_so(db, monkeypatch, caplog):
    monkeypatch.setattr(registry_service, "RECHECK_JUDGE_TIMEOUT_SECONDS", 0.05)
    reg, old, _ = await _many(db, 5)
    reg.judge = judge = Scripted(stuck=set(old))
    with caplog.at_level("INFO"):
        counts = await reg.recheck_conflicts()
    assert counts == _counts(picked=1, unfinished=1, waiting=1, stopped="repeated_timeout")
    assert len(judge.calls) == 3
    assert "waiting=1 stopped=repeated_timeout" in caplog.text


@pytest.mark.parametrize("ending", ["foreground", "hourly_limit", "edited"])
async def test_a_failed_candidate_waits_however_the_pass_ends(db, monkeypatch, ending):
    monkeypatch.setattr(registry_service, "RECHECK_JUDGE_TIMEOUT_SECONDS", 0.05)
    reg, old, first = await _many(db, 2)
    second = (await reg.put_object({**FIELDS, "title": "No other shelf rule."}, AGENT))["object"][
        "id"
    ]
    reg._set_conflict_check(second, "pending", "queued")
    judge = Scripted()
    slots = registry_service._write_judge_slots
    asked: list[tuple[str, str]] = []

    async def first_call_hangs(new, existing):
        asked.append((new["id"], existing["id"]))
        if len(asked) == 1:
            if ending == "foreground":
                assert slots.acquire(blocking=False)
            elif ending == "hourly_limit":
                monkeypatch.setattr(recheck_state, "RECHECK_CALLS_PER_HOUR", 1)
            await asyncio.Event().wait()
        if len(asked) == 2 and ending == "edited":
            db.execute("UPDATE registry_decisions SET body = 'Edit.' WHERE id = ?", (first,))
        return await judge(new, existing)

    reg.judge = first_call_hangs
    counts = await reg.recheck_conflicts()
    assert counts["unfinished"] == 1
    if ending == "foreground":
        slots.release()
    if ending != "edited":
        # At the limit the pass still looks for records that need no call.
        picked = 2 if ending == "hourly_limit" else 1
        assert counts == _counts(picked=picked, unfinished=1, waiting=2, stopped=ending)
        assert len(asked) == 1
        monkeypatch.setattr(recheck_state, "RECHECK_CALLS_PER_HOUR", 300)
        # The next pass leaves the slow candidate alone and takes the other record.
        assert await reg.recheck_conflicts() == _counts(picked=1, finished=1, waiting=1)
    assert [record for record, _ in asked].count(second) == 2
    slow = asked[0]
    assert asked.count(slow) == 1

    _later(reg, recheck_state.FIRST_RETRY_SECONDS + 1)
    assert await reg.recheck_conflicts() == _counts(picked=1, finished=1)
    assert asked.count(slow) == 2


async def test_the_hourly_limit_stops_the_pass_and_says_so(db, monkeypatch, caplog):
    monkeypatch.setattr(recheck_state, "RECHECK_CALLS_PER_HOUR", 2)
    reg, old, new = await _many(db, 3)
    reg.judge = judge = Scripted()
    limited = _counts(picked=1, waiting=1, stopped="hourly_limit")
    assert await reg.recheck_conflicts() == limited
    assert len(judge.calls) == 2
    # A pass that could not ask anything still reports the queue.
    with caplog.at_level("INFO"):
        assert await reg.recheck_conflicts() == limited
    assert len(judge.calls) == 2
    assert "finished=0" in caplog.text and "waiting=1 stopped=hourly_limit" in caplog.text

    db.execute("UPDATE registry_conflict_prompts SET created_at = created_at - 3601")
    assert await reg.recheck_conflicts() == _counts(picked=1, finished=1)
    assert sorted(judge.calls) == sorted(old)
    assert reg.get(new)["conflict_check"] == "done"


async def test_one_pass_runs_at_a_time_across_servers(db):
    reg, old, _ = await _many(db, 1)
    second = Registry(db, judge=Scripted())
    during: list[dict] = []
    judge = Scripted()

    async def other_server_tries(new, existing):
        during.append(await second.recheck_conflicts())
        return await judge(new, existing)

    reg.judge = other_server_tries
    assert (await reg.recheck_conflicts())["finished"] == 1
    assert during == [_counts(waiting=1, stopped="other_pass")]
    assert second.judge.calls == []


async def test_a_crashed_pass_frees_its_lease(db):
    first = recheck_state.claim_lease(db)
    assert first
    assert recheck_state.renew_lease(db, first)
    assert recheck_state.claim_lease(db) is None
    second = _take_over(db)
    # The first pass finds out at its next candidate, and cannot free the second's.
    assert not recheck_state.renew_lease(db, first)
    recheck_state.release_lease(db, first)
    assert recheck_state.renew_lease(db, second)


async def test_a_server_with_a_fast_clock_cannot_take_over_a_running_pass(db):
    reg, _, _ = await _many(db, 1)
    ahead = 2 * recheck_state.LEASE_SECONDS
    second = Registry(db, judge=Scripted(), clock=lambda: time.time() + ahead)
    during: list[dict] = []
    judge = Scripted()

    async def other_server_tries(new, existing):
        during.append(await second.recheck_conflicts())
        return await judge(new, existing)

    reg.judge = other_server_tries
    assert await reg.recheck_conflicts() == _counts(picked=1, finished=1)
    assert during == [_counts(waiting=1, stopped="other_pass")]
    assert second.judge.calls == []


@pytest.mark.parametrize("ahead", [7200, -7200])
async def test_a_server_with_a_wrong_clock_keeps_the_shared_hourly_limit(db, monkeypatch, ahead):
    monkeypatch.setattr(recheck_state, "RECHECK_CALLS_PER_HOUR", 2)
    reg, _, _ = await _many(db, 3)
    wrong = Registry(db, judge=Scripted(), clock=lambda: time.time() + ahead)
    limited = _counts(picked=1, waiting=1, stopped="hourly_limit")
    reg.judge = Scripted()
    assert await reg.recheck_conflicts() == limited
    assert len(reg.judge.calls) == 2
    assert await wrong.recheck_conflicts() == limited
    assert wrong.judge.calls == []

    # Its own calls count for the other servers, and only for an hour.
    db.execute("DELETE FROM registry_conflict_prompts")
    wrong._record_prompt("", "dec_a", "dec_b")
    monkeypatch.setattr(recheck_state, "RECHECK_CALLS_PER_HOUR", 1)
    assert recheck_state.limit_reached(db)
    db.execute("UPDATE registry_conflict_prompts SET created_at = created_at - 3601")
    assert not recheck_state.limit_reached(db)


async def test_an_unreachable_seat_stops_after_one_call(db):
    reg, _, _ = await _many(db, 4)
    calls = []

    async def no_seat(new, existing):
        calls.append(1)
        raise LLMError("seat_provider_unconfigured", detail="no seat")

    reg.judge = no_seat
    counts = await reg.recheck_conflicts()
    assert counts == _counts(picked=1, unfinished=1, waiting=1, stopped="no_model_available")
    assert calls == [1]


async def test_a_new_plain_summary_asks_a_seat_judge_again(db, monkeypatch):
    """A seat reads public wording, so its verdict follows that wording."""
    from mira.registry import conflicts

    reg, old, new = await _many(db, 1)
    reg.judge = conflicts.public_judge(Scripted(), db)
    obj, cand = reg.get(new), reg.get(old[0])
    before = reg._judge_inputs(obj, [cand])
    public = registry_service._wording.public_records
    monkeypatch.setattr(
        registry_service._wording,
        "public_records",
        lambda source, rows: [{**r, "summary": "Written later."} for r in public(source, rows)],
    )
    assert reg._judge_inputs(obj, [cand]) != before


@pytest.mark.parametrize(
    ("stopped", "wait"), [("foreground", 5.0), ("repeated_timeout", 60.0), ("hourly_limit", 300.0)]
)
async def test_the_loop_waits_by_why_the_pass_stopped(monkeypatch, stopped, wait):
    from mira import registry as registry_pkg

    waits: list[float] = []

    async def once():
        return _counts(stopped=stopped)

    def timeout(seconds):
        waits.append(seconds)
        raise asyncio.CancelledError

    monkeypatch.setattr(registry_pkg, "_recheck_conflicts_once", once)
    monkeypatch.setattr(registry_pkg.asyncio, "timeout", timeout)
    with pytest.raises(asyncio.CancelledError):
        await registry_pkg._recheck_conflicts_loop()
    assert waits == [wait]


async def test_an_answered_candidate_edited_later_in_the_turn_is_asked_again(db):
    reg, old, new = await _many(db, 2)
    judge = Scripted()

    async def edit_the_first_during_the_last(record, existing):
        if judge.calls:
            db.execute(
                "UPDATE registry_decisions SET body = 'Edited.' WHERE id = ?", (judge.calls[0],)
            )
        return await judge(record, existing)

    reg.judge = edit_the_first_during_the_last
    assert await reg.recheck_conflicts() == _counts(picked=1, waiting=1)
    edited = judge.calls[0]
    reg.judge = judge = Scripted()
    assert await reg.recheck_conflicts() == _counts(picked=1, finished=1)
    assert judge.calls == [edited]


async def test_a_record_settled_after_the_pass_chose_it_is_left_alone(db):
    reg, _, first = await _many(db, 1)
    second = (await reg.put_object({**FIELDS, "title": "No other shelf rule."}, AGENT))["object"][
        "id"
    ]
    reg._set_conflict_check(second, "pending", "queued")
    asked = []
    judge = Scripted()

    async def settle_the_other(record, existing):
        asked.append(record["id"])
        other = {first: second, second: first}[record["id"]]
        reg._set_conflict_check(other, "done", "")
        return await judge(record, existing)

    reg.judge = settle_the_other
    assert (await reg.recheck_conflicts())["finished"] == 1
    assert len(asked) == 1


async def test_a_verdict_about_replaced_public_wording_is_not_saved(db, monkeypatch):
    from mira.registry import conflicts

    reg, old, new = await _many(db, 1)
    wording = {"text": "before"}
    seen: list[str] = []
    monkeypatch.setattr(
        registry_service._wording,
        "public_records",
        lambda source, rows: [{**r, "summary": wording["text"]} for r in rows],
    )
    judge = Scripted(conflicts={old[0]})

    async def inner(record, existing):
        seen.append(existing["summary"])
        answer = await judge(record, existing)
        wording["text"] = "after"  # a plain summary written while the judge reads
        return answer

    reg.judge = conflicts.public_judge(inner, db)
    assert await reg.recheck_conflicts() == _counts(picked=1, waiting=1)
    assert reg._open_conflicts(new) == []
    assert _nothing_kept(db)

    # The next pass asks about the new wording, and only then shows the conflict.
    assert await reg.recheck_conflicts() == _counts(picked=1, finished=1)
    assert seen == ["before", "after"]
    assert [link["target_id"] for link in reg._open_conflicts(new)] == old


@pytest.mark.parametrize("when", ["before", "during"])
async def test_a_candidate_that_leaves_the_corpus_is_not_judged_or_linked(db, when):
    reg, old, new = await _many(db, 1)
    judge = Scripted(conflicts={old[0]})

    def leave() -> None:
        db.execute(
            "UPDATE registry_decisions SET corpus_id = 'example-corpus' WHERE id = ?", (old[0],)
        )

    async def leave_then_answer(record, existing):
        if when == "during":
            leave()
        return await judge(record, existing)

    reg.judge = leave_then_answer
    if when == "before":
        inputs = reg._judge_inputs

        def leave_after_lookup(*args):
            reg._judge_inputs = inputs
            leave()
            return inputs(*args)

        reg._judge_inputs = leave_after_lookup
    assert await reg.recheck_conflicts() == _counts(picked=1, waiting=1)
    assert len(judge.calls) == (when == "during")
    assert reg._open_conflicts(new) == []
    assert _nothing_kept(db)


async def test_a_pass_cut_off_after_a_timeout_still_waits(db, monkeypatch):
    monkeypatch.setattr(registry_service, "RECHECK_JUDGE_TIMEOUT_SECONDS", 0.05)
    reg, _, _ = await _many(db, 2)
    calls = []
    second = asyncio.Event()

    async def hang(record, existing):
        calls.append(existing["id"])
        if len(calls) == 2:
            monkeypatch.setattr(registry_service, "RECHECK_JUDGE_TIMEOUT_SECONDS", 60)
            second.set()
        await asyncio.Event().wait()

    reg.judge = hang
    running = asyncio.create_task(reg.recheck_conflicts())
    await asyncio.wait_for(second.wait(), 20)
    running.cancel()
    await asyncio.gather(running, return_exceptions=True)
    assert await reg.recheck_conflicts() == _counts(waiting=1)
    # Two failures of one turn count once.
    recheck_state.put_off(db, "dec_x", 0.0)
    recheck_state.put_off(db, "dec_x", 10.0, same_turn=True)
    assert db.execute(
        "SELECT attempts, retry_at FROM registry_conflict_rechecks WHERE object_id = 'dec_x'"
    ) == [(1, 10.0 + recheck_state.FIRST_RETRY_SECONDS)]


async def test_a_pass_cancelled_while_claiming_frees_the_lease(db, monkeypatch):
    reg, _, _ = await _many(db, 1)
    reg.judge = Scripted()
    claiming, go = threading.Event(), threading.Event()
    claim = recheck_state.claim_lease

    def slow_claim(*args):
        claiming.set()
        assert go.wait(20)
        return claim(*args)

    monkeypatch.setattr(recheck_state, "claim_lease", slow_claim)
    running = asyncio.create_task(reg.recheck_conflicts())
    assert await asyncio.to_thread(claiming.wait, 20)
    running.cancel()
    await asyncio.sleep(0.05)
    go.set()
    await asyncio.gather(running, return_exceptions=True)
    assert running.cancelled()
    assert claim(db)


async def test_an_unhashable_judge_can_answer(db):
    from dataclasses import dataclass, field

    @dataclass
    class Plain:
        calls: list = field(default_factory=list)

        async def __call__(self, new, existing):
            self.calls.append(existing["id"])
            return {"relation": "none", "new_clause": "", "existing_clause": "", "confidence": 0.9}

    reg, old, _ = await _many(db, 1)
    reg.judge = judge = Plain()
    assert (await reg.recheck_conflicts())["finished"] == 1
    assert judge.calls == old


@pytest.mark.parametrize("answer", ["conflict", "timeout"])
async def test_a_pass_that_lost_its_lease_saves_nothing(db, monkeypatch, answer):
    """A server that slept past its lease wakes up with the last answer."""
    reg, old, new = await _many(db, 1)
    judge = Scripted(conflicts={old[0]})
    taken = []

    async def other_pass_takes_over(record, existing):
        taken.append(_take_over(db))
        if answer == "timeout":
            raise TimeoutError
        return await judge(record, existing)

    reg.judge = other_pass_takes_over
    counts = await reg.recheck_conflicts()
    assert (counts["finished"], counts["waiting"], counts["stopped"]) == (0, 1, "lease_lost")
    assert taken[0]
    assert reg.relationships(new, direction="out", type="conflicts_with") == []
    assert _nothing_kept(db)
    assert reg.get(new)["conflict_check"] == "pending"
    # The new owner keeps its lease.
    assert recheck_state.renew_lease(db, taken[0])


async def test_a_pass_that_lost_its_lease_does_not_finish_the_check(db, monkeypatch):
    reg, _, new = await _many(db, 1)
    reg.judge = Scripted()
    keep = reg._keep_verdict

    def lose_the_lease_after(*args):
        kept = keep(*args)
        _take_over(db)
        return kept

    monkeypatch.setattr(reg, "_keep_verdict", lose_the_lease_after)
    counts = await reg.recheck_conflicts()
    assert (counts["finished"], counts["waiting"], counts["stopped"]) == (0, 1, "lease_lost")
    assert reg.get(new)["conflict_check"] == "pending"


async def test_a_pass_cancelled_with_its_retry_time_still_queued_saves_it(db):
    from concurrent.futures import ThreadPoolExecutor

    reg, _, _ = await _many(db, 1)
    free = threading.Event()
    loop = asyncio.get_running_loop()
    executor = ThreadPoolExecutor(max_workers=1)
    loop.set_default_executor(executor)
    failed = asyncio.Event()

    async def fail_with_every_worker_busy(record, existing):
        loop.run_in_executor(None, free.wait, 20)
        failed.set()
        raise TimeoutError

    reg.judge = fail_with_every_worker_busy
    running = asyncio.create_task(reg.recheck_conflicts())
    await asyncio.wait_for(failed.wait(), 20)
    await asyncio.sleep(0.05)
    running.cancel()
    await asyncio.sleep(0.05)
    free.set()
    await asyncio.gather(running, return_exceptions=True)
    assert running.cancelled()
    assert await reg.recheck_conflicts() == _counts(waiting=1)


@pytest.mark.parametrize("change", ["lease", "corpus", "limit"])
async def test_a_call_that_may_no_longer_start_never_reaches_the_judge(db, monkeypatch, change):
    """The last check runs in the transaction that records the call."""
    reg, old, new = await _many(db, 1)
    reg.judge = judge = Scripted(conflicts={old[0]})
    admit = reg._admit_call

    def change_first(*args):
        if change == "lease":
            _take_over(db)
        elif change == "corpus":
            db.execute(
                "UPDATE registry_decisions SET corpus_id = 'example-corpus' WHERE id = ?",
                (old[0],),
            )
        else:
            monkeypatch.setattr(recheck_state, "RECHECK_CALLS_PER_HOUR", 0)
        return admit(*args)

    monkeypatch.setattr(reg, "_admit_call", change_first)
    before = _rows(db, "registry_conflict_prompts")
    stopped = {"lease": "lease_lost", "corpus": "", "limit": "hourly_limit"}[change]
    assert await reg.recheck_conflicts() == _counts(picked=1, waiting=1, stopped=stopped)
    assert judge.calls == []
    assert _rows(db, "registry_conflict_prompts") == before
    assert reg._open_conflicts(new) == []
    assert _nothing_kept(db)


async def test_a_pass_that_lost_its_lease_sweeps_nothing(db, monkeypatch):
    reg, _, _ = await _many(db, 1)
    reg.judge = judge = Scripted()
    claim = recheck_state.claim_lease

    def claim_then_lose(db):
        owner = claim(db)
        monkeypatch.setattr(recheck_state, "claim_lease", claim)
        _take_over(db)
        recheck_state.put_off(db, "dec_x", reg.clock())  # the new owner's row
        return owner

    monkeypatch.setattr(recheck_state, "claim_lease", claim_then_lose)
    assert await reg.recheck_conflicts() == _counts(waiting=1, stopped="lease_lost")
    assert judge.calls == []
    assert _rows(db, "registry_conflict_rechecks") == 1


async def test_a_finished_check_and_its_cleanup_are_saved_together(db, monkeypatch):
    """Cleaning up later could delete what a newer pass has saved by then."""
    reg, _, new = await _many(db, 1)
    reg.judge = judge = Scripted()
    forget = recheck_state.forget

    def fail(*args):
        forget(*args)
        raise RuntimeError("lost the database")

    monkeypatch.setattr(recheck_state, "forget", fail)
    with pytest.raises(RuntimeError, match="lost the database"):
        await reg.recheck_conflicts()
    assert reg.get(new)["conflict_check"] == "pending"
    assert _rows(db, "registry_conflict_verdicts") == 1

    monkeypatch.setattr(recheck_state, "forget", forget)
    assert await reg.recheck_conflicts() == _counts(picked=1, finished=1)
    assert len(judge.calls) == 1
    assert _nothing_kept(db)


async def test_an_answered_candidate_that_leaves_the_corpus_reopens_the_lookup(db):
    reg, _, new = await _many(db, 2)
    judge = Scripted()

    async def move_the_first_during_the_last(record, existing):
        if judge.calls:
            db.execute(
                "UPDATE registry_decisions SET corpus_id = 'example-corpus' WHERE id = ?",
                (judge.calls[0],),
            )
        return await judge(record, existing)

    reg.judge = move_the_first_during_the_last
    assert await reg.recheck_conflicts() == _counts(picked=1, waiting=1)
    assert reg.get(new)["conflict_check"] == "pending"
    reg.judge = judge = Scripted()
    assert await reg.recheck_conflicts() == _counts(picked=1, finished=1)
    assert judge.calls == []


@pytest.mark.parametrize("write", ["_link_conflict", "_set_conflict_check"])
async def test_an_edit_of_the_candidate_waits_for_the_checked_write(db, monkeypatch, write):
    """A verdict, or the finished check, is saved about the text that was checked."""
    reg, old, new = await _many(db, 1)
    reg.judge = Scripted(conflicts={old[0]})
    other = RegistryDB(url=db._url, path=db._path, migrate_schema=False)
    edit = threading.Thread(
        target=other.execute,
        args=("UPDATE registry_decisions SET body = 'Edit.' WHERE id = ?", (old[0],)),
    )
    original = getattr(reg, write)
    waited: list[bool] = []

    def edit_meanwhile(*args, **kwargs):
        if not waited:
            edit.start()
            edit.join(0.5)
            waited.append(edit.is_alive())
        return original(*args, **kwargs)

    monkeypatch.setattr(reg, write, edit_meanwhile)
    try:
        await reg.recheck_conflicts()
        await asyncio.to_thread(edit.join, 20)
        assert waited == [True]
        assert not edit.is_alive()
        assert reg.get(old[0])["body"] == "Edit."
        assert [link["target_id"] for link in reg._open_conflicts(new)] == old
    finally:
        other.close()


@pytest.mark.parametrize("wants", ["candidate_row", "record_lock"])
async def test_finishing_a_check_does_not_deadlock_with_a_save(db, monkeypatch, wants):
    """A save holds the ownership lock when it asks for a row or a record's lock."""
    from mira.registry.repository_scope import ownership_transaction

    if not db.server:
        pytest.skip("SQLite has one writer at a time")
    reg, old, new = await _many(db, 1)
    reg.judge = Scripted()
    other = RegistryDB(url=db._url, migrate_schema=False)
    holds, failed = threading.Event(), []

    def save() -> None:
        try:
            with ownership_transaction(other):
                holds.set()
                time.sleep(0.5)  # the recheck reaches its own locks meanwhile
                if wants == "candidate_row":
                    other.execute(
                        "UPDATE registry_decisions SET body = 'Edit.' WHERE id = ?", (old[0],)
                    )
                else:
                    other.execute("SELECT pg_advisory_xact_lock(hashtext(?))", (new,))
        except Exception as exc:
            failed.append(exc)

    saving = threading.Thread(target=save)
    answers_hold = reg._answers_hold

    def save_first(*args):
        saving.start()
        assert holds.wait(20)
        return answers_hold(*args)

    monkeypatch.setattr(reg, "_answers_hold", save_first)
    try:
        first = await reg.recheck_conflicts()
        await asyncio.to_thread(saving.join, 20)
        assert failed == []
        if db.postgres:
            # Writers share the lock: the check finishes, and the save lands after it.
            assert first == _counts(picked=1, finished=1)
            assert reg.get(new)["conflict_check"] == "done"
            return
        assert first == _counts(picked=1, waiting=1)
        assert reg.get(new)["conflict_check"] == "pending"
        # The next pass finishes it, and asks again only about an edited candidate.
        monkeypatch.setattr(reg, "_answers_hold", answers_hold)
        assert await reg.recheck_conflicts() == _counts(picked=1, finished=1)
        assert len(reg.judge.calls) == (2 if wants == "candidate_row" else 1)
    finally:
        other.close()


async def test_a_record_with_every_verdict_saved_finishes_at_the_hourly_limit(db, monkeypatch):
    reg, _, unanswered = await _many(db, 1)
    answered = (await reg.put_object({**FIELDS, "title": "No other shelf rule."}, AGENT))["object"][
        "id"
    ]
    reg._set_conflict_check(unanswered, "done")
    reg._set_conflict_check(answered, "pending", "queued")
    reg.judge = judge = Scripted()
    save = reg._save_conflict_check

    def lose_the_database(*args, **kwargs):
        raise RuntimeError("lost the database")

    monkeypatch.setattr(reg, "_save_conflict_check", lose_the_database)
    with pytest.raises(RuntimeError, match="lost the database"):
        await reg.recheck_conflicts()
    monkeypatch.setattr(reg, "_save_conflict_check", save)
    calls = len(judge.calls)
    assert calls

    # The older record still needs a call, so it waits and does not hold up the other.
    # The newest has no verdict either: at the limit its candidates are not searched.
    reg._set_conflict_check(unanswered, "pending", "queued")
    reg.judge = None
    newest = (await reg.put_object({**FIELDS, "title": "Never a shelf rule."}, AGENT))["object"][
        "id"
    ]
    reg.judge = judge
    reg._set_conflict_check(newest, "pending", "queued")
    assert reg._recheck_queue(20) == [unanswered, answered, newest]
    searched: list[str] = []
    search = reg._conflict_candidates_async

    async def count_searches(obj, *args):
        searched.append(obj["id"])
        return await search(obj, *args)

    monkeypatch.setattr(reg, "_conflict_candidates_async", count_searches)
    monkeypatch.setattr(recheck_state, "RECHECK_CALLS_PER_HOUR", 0)
    assert await reg.recheck_conflicts() == _counts(
        picked=3, finished=1, waiting=2, stopped="hourly_limit"
    )
    assert searched == [unanswered, answered]
    assert len(judge.calls) == calls
    assert reg.get(answered)["conflict_check"] == "done"
    assert reg.get(unanswered)["conflict_check"] == "pending"


@pytest.mark.parametrize("busy", ["write", "search"])
async def test_foreground_work_that_starts_during_admission_stops_the_call(db, monkeypatch, busy):
    reg, _, _ = await _many(db, 1)
    reg.judge = judge = Scripted()
    slots = _slots(busy)
    still_reads = reg._still_reads

    def start_foreground_work(*args):
        assert slots.acquire(blocking=False)
        return still_reads(*args)

    monkeypatch.setattr(reg, "_still_reads", start_foreground_work)
    before = _rows(db, "registry_conflict_prompts")
    assert await reg.recheck_conflicts() == _counts(picked=1, waiting=1, stopped="foreground")
    assert judge.calls == []
    assert _rows(db, "registry_conflict_prompts") == before


@pytest.mark.parametrize("edited", ["old", "new"])
@pytest.mark.parametrize("found", ["small", "none"])
async def test_an_edit_of_either_record_screens_their_open_conflict_again(
    db, monkeypatch, edited, found
):
    monkeypatch.setenv("KORY_SOURCE_DECISION_CHECKS", "on")
    reg, judge, old_id = await _registry(db)
    new_id = await _skipped_write(reg)
    await reg.recheck_conflicts()
    session = FIELDS["session"]
    assert reg.session_conflicts(session)["unresolved"] is True
    calls = []

    async def small(new, existing):
        calls.append((new["id"], existing["id"]))
        said = {"relation": "none", "new_clause": "", "existing_clause": "", "confidence": 0.9}
        if found == "none" and len(calls) > 1 or existing["id"] != old_id:
            return said
        clauses = {"new_clause": new["title"], "existing_clause": existing["title"]}
        return {**said, **clauses, "relation": "narrows", "screening": SMALL}

    reg.judge = small

    def edit(title):
        obj = reg.get({"old": old_id, "new": new_id}[edited])
        reg._write({**obj, "title": title})

    edit("Each rack carries a dozen boxes.")
    assert await reg.recheck_conflicts() == _counts(picked=1, finished=1)
    assert calls == [(new_id, old_id)]
    assert reg.session_conflicts(session)["unresolved"] is False
    # No word in common, so the usual lookup would not find the older record.
    edit("Zebra quartz.")
    assert reg.session_conflicts(session)["unresolved"] is True
    assert await reg.recheck_conflicts() == _counts(picked=1, finished=1)
    assert calls == [(new_id, old_id)] * 2
    assert reg.session_conflicts(session)["unresolved"] is False
    # Nothing changed since, so nothing is asked again.
    assert await reg.recheck_conflicts() == _counts()
    assert len(calls) == 2


async def test_a_changed_conflict_is_not_taken_up_for_a_retired_record(db):
    reg, judge, old_id = await _registry(db)
    await _skipped_write(reg)
    await reg.recheck_conflicts()
    judge.calls.clear()
    reg._write({**reg.get(old_id), "title": "Other words.", "status": "retired"})
    assert await reg.recheck_conflicts() == _counts()
    assert judge.calls == []


@pytest.mark.parametrize("found", ["narrows", "none"])
@pytest.mark.parametrize("saved", ["note", "stop"])
async def test_a_verdict_stands_only_for_the_words_the_judge_read(db, monkeypatch, found, saved):
    monkeypatch.setenv("KORY_SOURCE_DECISION_CHECKS", "on")
    reg, _, old_id = await _registry(db)
    new_id = await _skipped_write(reg)
    await reg.recheck_conflicts()  # Saves a stop.
    said = {"relation": "narrows", "new_clause": NEW_CLAUSE, "existing_clause": OLD_CLAUSE}
    pair = (reg.get(new_id), reg.get(old_id))
    if saved == "note":
        reg._link_conflict(new_id, {**said, "existing_id": old_id, "screening": SMALL}, AGENT)
        assert reg.session_conflicts(FIELDS["session"])["unresolved"] is False

    async def edited_meanwhile(new, existing):
        reg._write({**reg.get(old_id), "title": "Only an admin may move a shelf."})
        return {**said, "relation": found, "confidence": 0.9, "screening": SMALL}

    judgment, reason = await reg._judge_candidate(*pair, edited_meanwhile, 5, asyncio.to_thread)
    assert reason == ""
    reg._save_conflict_check(new_id, AGENT, [judgment], "done", float("inf"))
    assert reg.get(new_id)["conflict_check"] == "pending"  # The new words are judged later.
    [held] = reg.session_conflicts(FIELDS["session"])["conflicts"]
    step = "not_screened" if saved == "note" else "access_control"
    assert (held["action"], held["step"]) == ("stop", step)
    monkeypatch.setenv("KORY_SOURCE_DECISION_CHECKS", "off")
    assert reg.session_conflicts(FIELDS["session"])["unresolved"] is (saved == "stop")


@pytest.mark.parametrize("steps", [LARGE, ACCESS_RULE])
async def test_new_words_that_do_not_clash_end_an_old_question_but_no_stop(db, monkeypatch, steps):
    monkeypatch.setenv("KORY_SOURCE_DECISION_CHECKS", "on")
    reg, judge, old_id = await _registry(db)
    new_id = await _skipped_write(reg)

    async def clash(new, existing):
        return {**await judge(new, existing), "screening": steps}

    reg.judge = clash
    await reg.recheck_conflicts()
    assert reg.session_conflicts(FIELDS["session"])["unresolved"] is True
    # The judge finds no clash with any other title.
    reg._write({**reg.get(old_id), "title": "Each rack carries a dozen boxes."})
    assert await reg.recheck_conflicts() == _counts(picked=1, finished=1)
    assert reg.session_conflicts(FIELDS["session"])["unresolved"] is (steps is ACCESS_RULE)
    assert [r["status"] for r in reg._open_conflicts(new_id)] == ["active"]
    assert await reg.recheck_conflicts() == _counts()


async def test_a_write_shows_no_digest_of_the_words(db, monkeypatch):
    monkeypatch.setenv("KORY_SOURCE_DECISION_CHECKS", "on")
    reg, _, _ = await _registry(db)
    result = await reg.put_object({**FIELDS, "title": NEW}, AGENT)
    assert result["conflicts"] and result["judgments"]
    assert all("words" not in j for j in [*result["conflicts"], *result["judgments"]])


async def test_changed_conflicts_are_queued_with_one_scan(db, monkeypatch):
    reg, _, old_id = await _registry(db)
    new = [await _skipped_write(reg, f"{NEW_CLAUSE} holds {n} widgets.") for n in range(3)]
    await reg.recheck_conflicts()
    reg._write({**reg.get(old_id), "title": "Each rack carries a dozen boxes."})
    scan, scans = registry_service._screening.changed, []

    def once(db):
        scans.append(scan(db))
        reg._set_conflict_check(new[0], "partial", "disabled")  # Settled since the scan.
        return scans[-1]

    monkeypatch.setattr(registry_service._screening, "changed", once)
    reg._queue_changed_conflicts()
    assert [sorted(ids) for ids in scans] == [sorted(new)]
    assert [reg.get(key)["conflict_check"] for key in new] == ["partial", "pending", "pending"]
