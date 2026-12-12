"""Migration 016: every record moves from ``registry_objects`` to its own table.

The data is shaped like a registry an older release left behind: records of
every kind named by ``reg_`` ids, the links, anchors, evidence, comments,
corrections and comparisons that name them, two copies of one ticket's work,
and work with no ticket. Old ids keep resolving through the API and MCP.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from mira.registry import Actor, NotFound, migrations, set_registry, split
from mira.registry.db import RegistryDB
from mira.registry.service import Registry

HUMAN = Actor("human", "pat")

_NEW_TABLES = (
    "registry_decisions",
    "registry_work",
    "registry_concepts",
    "registry_evidence",
    "registry_documents",
    "registry_id_aliases",
)

# Old ids are 12 hex digits, as releases before the split made them.
DECISION = "reg_00000000000d"
RULE = "reg_0000000000a1"
CONSTRAINT = "reg_0000000000c1"
REQUIREMENT = "reg_0000000000b1"
CONCEPT = "reg_0000000000c2"
EVIDENCE = "reg_0000000000e1"
DOCUMENT = "reg_0000000000f1"
WORK_LINEAR = "reg_000000000101"
WORK_COPY = "reg_000000000102"
WORK_NO_TICKET = "reg_000000000103"
WORK_OTHER = "reg_000000000104"


def _undo_016(db: RegistryDB) -> None:
    """The registry as it was before migration 016."""
    db.execute("DELETE FROM registry_schema_migrations WHERE version >= 16")
    db.execute("DROP INDEX IF EXISTS registry_comments_parent_id")
    db.execute("ALTER TABLE registry_comments DROP COLUMN parent_id")
    for table in _NEW_TABLES:
        db.execute(f"DROP TABLE IF EXISTS {table}")


def _legacy(db: RegistryDB, oid: str, kind: str, **fields: Any) -> None:
    row = {
        "id": oid,
        "kind": kind,
        "title": fields.pop("title", f"{kind} {oid[-3:]}"),
        "body": "",
        "status": "recorded",
        "author_kind": "human",
        "authority_tier": "explicit_human",
        "basis": "statement",
        "decided_by": "human:pat",
        "repo": "example/widget",
        "scope": "repo",
        "created_at": 1000.0,
        "updated_at": 1000.0,
    }
    row.update(fields)
    cols = ", ".join(row)
    db.execute(
        f"INSERT INTO registry_objects ({cols}) VALUES ({', '.join('?' * len(row))})",
        tuple(row.values()),
    )


def _link(db: RegistryDB, rid: str, source: str, target: str, kind: str) -> None:
    db.execute(
        "INSERT INTO registry_relationships (id, source_id, target_id, type, status, created_at) "
        "VALUES (?, ?, ?, ?, 'active', 1000)",
        (rid, source, target, kind),
    )
    db.execute(
        "INSERT INTO registry_relationship_evidence (id, relationship_id, relation_type, status, "
        "source_object_id, target_object_id, corpus_id) VALUES (?, ?, ?, 'active', ?, ?, '')",
        (f"rev_{rid}", rid, kind, source, target),
    )


def _old_registry(tmp_path) -> Registry:
    reg = Registry(RegistryDB(path=str(tmp_path / "r.db")), judge=None, clock=lambda: 2000.0)
    db = reg.db
    _undo_016(db)
    _legacy(db, DECISION, "decision", title="Retry uploads three times")
    _legacy(db, RULE, "rule", title="Never log tokens", scope="org", repo="")
    _legacy(db, CONSTRAINT, "constraint", title="Responses stay under 1 MB")
    _legacy(db, REQUIREMENT, "requirement", title="Exports finish in a minute", ticket="ABC-7")
    _legacy(db, CONCEPT, "concept", title="uploads")
    _legacy(
        db,
        EVIDENCE,
        "verification_evidence",
        title="pytest at abc",
        method="pytest",
        result="pass",
        tested_revision="a" * 40,
    )
    _legacy(
        db, DOCUMENT, "document", title="Export spec", source_system="linear", source_id="doc-1"
    )
    # One ticket twice: Linear's copy and a hand-made one written first.
    _legacy(
        db,
        WORK_LINEAR,
        "work",
        title="Faster exports (Linear)",
        ticket="ABC-7",
        source_system="linear",
        source_id="lin-1",
        created_at=1500.0,
    )
    _legacy(
        db, WORK_COPY, "work", title="Faster exports (by hand)", ticket="abc-7", created_at=900.0
    )
    _legacy(db, WORK_NO_TICKET, "work", title="Tidy the docs", ticket="")
    _legacy(db, WORK_OTHER, "work", title="Upload retries", ticket="XYZ-12")

    # Both copies record the decision: one link survives, with both evidence rows.
    _link(db, "rel_1", WORK_LINEAR, DECISION, "records")
    _link(db, "rel_2", WORK_COPY, DECISION, "records")
    # The retired "addresses" link becomes "records".
    _link(db, "rel_3", WORK_COPY, REQUIREMENT, "addresses")
    _link(db, "rel_4", DECISION, RULE, "derived_from")
    _link(db, "rel_5", WORK_LINEAR, DOCUMENT, "relates")
    _link(db, "rel_6", WORK_OTHER, WORK_NO_TICKET, "relates")
    _link(db, "rel_7", WORK_COPY, WORK_LINEAR, "relates")  # a self-link once merged
    _link(db, "rel_8", EVIDENCE, CONSTRAINT, "verifies")

    db.execute(
        "INSERT INTO registry_anchors (object_id, repo, path, qualified_name, created_at) "
        "VALUES (?, 'example/widget', 'src/upload.py', 'retry', 1000)",
        (DECISION,),
    )
    db.execute(
        "INSERT INTO registry_anchor_evidence (id, object_id, repository, observed_commit, path, "
        "corpus_id) VALUES ('ae_1', ?, 'example/widget', 'abc', 'src/upload.py', '')",
        (DECISION,),
    )
    db.execute(
        "INSERT INTO registry_conflict_answers (object_id, session, choice) VALUES (?, 's1', 'keep')",
        (RULE,),
    )
    db.execute(
        "INSERT INTO registry_conflict_prompts (id, session, object_id, candidate_id) "
        "VALUES ('cp_1', 's1', ?, ?)",
        (DECISION, RULE),
    )
    db.execute(
        "INSERT INTO registry_decision_evidence (id, object_id, evidence_id, evidence_role, quote, "
        "quote_start, quote_end, stated_or_inferred, corpus_id) "
        "VALUES ('de_1', ?, 'ev_1', 'statement', 'under 1 MB', 0, 10, 'stated', '')",
        (CONSTRAINT,),
    )
    db.execute(
        "INSERT INTO registry_decision_versions (object_id, revision, claim_text, approval_status, "
        "authority_tier, authority_policy_version, corpus_id) "
        "VALUES (?, 1, 'Never log tokens', 'approved', 'explicit_human', 'v1', '')",
        (RULE,),
    )
    db.execute(
        "INSERT INTO registry_owner_corrections (id, corpus_id, mode, new_id, old_id, outcome) "
        "VALUES ('oc_1', '', 'review', ?, ?, 'kept')",
        (DECISION, RULE),
    )
    db.execute(
        "INSERT INTO registry_pair_comparisons (access_key, first_id, first_revision, second_id, "
        "second_revision, subject_id, verdict, reason, model, compared_at) "
        "VALUES ('k', ?, 'r1', ?, 'r2', ?, 'compatible', 'fine', 'model-x', 1000)",
        (DECISION, RULE, DECISION),
    )
    db.execute(
        "INSERT INTO registry_learned_rule_weights (object_id, weight) VALUES (?, 0.5)", (RULE,)
    )
    db.execute(
        "INSERT INTO registry_comments (id, source_system, source_id, parent_source_id, author, body) "
        "VALUES ('cmt_1', 'linear', 'c-1', 'lin-1', 'Sam', 'Looks right')"
    )
    # A lifecycle event keeps the id it was written under.
    labels = json.dumps({"event": "approved", "object_id": RULE, "actor": "human:pat"})
    db.execute(
        "INSERT INTO registry_source_revisions (evidence_id, source_system, source_type, "
        "source_id, source_labels, content_sha256, observation_sha256, corpus_id, "
        "policy_version) VALUES ('ev_life', 'registry', 'registry_lifecycle_event', ?, ?, ?, ?, '', '')",
        (f"{RULE}:approved", labels, "c" * 64, "o" * 64),
    )
    return reg


def _ids(db: RegistryDB, table: str) -> set[str]:
    return {r[0] for r in db.execute(f"SELECT id FROM {table}")}


def _counts(db: RegistryDB) -> dict[str, int]:
    names = _NEW_TABLES + ("registry_relationships", "registry_relationship_evidence")
    return {name: db.execute(f"SELECT COUNT(*) FROM {name}")[0][0] for name in names}


@pytest.fixture
def migrated(tmp_path):
    reg = _old_registry(tmp_path)
    assert migrations.migrate(reg.db) == [16]
    set_registry(reg)
    yield reg
    set_registry(None)


def test_every_record_moves_to_the_table_of_its_kind(migrated):
    db = migrated.db
    assert _ids(db, "registry_decisions") == {
        "dec_00000000000d",
        "dec_0000000000a1",
        "dec_0000000000c1",
        "dec_0000000000b1",
    }
    assert _ids(db, "registry_concepts") == {"cpt_0000000000c2"}
    assert _ids(db, "registry_evidence") == {"evd_0000000000e1"}
    assert _ids(db, "registry_documents") == {"doc_0000000000f1"}
    assert _ids(db, "registry_work") == {"abc-7", "xyz-12"}
    # The fields that matter survive the move.
    rule = migrated.get("dec_0000000000a1")
    assert (rule["kind"], rule["title"], rule["scope"], rule["authority_tier"]) == (
        "decision",
        "Never log tokens",
        "org",
        "explicit_human",
    )
    evidence = migrated.get("evd_0000000000e1")
    assert (evidence["method"], evidence["result"]) == ("pytest", "pass")
    # The old table is left in place, frozen.
    assert db.execute("SELECT COUNT(*) FROM registry_objects")[0][0] == 11


def test_two_copies_of_a_ticket_become_one_work_item_and_linear_wins(migrated):
    db = migrated.db
    work = migrated.get("abc-7")
    assert (work["title"], work["source_system"], work["ticket"]) == (
        "Faster exports (Linear)",
        "linear",
        "ABC-7",
    )
    reasons = dict(
        db.execute("SELECT old_id, reason FROM registry_id_aliases WHERE new_id = 'abc-7'")
    )
    assert reasons == {WORK_LINEAR: "split", WORK_COPY: "merged_duplicate"}
    # Every link either copy had is kept, once.
    links = db.execute(
        "SELECT id, target_id, type FROM registry_relationships WHERE source_id = 'abc-7' ORDER BY id"
    )
    assert {(t, k) for _, t, k in links} == {
        ("dec_00000000000d", "records"),
        ("dec_0000000000b1", "records"),
        ("doc_0000000000f1", "relates"),
    }
    kept = next(rid for rid, t, k in links if t == "dec_00000000000d")
    evidence = db.execute(
        "SELECT source_object_id, target_object_id FROM registry_relationship_evidence "
        "WHERE relationship_id = ?",
        (kept,),
    )
    assert sorted(evidence) == [("abc-7", "dec_00000000000d")] * 2
    # The link between the two copies would point at itself: it is gone.
    assert not db.execute("SELECT 1 FROM registry_relationships WHERE source_id = target_id")


def test_work_with_no_ticket_stays_where_it_is_and_is_listed(migrated):
    db = migrated.db
    left = split.unmoved(db)
    assert [(w["id"], w["title"], w["links"]) for w in left] == [
        (WORK_NO_TICKET, "Tidy the docs", 1)
    ]
    # Its link is not lost: it still names the old id.
    assert db.execute(
        "SELECT source_id FROM registry_relationships WHERE target_id = ?", (WORK_NO_TICKET,)
    ) == [("xyz-12",)]
    with pytest.raises(NotFound):
        migrated.get(WORK_NO_TICKET)


def test_everything_that_named_a_record_names_its_new_id(migrated):
    db = migrated.db
    assert db.execute("SELECT object_id FROM registry_anchors") == [("dec_00000000000d",)]
    assert db.execute("SELECT object_id FROM registry_anchor_evidence") == [("dec_00000000000d",)]
    assert db.execute("SELECT object_id FROM registry_conflict_answers") == [("dec_0000000000a1",)]
    assert db.execute("SELECT object_id, candidate_id FROM registry_conflict_prompts") == [
        ("dec_00000000000d", "dec_0000000000a1")
    ]
    assert db.execute("SELECT object_id FROM registry_decision_evidence") == [("dec_0000000000c1",)]
    assert db.execute("SELECT object_id FROM registry_decision_versions") == [("dec_0000000000a1",)]
    assert db.execute("SELECT new_id, old_id FROM registry_owner_corrections") == [
        ("dec_00000000000d", "dec_0000000000a1")
    ]
    assert db.execute("SELECT first_id, second_id, subject_id FROM registry_pair_comparisons") == [
        ("dec_00000000000d", "dec_0000000000a1", "dec_00000000000d")
    ]
    assert db.execute("SELECT object_id FROM registry_learned_rule_weights") == [
        ("dec_0000000000a1",)
    ]
    assert db.execute(
        "SELECT source_id, target_id, type FROM registry_relationships WHERE id IN ('rel_4', 'rel_8')"
        " ORDER BY id"
    ) == [
        ("dec_00000000000d", "dec_0000000000a1", "derived_from"),
        ("evd_0000000000e1", "dec_0000000000c1", "verifies"),
    ]
    assert not db.execute("SELECT 1 FROM registry_relationships WHERE type = 'addresses'")
    # A Linear comment is attached to its work by id.
    assert db.execute("SELECT parent_id FROM registry_comments") == [("abc-7",)]
    # Lifecycle events are history: they keep the id they were written under,
    # and the record still finds them.
    assert db.execute(
        "SELECT source_id FROM registry_source_revisions WHERE evidence_id = 'ev_life'"
    ) == [(f"{RULE}:approved",)]
    assert RULE in migrated.earlier_ids("dec_0000000000a1")


def test_running_the_split_again_changes_nothing(migrated):
    db = migrated.db
    before = _counts(db)
    relationships = db.execute("SELECT * FROM registry_relationships ORDER BY id")
    assert migrations.migrate(db) == []
    counts = split.run(db, now=3000.0)
    assert not any(counts["copied"].values())
    assert counts["refreshed"] == 0
    assert _counts(db) == before
    assert db.execute("SELECT * FROM registry_relationships ORDER BY id") == relationships


def test_an_interrupted_split_finishes_on_the_next_run(migrated):
    """MySQL commits each schema statement, so a crash can leave the copy half done."""
    db = migrated.db
    done = _counts(db)
    db.execute(
        "DELETE FROM registry_decisions WHERE id IN ('dec_0000000000a1', 'dec_0000000000c1')"
    )
    db.execute("UPDATE registry_anchors SET object_id = ?", (DECISION,))
    db.execute("UPDATE registry_relationships SET target_id = ? WHERE id = 'rel_8'", (CONSTRAINT,))
    split.run(db, now=3000.0)
    assert _counts(db) == done
    assert db.execute("SELECT object_id FROM registry_anchors") == [("dec_00000000000d",)]
    assert db.execute("SELECT target_id FROM registry_relationships WHERE id = 'rel_8'") == [
        ("dec_0000000000c1",)
    ]


def test_rows_an_older_instance_writes_during_the_deploy_are_caught_up(migrated):
    db = migrated.db
    # An older instance, still serving, edits one record and adds another.
    db.execute(
        "UPDATE registry_objects SET title = 'Retry uploads five times', updated_at = 2500 WHERE id = ?",
        (DECISION,),
    )
    _legacy(db, "reg_00000000000e", "constraint", title="Keep five backups", created_at=2500.0)
    _link(db, "rel_9", "reg_00000000000e", DECISION, "derived_from")

    counts = split.run_locked(db, now=3000.0)

    assert counts["refreshed"] == 1
    assert migrated.get(DECISION)["title"] == "Retry uploads five times"
    assert migrated.get("reg_00000000000e")["id"] == "dec_00000000000e"
    assert db.execute(
        "SELECT source_id, target_id FROM registry_relationships WHERE id = 'rel_9'"
    ) == [("dec_00000000000e", "dec_00000000000d")]
    # After the catch-up window the jobs stop reading the old table. The window
    # runs from the split's first pass: a takeover that demotes aliases later
    # does not move it.
    started = split.split_started(db)
    assert started > 0
    db.execute("UPDATE registry_id_aliases SET reason = 'merged_duplicate' WHERE reason = 'split'")
    assert split.split_started(db) == started
    assert split.run_locked(db, now=started + split.CATCH_UP_SECONDS + 1) == {}


def test_old_ids_and_ticket_case_resolve_to_the_current_record(migrated):
    for old, new in [
        (DECISION, "dec_00000000000d"),
        (RULE, "dec_0000000000a1"),
        (REQUIREMENT, "dec_0000000000b1"),
        (CONCEPT, "cpt_0000000000c2"),
        (EVIDENCE, "evd_0000000000e1"),
        (DOCUMENT, "doc_0000000000f1"),
        (WORK_LINEAR, "abc-7"),
        (WORK_COPY, "abc-7"),
        ("ABC-7", "abc-7"),
    ]:
        assert migrated.get(old)["id"] == new, old


def _client():
    from fastapi import FastAPI, Request
    from fastapi.testclient import TestClient

    from mira.registry import install

    app = FastAPI()

    @app.middleware("http")
    async def user(request: Request, call_next):
        request.state.user = type("U", (), {"username": "person", "is_admin": True})()
        return await call_next(request)

    install(app)
    return TestClient(app)


def test_old_ids_work_in_the_api(migrated):
    client = _client()
    detail = client.get(f"/api/registry/objects/{RULE}")
    assert detail.status_code == 200
    assert (detail.json()["id"], detail.json()["kind"]) == ("dec_0000000000a1", "decision")
    # An old link to work opens the ticket's work.
    work = client.get(f"/api/registry/work/{WORK_OTHER}")
    assert work.status_code == 200, work.text
    assert work.json()["work"]["id"] == "xyz-12"
    # Imported work stays hidden from a reader without corpus access, old id or not.
    assert client.get(f"/api/registry/work/{WORK_COPY}").status_code == 404
    assert client.get(f"/api/registry/objects/{DECISION}/chain").status_code == 200
    assert client.get(f"/api/registry/objects/{DECISION}/history").status_code == 200
    assert client.get("/api/registry/objects/reg_ffffffffffff").status_code == 404
    # A filter on a retired kind still reads decisions.
    page = client.get("/api/registry/objects", params={"kind": "rule"}).json()
    assert page and {o["kind"] for o in page} == {"decision"}


def test_old_ids_and_retired_names_work_in_mcp_calls(migrated):
    from mira.registry.mcp import call_tool

    def call(name: str, args: dict) -> Any:
        return asyncio.run(call_tool(name, args, HUMAN))

    chain = call("get_decision_chain", {"id": DECISION})
    assert "dec_00000000000d" in json.dumps(chain)
    # "addresses" is now "records"; old ids name both ends.
    link = call("link_work", {"work_id": WORK_OTHER, "target_id": RULE, "type": "addresses"})
    assert (link["source_id"], link["target_id"], link["type"]) == (
        "xyz-12",
        "dec_0000000000a1",
        "records",
    )
    # Evidence for a former requirement, named the old way.
    evidence = call(
        "put_evidence",
        {
            "requirement_ids": [REQUIREMENT],
            "method": "pytest",
            "result": "pass",
            "tested_revision": "b" * 40,
            "ticket": "ABC-7",
        },
    )
    assert evidence["id"].startswith("evd_")
    # A search for work the old way still finds work.
    found = call("search_decisions", {"query": "Upload retries", "kind": "work"})
    assert "xyz-12" in json.dumps(found)


def test_a_ticket_that_moves_team_keeps_its_old_key(tmp_path):
    reg = Registry(RegistryDB(path=str(tmp_path / "r.db")), judge=None, clock=lambda: 2000.0)
    item = {
        "source_id": "lin-9",
        "source_version": 1,
        "kind": "work",
        "ticket": "ABC-9",
        "title": "Move",
    }
    reg.import_items("linear", [item], HUMAN)
    assert reg.get("abc-9")["title"] == "Move"
    comment = {"source_id": "c-9", "parent_source_id": "lin-9", "author": "Sam", "body": "ok"}
    reg.import_comments("linear", [comment])

    reg.import_items("linear", [{**item, "source_version": 2, "ticket": "NEW-3"}], HUMAN)

    assert reg.get("abc-9")["id"] == "new-3"
    assert reg.db.execute("SELECT id FROM registry_work") == [("new-3",)]
    assert reg.db.execute("SELECT parent_id FROM registry_comments") == [("new-3",)]
    assert reg.db.execute("SELECT reason FROM registry_id_aliases WHERE old_id = 'abc-9'") == [
        ("ticket_moved",)
    ]


def _split_at(db: RegistryDB) -> float:
    return split.split_started(db)


def test_the_registry_jobs_run_the_catch_up(migrated):
    from mira.registry import _split_catch_up

    _legacy(migrated.db, "reg_00000000000e", "decision", title="Late", created_at=2500.0)
    asyncio.run(asyncio.to_thread(_split_catch_up, migrated))
    assert migrated.get("reg_00000000000e")["id"] == "dec_00000000000e"


def test_an_older_instance_edit_takes_the_row_whole_when_only_it_changed(migrated):
    db = migrated.db
    later = _split_at(db) + 100
    db.execute(
        "UPDATE registry_objects SET title = 'Retry twice', status = 'retired', updated_at = ? "
        "WHERE id = ?",
        (later, DECISION),
    )
    split.run_locked(db, now=later)
    got = migrated.get(DECISION)
    assert (got["title"], got["status"]) == ("Retry twice", "retired")


def test_an_older_instance_edit_keeps_what_the_new_release_decided(migrated):
    """Both releases changed the record during the deploy: the newer one's approval stands."""
    db = migrated.db
    split_at = _split_at(db)
    db.execute(
        "UPDATE registry_decisions SET status = 'retired', status_reason = 'replaced', "
        "authority_tier = 'explicit_human', updated_at = ? WHERE id = 'dec_00000000000d'",
        (split_at + 50,),
    )
    db.execute(
        "UPDATE registry_objects SET title = 'Retry twice', status = 'recorded', "
        "authority_tier = 'inference', updated_at = ? WHERE id = ?",
        (split_at + 100, DECISION),
    )
    assert split.run_locked(db, now=split_at + 200)["refreshed"] == 1
    got = migrated.get(DECISION)
    assert (got["title"], got["status"], got["status_reason"], got["authority_tier"]) == (
        "Retry twice",
        "retired",
        "replaced",
        "explicit_human",
    )


