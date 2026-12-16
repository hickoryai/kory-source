"""Background recheck of unfinished decision conflict checks (HAI-15559)."""

from __future__ import annotations

import asyncio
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


async def test_recheck_yields_between_judgments_and_saves_nothing(db):
    reg, judge, _ = await _registry(db)
    await reg.put_object({**FIELDS, "scope": "org", "title": "Each shelf holds widgets."}, PERSON)
    new_id = await _skipped_write(reg)
    judge.calls.clear()
    original = judge.__call__

    async def write_starts_during_first(new, existing):
        if not judge.calls:
            assert registry_service._write_judge_slots.acquire(blocking=False)
        return await original(new, existing)

    reg.judge = write_starts_during_first
    try:
        counts = await reg.recheck_conflicts()
    finally:
        registry_service._write_judge_slots.release()
    assert len(judge.calls) == 1
    assert counts["yielded"] is True
    assert reg.get(new_id)["conflict_check"] == "not_run"
    assert reg.relationships(new_id, direction="out", type="conflicts_with") == []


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
    original = reg.conflict_candidates

    def spy(obj, access=registry_service._UNFILTERED):
        seen.append(access)
        return original(obj, access)

    reg.conflict_candidates = spy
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


async def test_write_time_timeout_saves_its_reason(db, monkeypatch):
    reg, judge, _ = await _registry(db)

    async def slow(new, existing):
        await asyncio.sleep(1)

    reg.judge = slow
    monkeypatch.setattr(registry_service, "_WRITE_CHECK_SECONDS", 0.3)
    monkeypatch.setattr(registry_service, "_WRITE_CHECK_SAVE_SECONDS", 0.1)
    result = await reg.put_object({**FIELDS, "title": NEW}, AGENT)
    assert result["conflict_check_reason"] == "timeout"
    await asyncio.sleep(0.2)
    assert reg.conflict_check_reason(result["object"]["id"]) == "timeout"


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


async def test_slow_judge_times_out_on_write_and_finishes_on_recheck(db, monkeypatch):
    """HAI-15659: the recheck waits longer than a write, so a slow seat gets a verdict."""
    reg, judge, old_id = await _registry(db)
    monkeypatch.setattr(registry_service, "WRITE_JUDGE_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(registry_service, "RECHECK_JUDGE_TIMEOUT_SECONDS", 2.0)

    async def slow(new: dict, existing: dict) -> dict:
        await asyncio.sleep(0.3)
        return await judge(new, existing)

    reg.judge = slow
    written = await reg.put_object({**FIELDS, "title": NEW}, AGENT)
    new_id = written["object"]["id"]
    assert written["conflict_check"] == "failed"
    assert reg.conflict_check_reason(new_id) == "timeout"

    counts = await reg.recheck_conflicts()

    assert counts == {"pending": 1, "judged": 1, "still_pending": 0, "yielded": False}
    assert reg.get(new_id)["conflict_check"] == "done"
    links = reg.relationships(new_id, direction="out", type="conflicts_with")
    assert [link["target_id"] for link in links] == [old_id]


async def test_recheck_slower_than_its_own_budget_stays_pending(db, monkeypatch):
    reg, judge, _ = await _registry(db)
    monkeypatch.setattr(registry_service, "WRITE_JUDGE_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(registry_service, "RECHECK_JUDGE_TIMEOUT_SECONDS", 0.05)

    async def stuck(new: dict, existing: dict) -> dict:
        await asyncio.Event().wait()
        raise AssertionError

    reg.judge = stuck
    new_id = (await reg.put_object({**FIELDS, "title": NEW}, AGENT))["object"]["id"]
    counts = await reg.recheck_conflicts()
    assert counts == {"pending": 1, "judged": 0, "still_pending": 1, "yielded": False}
    assert reg.conflict_check_reason(new_id) == "timeout"
    assert new_id in registry_service._recheck_skip_until


def test_budgets_fit_measured_worker_latency():
    from mira.registry import conflicts

    # Measured p95 15.0 s, p99 19.3 s, max 24.8 s (HAI-15659).
    assert conflicts.WRITE_JUDGE_TIMEOUT_SECONDS >= 15
    assert conflicts.WRITE_JUDGE_TIMEOUT_SECONDS < registry_service._WRITE_CHECK_SECONDS
    assert conflicts.RECHECK_JUDGE_TIMEOUT_SECONDS >= 2 * 19.3
    assert conflicts.SEAT_JUDGE_TIMEOUT_SECONDS >= conflicts.RECHECK_JUDGE_TIMEOUT_SECONDS
