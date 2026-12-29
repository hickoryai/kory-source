"""Background and cross-object writes never undo a concurrent human transition (HAI-12825).

Each test fires a person's action inside the race window: after the background
path listed the object, before it takes that object's lock. The background path
must re-read and recheck under the lock. Afterwards the projection must agree
with the newest decision version.
"""

from __future__ import annotations

from contextlib import contextmanager

import pytest

from mira.registry import Actor
from mira.registry.db import RegistryDB
from mira.registry.model import RegistryError
from mira.registry.service import Registry
from tests import registry_policy as rp

HUMAN = Actor("human", "zane")
AGENT = Actor("agent", "a1", "claude-opus-5-5")
REPO = "hickoryai/kory-source"


class Clock:
    now = 1_800_000_000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def reg(tmp_path, clock) -> Registry:
    return Registry(RegistryDB(path=str(tmp_path / "r.db")), clock=clock)


async def _claim(reg, title="Q", actor=AGENT, branch="feat/x") -> str:
    out = await reg.put_object(
        {
            "kind": "decision",
            "title": title,
            "body": title,
            "repo": REPO,
            "session": "s",
            "branch": branch,
        },
        actor,
    )
    return out["object"]["id"]


def interleave(reg, monkeypatch, oid, action):
    """Run ``action`` the first time anything asks for ``oid``'s lock."""
    real = reg._object_lock
    fired: list[int] = []

    @contextmanager
    def lock(object_id):
        if object_id == oid and not fired:
            fired.append(1)
            action()
        with real(object_id):
            yield

    monkeypatch.setattr(reg, "_object_lock", lock)
    return fired


def assert_consistent(reg, oid):
    obj = reg.get(oid)
    rows = reg.db.execute(
        "SELECT revision, approval_status, realization FROM registry_decision_versions "
        "WHERE object_id = ? ORDER BY revision",
        (oid,),
    )
    if rows:
        assert [r[0] for r in rows] == list(range(1, len(rows) + 1))
        assert obj["decision_revision"] == rows[-1][0]
        assert (obj["status"], obj["realization"]) == (rows[-1][1], rows[-1][2])
    return [r[1:] for r in rows]


def _push(reg, branch="feat/x"):
    return reg.on_push(REPO, branch)


def _merge_event(reg, branch="feat/x"):
    return reg.on_pull_request(
        REPO,
        branch,
        action="closed",
        merged=True,
        pr_url=f"https://github.com/{REPO}/pull/1",
        merge_commit="m1",
    )


async def test_push_does_not_undo_a_confirmation(reg, monkeypatch):
    q = await _claim(reg)
    fired = interleave(reg, monkeypatch, q, lambda: reg.confirm(q, HUMAN))
    assert _push(reg) == [q]
    assert fired
    after = reg.get(q)
    assert (after["status"], after["realization"], after["author_kind"]) == (
        "recorded",
        "in_progress",
        "human",
    )
    assert assert_consistent(reg, q) == [("recorded", "stated"), ("recorded", "in_progress")]


async def test_push_does_not_undo_a_retirement(reg, monkeypatch):
    q = await _claim(reg)
    interleave(reg, monkeypatch, q, lambda: reg.retire(q, HUMAN, access=rp.page_admin()))
    assert _push(reg) == []
    assert (reg.get(q)["status"], reg.get(q)["realization"]) == ("retired", "stated")
    assert assert_consistent(reg, q)[-1] == ("retired", "stated")


async def test_merge_event_does_not_undo_a_retirement(reg, monkeypatch):
    q = await _claim(reg)
    interleave(reg, monkeypatch, q, lambda: reg.retire(q, HUMAN, access=rp.page_admin()))
    assert _merge_event(reg) == []
    assert reg.get(q)["status"] == "retired" and reg.get(q)["merge_commit"] == ""
    assert assert_consistent(reg, q)[-1] == ("retired", "stated")