def test_a_late_linear_copy_takes_over_hand_made_work_for_its_ticket(migrated):
    db = migrated.db
    _legacy(
        db,
        "reg_000000000105",
        "work",
        title="Upload retries (Linear)",
        ticket="XYZ-12",
        source_system="linear",
        source_id="lin-12",
        created_at=2500.0,
    )
    counts = split.run_locked(db, now=_split_at(db) + 100)
    assert counts["merged_duplicates"] == 1  # the hand-made work it displaced
    work = migrated.get("xyz-12")
    assert (work["title"], work["source_system"], work["source_id"]) == (
        "Upload retries (Linear)",
        "linear",
        "lin-12",
    )
    assert migrated.get("reg_000000000105")["id"] == "xyz-12"
    assert migrated.get(WORK_OTHER)["id"] == "xyz-12"
    reasons = dict(
        db.execute("SELECT old_id, reason FROM registry_id_aliases WHERE new_id = 'xyz-12'")
    )
    assert reasons == {WORK_OTHER: "merged_duplicate", "reg_000000000105": "split"}
    # A later edit to the displaced row is not copied over the winner; one to the winner is.
    later = _split_at(db) + 200
    db.execute(
        "UPDATE registry_objects SET title = 'Stale', updated_at = ? WHERE id = ?",
        (later, WORK_OTHER),
    )
    split.run_locked(db, now=later)
    assert migrated.get("xyz-12")["title"] == "Upload retries (Linear)"
    db.execute(
        "UPDATE registry_objects SET title = 'Upload retries v2', updated_at = ? WHERE id = 'reg_000000000105'",
        (later + 1,),
    )
    split.run_locked(db, now=later + 1)
    assert migrated.get("xyz-12")["title"] == "Upload retries v2"
    # Its links are where they were.
    assert db.execute("SELECT source_id FROM registry_relationships WHERE id = 'rel_6'") == [
        ("xyz-12",)
    ]


