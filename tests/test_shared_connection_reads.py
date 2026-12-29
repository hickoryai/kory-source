"""A save's conflict check never keeps the other saves off the shared connection."""

from __future__ import annotations

import asyncio
import threading

import pytest

from mira.registry import area_authors, service
from mira.registry.access import context_for_actor
from mira.registry.service import Registry
from tests.server_db import BACKENDS
from tests.test_registry_challenge import (  # noqa: F401 - fixtures
    CHANGE,
    SAM,
    agent_of,
    client,
    held,
    put,
    reg,
    rules,
    save,
)

pytestmark = pytest.mark.parametrize("reg", BACKENDS, indirect=True)


@pytest.fixture
def reading(reg):  # noqa: F811
    """Another thread's snapshot read on the shared connection, until ``release`` is set."""
    began, release = threading.Event(), threading.Event()

    def read() -> None:
        with reg.db.transaction(snapshot=True):
            began.set()
            release.wait(10)

    thread = threading.Thread(target=read)
    thread.start()
    assert began.wait(5)
    yield release
    release.set()
    thread.join(10)


def test_a_snapshot_read_stops_writes_of_its_own_thread_only(reg, reading):  # noqa: F811
    assert reg.db.can_write
    reading.set()
    with reg.db.transaction(snapshot=True):
        assert not reg.db.can_write
    assert reg.db.can_write


def test_an_area_is_checked_while_another_thread_reads(reg, client, rules, reading, monkeypatch):  # noqa: F811
    find = area_authors.find

    def found(*args):
        reading.set()  # only a check that runs lets the reader go
        return find(*args)

    monkeypatch.setattr(area_authors, "find", found)
    timer = threading.Timer(5, reading.set)  # so a skipped check fails, not hangs
    timer.start()
    try:
        assert save(client)["challenge"] == "compare"
    finally:
        timer.cancel()
    assert held(reg) == 1


def test_other_writes_go_on_while_a_save_looks_for_conflicts(reg, monkeypatch):  # noqa: F811
    old = put(reg, "The oven is never opened while the timer runs")
    rank, blocked = Registry._human_word_candidates, []

    def slow(self, *args):
        with self.db.transaction(snapshot=True):
            write = threading.Thread(
                target=reg.db.execute,
                args=("UPDATE registry_decisions SET ticket = 'HAI-1' WHERE id = ?", (old,)),
                daemon=True,
            )
            write.start()
            write.join(3)
            blocked.append(write.is_alive())
            return rank(self, *args)

    monkeypatch.setattr(Registry, "_human_word_candidates", slow)
    put(reg, CHANGE, SAM)
    assert blocked == [False]
    assert reg.get(old)["ticket"] == "HAI-1"


def test_the_check_finds_the_same_candidates_on_its_own_connection(reg, rules):  # noqa: F811
    access = context_for_actor(agent_of(SAM))
    obj = reg.get(put(reg, CHANGE, SAM))
    found = reg._candidates_aside(obj, access, False)
    assert found == reg._lexical_conflict_candidates(obj, access, False)
    assert found[0]


def test_a_failed_candidate_read_leaves_the_record_saved(reg, monkeypatch):  # noqa: F811
    def broken(*_):
        raise RuntimeError("no")

    monkeypatch.setattr(Registry, "_lexical_conflict_candidates", broken)
    actor = agent_of(SAM)
    fields = {"title": CHANGE, "body": CHANGE, "repo": "example/kitchen", "session": "s"}
    saved = asyncio.run(
        reg.put_object({**fields, "branch": "b"}, actor, access=context_for_actor(actor))
    )
    assert reg.get(saved["object"]["id"])["conflict_check"] == "pending"


@pytest.mark.parametrize("known", [True, False], ids=["candidates", "none"])
@pytest.mark.parametrize("jev", [True, False], ids=["jev", "no-jev"])
def test_a_handed_over_check_ranks_only_when_the_answer_needs_it(reg, monkeypatch, known, jev):  # noqa: F811
    """With Jev on, every record a seat judge would get waits, so nothing is looked up."""
    if known:
        put(reg, CHANGE)

    async def judge(*_):
        raise AssertionError("a seat is never asked during a save")

    looked, find = [], Registry._lexical_conflict_candidates
    reg.judge = judge
    monkeypatch.setattr(service, "defers_from_write", lambda _: True)
    monkeypatch.setattr(service, "_wake_recheck", lambda: None)
    monkeypatch.setattr(service.jev, "key", lambda: "example" if jev else "")
    monkeypatch.setattr(
        Registry,
        "_lexical_conflict_candidates",
        lambda self, *args: (looked.append(1), find(self, *args))[1],
    )
    saved = put(reg, CHANGE, SAM)
    waits = jev or known
    assert reg.get(saved)["conflict_check"] == ("pending" if waits else "done")
    assert reg.conflict_check_reason(saved) == ("queued" if waits else "")
    assert len(looked) == (0 if jev else 1)
