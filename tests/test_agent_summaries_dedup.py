"""``ProvenanceStore.agent_summaries`` reads each shared attribution once per record.

A record can cite one piece of evidence in many quotes. Its shared attribution
rows are found through distinct (record, evidence) keys, so they come back once
per record, never once per quote, in the same order and with the same corpus
filter as before, followed by the rows of an imported record's own source
revisions.

Every record, person, corpus and source here is synthetic.
"""

from __future__ import annotations

from contextlib import nullcontext

import pytest

from mira.registry.access import AccessContext
from mira.registry.db import RegistryDB
from mira.registry.provenance import ProvenanceStore
from mira.registry.service import Registry
from tests.server_db import BACKENDS, fresh_database

READABLE = "corpus-readable"
HIDDEN = "corpus-hidden"
ACCESS = AccessContext(principal="reader", purpose="read", corpus_ids=frozenset({READABLE}))


@pytest.fixture(params=BACKENDS)
def reg(request, tmp_path):
    location = nullcontext(None) if request.param == "sqlite" else fresh_database(request.param)
    with location as url:
        registry = Registry(
            RegistryDB(url=url, path=str(tmp_path / "r.db")), judge=None, clock=lambda: 1e9
        )
        try:
            yield registry
        finally:
            registry.db.close()


def _attr(reg, aid, evidence_id, *, object_id="", role, kind, at, corpus=READABLE, **values):
    cols = {
        "attribution_id": aid,
        "evidence_id": evidence_id,
        "object_id": object_id,
        "role": role,
        "actor_kind": kind,
        "corpus_id": corpus,
        "created_at": at,
        **values,
    }
    marks = ", ".join("?" for _ in cols)
    reg.db.execute(
        f"INSERT INTO registry_attributions ({', '.join(cols)}) VALUES ({marks})",
        list(cols.values()),
    )


def _quotes(reg, object_id, evidence_id, count):
    for n in range(count):
        reg.db.execute(
            "INSERT INTO registry_decision_evidence (id, object_id, evidence_id, "
            "evidence_role, quote, quote_start, quote_end, stated_or_inferred, corpus_id) "
            "VALUES (?, ?, ?, 'statement', 'synthetic', ?, ?, 'stated', ?)",
            (f"dev-{object_id}-{evidence_id}-{n}", object_id, evidence_id, n, n + 1, READABLE),
        )


def _revision(reg, evidence_id, source_system, source_id):
    reg.db.execute(
        "INSERT INTO registry_source_revisions (evidence_id, source_system, source_type, "
        "source_id, content_sha256, observation_sha256, corpus_id, policy_version) "
        "VALUES (?, ?, 'ticket', ?, ?, ?, ?, 'v1')",
        (evidence_id, source_system, source_id, "c" + evidence_id, "o" + evidence_id, READABLE),
    )


@pytest.fixture
def seeded(reg):
    """Two records sharing cited evidence, each quoting it many times; one is imported."""
    # Direct rows, written for each record.
    _attr(reg, "d-1", "ev-direct", object_id="rec-1", role="decision_author", kind="bot", at=5)
    _attr(reg, "d-2", "ev-direct", object_id="rec-2", role="decision_author", kind="bot", at=5)
    # Shared rows on cited evidence. Inserted out of order: reads sort by time, then id.
    _attr(
        reg,
        "s-b",
        "ev-shared",
        role="invoking_actor",
        kind="human",
        at=2,
        original_identity="Robin Example",
    )
    _attr(
        reg,
        "s-a",
        "ev-shared",
        role="source_account",
        kind="bot",
        at=2,
        original_model="claude-opus-5-5",
        original_client="Example Client",
    )
    _attr(
        reg,
        "s-c",
        "ev-other",
        role="director",
        kind="human",
        at=1,
        original_identity="Casey Example",
    )
    _attr(
        reg,
        "s-hidden",
        "ev-shared",
        role="director",
        kind="human",
        at=0,
        corpus=HIDDEN,
        original_identity="Hidden Person",
    )
    _quotes(reg, "rec-1", "ev-shared", 12)
    _quotes(reg, "rec-1", "ev-other", 7)
    _quotes(reg, "rec-2", "ev-shared", 3)
    # rec-2 is imported: its own source revision carries rows too.
    _revision(reg, "ev-src", "linear", "ENG-7")
    _attr(
        reg,
        "src-1",
        "ev-src",
        role="source_account",
        kind="automation",
        at=0,
        original_bot="example-bot",
    )
    return reg


def _records():
    return [
        {"id": "rec-1", "model": ""},
        {"id": "rec-2", "model": "", "source_system": "linear", "source_id": "ENG-7"},
        {"id": "rec-1", "model": ""},  # a repeated record is read once
    ]


def test_each_shared_row_once_per_record_in_order_and_access_filtered(seeded, monkeypatch):
    store = ProvenanceStore(seeded)
    seen: list[list[str]] = []
    real = store._rows

    def capture(sql, params, cols, access):
        rows = real(sql, params, cols, access)
        seen.append([r["attribution_id"] for r in rows])
        return rows

    monkeypatch.setattr(store, "_rows", capture)
    summaries = store.agent_summaries(_records(), ACCESS)
    direct, shared, source = seen
    assert direct == ["d-1", "d-2"]
    # 22 quotes, yet each readable shared row comes back once per record that cites it.
    assert sorted(shared) == ["s-a", "s-a", "s-b", "s-b", "s-c"]
    assert source == ["src-1"]

    # An invoking actor outranks a director as the owner.
    assert summaries["rec-1"] == {
        "owner": "Robin Example",
        "agent": "Claude",
        "where": "Example Client",
    }
    assert summaries["rec-2"] == {
        "owner": "Robin Example",
        "agent": "Claude",
        "where": "Example Client",
    }


def test_rows_reach_each_record_direct_then_shared_then_imported(seeded, monkeypatch):
    from mira.registry import provenance

    got: list[list[str]] = []
    real = provenance.summarize_agent
    monkeypatch.setattr(
        provenance,
        "summarize_agent",
        lambda rows, model="": got.append([r["attribution_id"] for r in rows]) or real(rows, model),
    )
    ProvenanceStore(seeded).agent_summaries(_records(), ACCESS)
    rec_1, rec_2, rec_1_again = got
    # Oldest first, then by id; the hidden corpus's row is never read.
    assert rec_1 == ["d-1", "s-c", "s-a", "s-b"]
    assert rec_2 == ["d-2", "s-a", "s-b", "src-1"]
    assert rec_1_again == rec_1


def test_without_access_only_corpus_less_rows_are_read(seeded):
    summaries = ProvenanceStore(seeded).agent_summaries(_records(), None)
    assert summaries["rec-1"] == {"owner": None, "agent": None, "where": None}


def test_no_records_reads_nothing(seeded):
    assert ProvenanceStore(seeded).agent_summaries([], ACCESS) == {}