def test_catch_up_runs_after_a_split_that_found_nothing(tmp_path):
    """An empty old table leaves no alias to time the window by; the window starts at the first catch-up."""
    reg = Registry(RegistryDB(path=str(tmp_path / "r.db")), judge=None, clock=lambda: 2000.0)
    db = reg.db
    _undo_016(db)
    assert migrations.migrate(db) == [16]
    assert split.split_started(db) == 0.0

    _legacy(db, "reg_00000000000e", "decision", title="Written by an older instance")
    assert split.run_locked(db, now=5000.0)["copied"]["decision"] == 1
    assert reg.get("reg_00000000000e")["id"] == "dec_00000000000e"
    assert split.split_started(db) == 5000.0
    assert split.run_locked(db, now=5000.0 + split.CATCH_UP_SECONDS + 1) == {}


def test_a_failed_first_catch_up_does_not_start_the_window(tmp_path, monkeypatch):
    reg = Registry(RegistryDB(path=str(tmp_path / "r.db")), judge=None, clock=lambda: 2000.0)
    db = reg.db
    _undo_016(db)
    migrations.migrate(db)

    def fail(*args: Any, **kwargs: Any) -> dict:
        raise RuntimeError("database went away")

    monkeypatch.setattr(split, "run", fail)
    with pytest.raises(RuntimeError):
        split.run_locked(db, now=5000.0)
    assert split.split_started(db) == 0.0
