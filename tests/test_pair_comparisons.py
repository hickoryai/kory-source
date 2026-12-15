"""The pair comparison cache is optional, revision-bound, and reader-scoped."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from threading import Barrier

import pytest

from mira import registry
from mira.registry import pair_comparisons
from mira.registry.access import AccessContext
from mira.registry.db import RegistryDB
from mira.registry.mcp import handle_message
from mira.registry.model import Actor
from mira.registry.pair_comparisons import (
    _access_key,
    get_pair_comparisons,
    save_pair_comparison,
)
from mira.registry.service import Registry
from tests.server_db import BACKENDS, fresh_database

ACTOR = Actor("agent", "reader", "test-model")
ACCESS = AccessContext(
    principal="registry-jwt:reader", purpose="read", corpus_ids=frozenset({"private"})
)


def add_claim(reg, title, **fields):
    record = reg._blank("decision", ACTOR)
    record.update(title=title, **fields)
    return reg._write(record, insert=True)


def pair(reg, first, second):
    live = reg.live_set(ids=[first["id"], second["id"]], access=ACCESS)
    # A rejected record is history, not a live member, and still has a revision.
    revisions = {
        member["id"]: member["comparison_revision"]
        for member in [*(m for g in live["groups"] for m in g["members"]), *live["history"]]
    }
    return {
        "first_id": first["id"],
        "first_revision": revisions[first["id"]],
        "second_id": second["id"],
        "second_revision": revisions[second["id"]],
    }


def verdict(pair_args, reason="The first clause limits the policy to one case."):
    return {
        **pair_args,
        "subject_id": pair_args["first_id"],
        "verdict": "narrows",
        "reason": reason,
    }


@pytest.fixture
def reg(tmp_path):
    with closing(RegistryDB(path=str(tmp_path / "registry.db"))) as db:
        yield Registry(db)


@pytest.mark.parametrize("backend", BACKENDS)
def test_concurrent_and_reversed_saves_keep_one_verdict(backend, tmp_path):
    with ExitStack() as stack:
        connection = (
            {"path": str(tmp_path / "pairs.db")}
            if backend == "sqlite"
            else {"url": stack.enter_context(fresh_database(backend))}
        )
        reader, writer = [
            Registry(stack.enter_context(closing(RegistryDB(**connection))), clock=lambda: 21.0)
            for _ in range(2)
        ]
        a, b = [
            add_claim(reader, title, corpus_id="private") for title in ("One case", "All cases")
        ]
        stale = pair(reader, a, b)
        assert save_pair_comparison(reader, verdict(stale), ACTOR, ACCESS) == {"saved": True}
        reader.db.execute(
            "UPDATE registry_decisions SET body = ? WHERE id = ?", ("edited", a["id"])
        )
        forward = pair(reader, a, b)
        backward = pair(reader, b, a)
        assert forward != stale
        barrier = Barrier(2, timeout=10)

        def save(reg, args):
            barrier.wait()
            return save_pair_comparison(reg, args, ACTOR, ACCESS)

        with ThreadPoolExecutor(max_workers=2) as pool:
            one = pool.submit(save, reader, verdict(forward, "First reason"))
            two = pool.submit(
                save, writer, {**verdict(backward, "Second reason"), "subject_id": a["id"]}
            )
            assert one.result() == two.result() == {"saved": True}

        [saved] = get_pair_comparisons(reader, [forward, backward], ACCESS)["items"]
        assert (saved["first_id"], saved["second_id"]) == tuple(sorted([a["id"], b["id"]]))
        assert saved["subject_id"] == a["id"]
        assert saved["verdict"] == "narrows"
        assert saved["reason"] in {"First reason", "Second reason"}
        assert saved["model"] == "test-model"
        assert saved["compared_at"] == 21.0
        assert save_pair_comparison(reader, verdict(forward, "Retry"), ACTOR, ACCESS) == {
            "saved": True
        }
        assert get_pair_comparisons(reader, [backward], ACCESS) == {"items": [saved]}
        # The stale revision is gone and the concurrent saves left one current row.
        assert saved_keys(reader) == [(_access_key(ACCESS), *sorted([a["id"], b["id"]]))]


def saved_keys(reg):
    return sorted(
        reg.db.execute("SELECT access_key, first_id, second_id FROM registry_pair_comparisons")
    )


def saved_revisions(reg, args):
    return reg.db.execute(
        "SELECT first_revision, second_revision FROM registry_pair_comparisons "
        "WHERE access_key = ? AND first_id = ? AND second_id = ?",
        (_access_key(ACCESS), *sorted([args["first_id"], args["second_id"]])),
    )


def test_saving_a_newer_revision_deletes_only_that_pairs_older_rows(reg):
    a, b, c = [add_claim(reg, title, corpus_id="private") for title in ("a", "b", "c")]
    other_access = AccessContext(
        principal="registry-jwt:other", purpose="read", corpus_ids=ACCESS.corpus_ids
    )
    old = pair(reg, a, b)
    neighbor = pair(reg, a, c)
    for args in (old, neighbor):
        assert save_pair_comparison(reg, verdict(args), ACTOR, ACCESS) == {"saved": True}
    assert save_pair_comparison(reg, verdict(old), ACTOR, other_access) == {"saved": True}

    reg.db.execute("UPDATE registry_decisions SET body = ? WHERE id = ?", ("edited", b["id"]))
    new = pair(reg, a, b)
    assert new != old
    assert save_pair_comparison(reg, verdict(new), ACTOR, ACCESS) == {"saved": True}

    first, second = sorted([a["id"], b["id"]])
    assert saved_revisions(reg, new) == [
        (new["first_revision"], new["second_revision"])
        if new["first_id"] == first
        else (new["second_revision"], new["first_revision"])
    ]
    # The neighbouring pair and the other reader's copy of the old pair are kept.
    assert len(get_pair_comparisons(reg, [neighbor], ACCESS)["items"]) == 1
    assert saved_keys(reg) == sorted(
        [
            (_access_key(ACCESS), first, second),
            (_access_key(ACCESS), *sorted([a["id"], c["id"]])),
            (_access_key(other_access), first, second),
        ]
    )


def test_timestamp_only_touch_keeps_saved_pair(reg):
    a, b = [add_claim(reg, title) for title in ("a", "b")]
    before = pair(reg, a, b)
    assert save_pair_comparison(reg, verdict(before), ACTOR, ACCESS) == {"saved": True}
    [saved] = get_pair_comparisons(reg, [before], ACCESS)["items"]

    reg.db.execute(
        "UPDATE registry_decisions SET updated_at = ? WHERE id = ?",
        (a["updated_at"] + 60, a["id"]),
    )
    after = pair(reg, a, b)

    assert after == before
    assert get_pair_comparisons(reg, [after], ACCESS) == {"items": [saved]}


def test_large_batch_and_long_reason_are_accepted(reg, monkeypatch):
    # Small statements make this batch span several lookups.
    monkeypatch.setattr(pair_comparisons, "_IDS_PER_STATEMENT", 7)
    monkeypatch.setattr(pair_comparisons, "_PAIRS_PER_STATEMENT", 11)
    claims = [add_claim(reg, f"claim {index}") for index in range(16)]
    pairs = [
        pair(reg, first, second)
        for index, first in enumerate(claims)
        for second in claims[index + 1 :]
    ]
    assert len(pairs) == 120
    reason = "The first clause limits the policy to one case. " * 20
    assert len(reason.strip()) > 500
    for args in pairs:
        assert save_pair_comparison(reg, verdict(args, reason), ACTOR, ACCESS) == {"saved": True}

    items = get_pair_comparisons(reg, pairs, ACCESS)["items"]
    assert len(items) == 120
    assert {item["reason"] for item in items} == {reason.strip()}


def test_lookup_beyond_bind_parameter_limits_returns_empty(reg):
    revision = "0" * 64
    pairs = [
        {
            "first_id": f"missing-{index}-a",
            "first_revision": revision,
            "second_id": f"missing-{index}-b",
            "second_revision": revision,
        }
        for index in range(20_000)
    ]
    assert get_pair_comparisons(reg, pairs, ACCESS) == {"items": []}


def test_lookup_reads_only_current_revision_rows(reg, monkeypatch):
    a, b = [add_claim(reg, title) for title in ("a", "b")]
    for edit in range(4):
        if edit:
            reg.db.execute(
                "UPDATE registry_decisions SET body = ? WHERE id = ?", (f"edit {edit}", a["id"])
            )
        current = pair(reg, a, b)
        assert save_pair_comparison(reg, verdict(current), ACTOR, ACCESS) == {"saved": True}

    execute = reg.db.execute
    fetched = []

    def record_rows(sql, params=()):
        rows = execute(sql, params)
        if "FROM registry_pair_comparisons" in sql:
            fetched.extend(rows)
        return rows

    monkeypatch.setattr(reg.db, "execute", record_rows)
    assert len(get_pair_comparisons(reg, [current], ACCESS)["items"]) == 1
    assert len(fetched) == 1


@pytest.mark.parametrize(("column", "value"), [("body", "edited"), ("status", "rejected")])
def test_edit_invalidates_only_pairs_with_that_record(reg, column, value):
    a, b, c = [add_claim(reg, title) for title in ("a", "b", "c")]
    before = [pair(reg, a, b), pair(reg, a, c), pair(reg, b, c)]
    assert get_pair_comparisons(reg, before, ACCESS) == {"items": []}
    for args in before:
        assert save_pair_comparison(reg, verdict(args), ACTOR, ACCESS) == {"saved": True}

    # A legacy record can change without bumping decision_revision or the clock.
    reg.db.execute(f"UPDATE registry_decisions SET {column} = ? WHERE id = ?", (value, a["id"]))
    after = [pair(reg, a, b), pair(reg, a, c), pair(reg, b, c)]
    assert before[2] == after[2]
    assert before[:2] != after[:2]
    [unchanged] = get_pair_comparisons(reg, before + after, ACCESS)["items"]
    assert {unchanged["first_id"], unchanged["second_id"]} == {b["id"], c["id"]}
    assert save_pair_comparison(reg, verdict(before[0]), ACTOR, ACCESS) == {"saved": False}
    for args in after[:2]:
        assert save_pair_comparison(reg, verdict(args), ACTOR, ACCESS) == {"saved": True}
    assert len(get_pair_comparisons(reg, after, ACCESS)["items"]) == 3


async def test_mcp_access_validation_and_failure(reg, monkeypatch):
    a = add_claim(reg, "legacy")
    b = add_claim(reg, "private", corpus_id="private")
    args = pair(reg, a, b)
    monkeypatch.setattr(registry, "get_registry", lambda: reg)
    access = ACCESS
    monkeypatch.setattr("mira.registry.mcp.context_for_actor", lambda actor: access)

    async def call(name, arguments, actor=ACTOR):
        reply = await handle_message(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            },
            actor,
        )
        return reply["result"]

    save = "save_pair_comparison"
    lookup = "get_pair_comparisons"
    assert (await call(save, verdict(args)))["structuredContent"] == {"saved": True}
    assert (await call(lookup, {"pairs": [args]}))["structuredContent"]["items"]
    repeated = (await call(lookup, {"pairs": [args] * 101}))["structuredContent"]["items"]
    assert len(repeated) == 1
    assert (await call(save, {**verdict(args), "subject_id": "unrelated"}))["isError"]

    human = Actor("human", ACTOR.sub)
    assert (await call(save, verdict(args), human))["isError"]

    access = AccessContext(
        principal="registry-jwt:other", purpose="read", corpus_ids=ACCESS.corpus_ids
    )
    assert (await call(lookup, {"pairs": [args]}))["structuredContent"] == {
        "items": [],
        "has_more": False,
        "next_cursor": None,
    }
    access = AccessContext(
        principal=ACCESS.principal, purpose="read", corpus_ids=frozenset({"other"})
    )
    assert (await call(lookup, {"pairs": [args]}))["structuredContent"] == {
        "items": [],
        "has_more": False,
        "next_cursor": None,
    }
    assert (await call(save, verdict(args)))["structuredContent"] == {"saved": False}
    access = AccessContext()
    for name, payload in ((lookup, {"pairs": [args]}), (save, verdict(args))):
        denied = await call(name, payload)
        assert denied["isError"]
        assert denied["content"] == [{"type": "text", "text": "not found"}]

    access = ACCESS
    execute = reg.db.execute

    def fail_insert(sql, params=()):
        if sql.startswith("INSERT INTO registry_pair_comparisons"):
            raise RuntimeError("database unavailable")
        return execute(sql, params)

    monkeypatch.setattr(reg.db, "execute", fail_insert)
    assert (await call(save, verdict(args)))["structuredContent"] == {"saved": False}
    assert (await call(lookup, {"pairs": [args]}))["structuredContent"]["items"]