async def test_merge_event_keeps_an_interleaved_confirmation(reg, monkeypatch):
    q = await _claim(reg)
    interleave(reg, monkeypatch, q, lambda: reg.confirm(q, HUMAN))
    assert _merge_event(reg) == [q]
    after = reg.get(q)
    assert (after["status"], after["realization"], after["author_kind"]) == (
        "recorded",
        "merged",
        "human",
    )
    assert assert_consistent(reg, q)[-1] == ("recorded", "merged")


async def test_expiry_recovery_does_not_undo_a_person(reg, monkeypatch):
    q = await _claim(reg)
    obj = reg.get(q)
    obj.update(status="rejected", status_reason="expired")  # what the former expiry did
    reg._write(obj)

    def person_retires():
        row = reg.get(q)
        row.update(status="retired", status_reason="not what we decided", decided_by="zane")
        reg._write(row)

    interleave(reg, monkeypatch, q, person_retires)
    assert reg.recover_expired() == {"recorded": 0, "superseded": 0, "by_source": {}}
    after = reg.get(q)
    assert (after["status"], after["status_reason"]) == ("retired", "not what we decided")


async def test_supersession_does_not_overwrite_a_concurrently_retired_target(reg, monkeypatch):
    old = await _claim(reg, "Old", HUMAN, "b1")
    new = await _claim(reg, "New", HUMAN, "b2")
    interleave(
        reg,
        monkeypatch,
        old,
        lambda: reg.retire(old, Actor("human", "pat"), access=rp.page_admin()),
    )
    reg.supersede(new, old, HUMAN)
    assert reg.get(old)["status"] == "retired"  # the retirement stands
    assert reg.get(new)["status"] == "recorded"
    assert assert_consistent(reg, old)[-1] == ("retired", "stated")
    assert_consistent(reg, new)


@pytest.mark.parametrize("replace", ["supersede", "correct"])
async def test_a_target_retired_before_the_status_check_is_refused(reg, monkeypatch, replace):
    """Retired while the caller waits to start its write: refused, and nothing is linked."""
    # In both orders of the two ids, which is the order their locks are taken in.
    for old_first in (True, False):
        while True:
            old = await _claim(reg, "Old", HUMAN, "b1")
            new = await _claim(reg, "New", HUMAN, "b2")
            if (old < new) is old_first:
                break
        real = reg.db.transaction
        fired: list[int] = []

        @contextmanager
        def begin(*args, real=real, fired=fired, old=old, **kwargs):
            # The caller has read both records and now waits for its write transaction.
            if not fired:
                fired.append(1)
                reg.retire(old, Actor("human", "pat"), rp.page_admin())
            with real(*args, **kwargs):
                yield

        with monkeypatch.context() as m:
            m.setattr(reg.db, "transaction", begin)
            with pytest.raises(RegistryError, match=f"{old} is already retired"):
                getattr(reg, replace)(new, old, HUMAN)
        assert fired and reg.get(old)["status"] == "retired"
        assert not reg.relationships(new, direction="out")


async def test_resolve_supersede_does_not_overwrite_a_concurrently_retired_target(reg, monkeypatch):
    approved = await _claim(reg, "A person's record", HUMAN, "b1")
    proposal = await _claim(reg, "An agent's record", AGENT, "b2")
    reg._add_rel(proposal, approved, "conflicts_with", HUMAN, status="active")
    interleave(
        reg,
        monkeypatch,
        approved,
        lambda: reg.retire(approved, Actor("human", "pat"), access=rp.page_admin()),
    )
    reg.resolve_conflict(proposal, "supersede", HUMAN)
    assert reg.get(approved)["status"] == "retired"
    assert assert_consistent(reg, approved)[-1] == ("retired", "stated")


async def test_conflict_check_result_does_not_undo_a_status_change(reg, monkeypatch):
    q = await _claim(reg)
    interleave(reg, monkeypatch, q, lambda: reg.retire(q, HUMAN, access=rp.page_admin()))
    reg._set_conflict_check(q, "done")
    assert reg.get(q)["status"] == "retired" and reg.get(q)["conflict_check"] == "done"
