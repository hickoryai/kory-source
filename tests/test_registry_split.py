"""Migration 016: every record moves from ``registry_objects`` to its own table.

The data is shaped like a registry an older release left behind: records of
every kind named by ``reg_`` ids, the links, anchors, evidence, comments,
corrections and comparisons that name them, two copies of one ticket's work,
and work with no ticket. Old ids keep resolving through the API and MCP.
"""

from __future__ import annotations

import asyncio
import json
import threading
from typing import Any
from unittest.mock import AsyncMock

import pytest

from mira.registry import Actor, NotFound, migrations, set_registry, split
from mira.registry.db import RegistryDB
from mira.registry.service import Registry
from tests import registry_policy as rp
from tests.server_db import SERVERS, fresh_database

HUMAN = Actor("human", "pat")

_NEW_TABLES = (
    "registry_decisions",
    "registry_work",
    "registry_concepts",
    "registry_evidence",
    "registry_documents",
    "registry_id_aliases",
    "registry_split_state",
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
    for table in (
        "registry_objects",
        "registry_anchors",
        "registry_source_revisions",
        "registry_agent_sessions",
    ):
        db.execute(f"ALTER TABLE {table} DROP COLUMN repo_platform")
    for column in ("workstation_id", "launch_request", "listed_only", "moved_to", "roadmap_item"):
        db.execute(f"ALTER TABLE registry_agent_sessions DROP COLUMN {column}")

    db.execute("ALTER TABLE map_work_links DROP COLUMN on_behalf_of")
    db.execute("ALTER TABLE map_raci DROP COLUMN letters")
    db.execute("ALTER TABLE registry_jev_calls DROP COLUMN after_first_ms")
    for column in ("started_at", "released_by", "release_count", "retry_at"):
        db.execute(f"ALTER TABLE registry_ticket_assignments DROP COLUMN {column}")
    db.execute("ALTER TABLE registry_workstation_pools DROP COLUMN ahead_read_at")
    db.execute("ALTER TABLE registry_conflict_rechecks DROP COLUMN jev_candidates")
    db.execute("ALTER TABLE roadmap_items DROP COLUMN file_proposed")
    db.execute("ALTER TABLE roadmap_work_links DROP COLUMN linked_at")
    for column in ("brands_json",):
        db.execute(f"ALTER TABLE roadmap_roadmaps DROP COLUMN {column}")
    for column in ("week_on", "uses", "sender", "sender_owner"):
        db.execute(f"ALTER TABLE roadmap_proofs DROP COLUMN {column}")
    for column in ("measured_at", "sender", "sender_owner"):
        db.execute(f"ALTER TABLE roadmap_measure_values DROP COLUMN {column}")
    for column in ("proof_brands", "proof_uses"):
        db.execute(f"ALTER TABLE roadmap_briefs DROP COLUMN {column}")
    for column in ("file_proposed", "decided_question", "decided_result"):
        db.execute(f"ALTER TABLE roadmap_milestones DROP COLUMN {column}")
    for column in ("note", "system_approved_by", "system_approved_at"):
        db.execute(f"ALTER TABLE roadmap_briefs DROP COLUMN {column}")
    db.execute("ALTER TABLE roadmap_initiatives DROP COLUMN file_measure_json")
    db.execute("ALTER TABLE roadmap_user_tests DROP COLUMN recorded_by")
    db.execute("ALTER TABLE registry_workstation_recovery_bindings DROP COLUMN machine_owner")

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
    _undo_016(reg.db)
    _fill_legacy(reg.db)
    return reg


def _fill_legacy(db: RegistryDB) -> None:
    """Records and everything naming them, as releases before 016 stored them."""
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
    # More comparisons, so a page holds several whose key columns all change.
    for n, (first, second) in enumerate(
        [(RULE, CONSTRAINT), (CONSTRAINT, REQUIREMENT), (REQUIREMENT, DECISION), (CONCEPT, RULE)]
    ):
        db.execute(
            "INSERT INTO registry_pair_comparisons (access_key, first_id, first_revision, "
            "second_id, second_revision, subject_id, verdict, reason, model, compared_at) "
            "VALUES ('k', ?, ?, ?, 'r2', ?, 'compatible', 'fine', 'model-x', 1000)",
            (first, f"r{n + 2}", second, second),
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


def _old_ids_left(db: RegistryDB) -> list[tuple[str, str, str]]:
    """Every reference column value that is still an old id with a new one."""
    out = []
    for name, column, _ in split.REFERENCES:
        out += [
            (name, column, value)
            for (value,) in db.execute(
                f"SELECT {column} FROM {name} WHERE {column} IN "
                "(SELECT old_id FROM registry_id_aliases)"
            )
        ]
    return out


def _ids(db: RegistryDB, table: str) -> set[str]:
    return {r[0] for r in db.execute(f"SELECT id FROM {table}")}


def _counts(db: RegistryDB) -> dict[str, int]:
    names = _NEW_TABLES[:-1] + ("registry_relationships", "registry_relationship_evidence")
    return {name: db.execute(f"SELECT COUNT(*) FROM {name}")[0][0] for name in names}


SPLIT_AT = 2000.0


@pytest.fixture
def migrated(tmp_path):
    reg = _old_registry(tmp_path)
    # Startup creates the tables only; the jobs then copy in batches.
    assert migrations.migrate(reg.db) == [
        m.version for m in migrations.available() if m.version >= 16
    ]
    assert not _ids(reg.db, "registry_decisions")
    split.run(reg.db, now=SPLIT_AT, batch=3)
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
    assert db.execute(
        "SELECT first_id, second_id, subject_id FROM registry_pair_comparisons "
        "WHERE first_revision = 'r1'"
    ) == [("dec_00000000000d", "dec_0000000000a1", "dec_00000000000d")]
    # Every column of every comparison moved, though two are in its key.
    assert _old_ids_left(db) == []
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
    # Nothing left to copy (the work with no ticket is passed over again), and
    # no new id to rewrite references to.
    assert counts["finish"] == {"folded": 0}
    # A comment whose parent is not here is looked at again, and stays waiting.
    assert counts.get("comments", {"comments": 0}) == {"comments": 0}
    assert {k: v for k, v in counts.items() if k not in ("finish", "comments")} == {
        "records": {
            "aliased": 0,
            "copied": 0,
            "merged_duplicates": 0,
            "no_ticket": 1,
            "references": 0,
            "unknown_kind": 0,
        }
    }
    assert _counts(db) == before
    assert db.execute("SELECT * FROM registry_relationships ORDER BY id") == relationships


def _snapshot(db: RegistryDB) -> dict[str, list]:
    names = (*_NEW_TABLES[:-1], *sorted({t for t, _, _ in split.REFERENCES}))
    return {name: sorted(map(tuple, db.execute(f"SELECT * FROM {name}"))) for name in names}


@pytest.mark.parametrize("fraction", [0.05, 0.3, 0.6, 0.95])
def test_a_split_stopped_anywhere_finishes_the_same_on_the_next_run(tmp_path, fraction):
    """Each batch commits on its own; a pass cut short resumes where it stopped."""
    (tmp_path / "whole").mkdir()
    (tmp_path / "cut").mkdir()
    whole = _old_registry(tmp_path / "whole")
    migrations.migrate(whole.db)
    batches = len(list(split.run_batches(whole.db, now=SPLIT_AT, batch=2)))
    stop_after = max(1, int(batches * fraction))
    assert stop_after < batches

    cut = _old_registry(tmp_path / "cut")
    migrations.migrate(cut.db)
    for done, _ in enumerate(split.run_batches(cut.db, now=SPLIT_AT, batch=2), start=1):
        if done == stop_after:
            break
    assert split.split_started(cut.db) == 0.0
    split.run(cut.db, now=SPLIT_AT, batch=2)

    assert _snapshot(cut.db) == _snapshot(whole.db)
    assert _old_ids_left(cut.db) == []
    assert split.split_started(cut.db) == pytest.approx(SPLIT_AT, abs=60)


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

    assert counts["refresh"]["refreshed"] == 1
    assert migrated.get(DECISION)["title"] == "Retry uploads five times"
    assert migrated.get("reg_00000000000e")["id"] == "dec_00000000000e"
    assert db.execute(
        "SELECT source_id, target_id FROM registry_relationships WHERE id = 'rel_9'"
    ) == [("dec_00000000000e", "dec_00000000000d")]
    # The window runs from the first complete pass; later passes do not move it.
    assert split.split_started(db) == pytest.approx(SPLIT_AT, abs=60)
    assert split.run_locked(db, now=SPLIT_AT + split.CATCH_UP_SECONDS + 1) == {}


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
    assert split.run_locked(db, now=split_at + 200)["refresh"]["refreshed"] == 1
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
    assert counts["records"]["merged_duplicates"] == 1  # the hand-made work it displaced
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


def test_rows_written_after_an_empty_split_are_still_caught_up(tmp_path):
    """A pass over an empty old table completes at once; the window runs from it."""
    reg = Registry(RegistryDB(path=str(tmp_path / "r.db")), judge=None, clock=lambda: 2000.0)
    db = reg.db
    _undo_016(db)
    assert migrations.migrate(db) == [m.version for m in migrations.available() if m.version >= 16]
    assert split.split_started(db) == 0.0
    split.run_locked(db, now=4000.0)
    assert split.split_started(db) == pytest.approx(4000.0, abs=60)

    _legacy(db, "reg_00000000000e", "decision", title="Written by an older instance")
    assert split.run_locked(db, now=5000.0)["records"]["copied"] == 1
    assert reg.get("reg_00000000000e")["id"] == "dec_00000000000e"
    assert split.split_started(db) == pytest.approx(4000.0, abs=60)
    assert split.run_locked(db, now=4000.0 + split.CATCH_UP_SECONDS + 1) == {}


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


# ── before and during the copy ───────────────────────────────────────────


@pytest.fixture
def waiting(tmp_path):
    """A registry right after startup: the tables exist, nothing is copied yet."""
    reg = _old_registry(tmp_path)
    assert migrations.migrate(reg.db) == [
        m.version for m in migrations.available() if m.version >= 16
    ]
    set_registry(reg)
    yield reg
    set_registry(None)


def test_startup_creates_the_tables_and_copies_nothing(waiting):
    db = waiting.db
    for name in _NEW_TABLES:
        assert db.execute(f"SELECT COUNT(*) FROM {name}")[0][0] == 0, name
    assert db.execute("SELECT COUNT(*) FROM registry_objects")[0][0] == 11


async def test_mcp_answers_before_the_startup_split_finishes(waiting, monkeypatch):
    from httpx import ASGITransport, AsyncClient

    from mira.platforms.server import create_app
    from mira.registry import _split_after_startup
    from mira.registry.auth import mint_token
    from mira.security import poller

    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    finished = asyncio.Event()
    release = threading.Event()
    run_locked = split.run_locked

    def pause_split(*args, **kwargs):
        loop.call_soon_threadsafe(started.set)
        assert release.wait(10), "test did not release the startup split"
        return run_locked(*args, **kwargs)

    async def track_split(registry):
        try:
            await _split_after_startup(registry)
        finally:
            finished.set()

    monkeypatch.setattr(split, "run_locked", pause_split)
    monkeypatch.setattr("mira.registry._split_after_startup", track_split)
    monkeypatch.setattr(poller, "run_forever", AsyncMock())
    key = "test-secret-of-adequate-length-123"
    monkeypatch.setenv("REGISTRY_JWT_SECRET", key)
    token = mint_token("agent", "assistant", model="test-model", ttl=60, key=key)
    app = create_app()
    async with app.router.lifespan_context(app):
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as http:
                reply = await asyncio.wait_for(
                    http.post(
                        "/mcp",
                        headers={"Authorization": f"Bearer {token}"},
                        json={
                            "jsonrpc": "2.0",
                            "id": 1,
                            "method": "tools/call",
                            "params": {"name": "conflict_prompt_counts", "arguments": {}},
                        },
                    ),
                    timeout=5,
                )
            assert reply.status_code == 200
            assert reply.json()["result"]["isError"] is False
            assert not finished.is_set()
        finally:
            release.set()
            await asyncio.wait_for(finished.wait(), timeout=5)
    assert split.split_started(waiting.db)


def test_a_record_read_by_id_before_the_copy_is_moved_then(waiting):
    db = waiting.db
    for asked, current in [
        (RULE, "dec_0000000000a1"),
        ("dec_00000000000d", "dec_00000000000d"),
        ("ABC-7", "abc-7"),
        (WORK_COPY, "abc-7"),
    ]:
        assert waiting.get(asked)["id"] == current, asked
    # Linear's copy won, as it would in the batched copy.
    assert waiting.get("abc-7")["source_system"] == "linear"
    assert _ids(db, "registry_decisions") == {"dec_0000000000a1", "dec_00000000000d"}
    # Its links in indexed tables moved with it.
    assert db.execute(
        "SELECT source_id, target_id FROM registry_relationships WHERE id = 'rel_4'"
    ) == [("dec_00000000000d", "dec_0000000000a1")]
    with pytest.raises(NotFound):
        waiting.get("dec_ffffffffffff")


def test_a_write_before_the_copy_lands_and_the_copy_keeps_it(waiting):
    waiting.retire(CONSTRAINT, HUMAN, reason="replaced", access=rp.page_admin())
    split.run(waiting.db, now=SPLIT_AT)
    got = waiting.get("dec_0000000000c1")
    assert (got["status"], got["status_reason"]) == ("retired", "replaced")
    assert waiting.db.execute(
        "SELECT COUNT(*) FROM registry_decisions WHERE id = 'dec_0000000000c1'"
    ) == [(1,)]


def test_a_read_only_connection_reads_a_waiting_record_from_the_old_table(waiting, tmp_path):
    reader = Registry(RegistryDB(path=str(tmp_path / "r.db"), read_only=True), judge=None)
    got = reader.get(RULE)
    assert (got["id"], got["kind"], got["title"]) == (
        "dec_0000000000a1",
        "decision",
        "Never log tokens",
    )
    assert reader.get("abc-7")["title"] == "Faster exports (Linear)"
    # Nothing was written.
    assert not _ids(waiting.db, "registry_decisions")


def test_an_import_before_the_copy_updates_the_waiting_record(waiting):
    item = {
        "source_id": "doc-1",
        "source_version": 5,
        "kind": "document",
        "title": "Export spec v2",
    }
    waiting.import_items("linear", [item], HUMAN)
    split.run(waiting.db, now=SPLIT_AT)
    assert waiting.db.execute("SELECT id, title FROM registry_documents") == [
        ("doc_0000000000f1", "Export spec v2")
    ]


def test_a_source_item_already_in_its_table_is_not_copied_twice(waiting):
    """If the newer release holds the item under another id, the old row joins it."""
    db = waiting.db
    db.execute(
        "INSERT INTO registry_documents (id, title, source_system, source_id) "
        "VALUES ('doc_aaaaaaaaaaaa', 'Export spec (new)', 'linear', 'doc-1')"
    )
    split.run(db, now=SPLIT_AT)
    assert _ids(db, "registry_documents") == {"doc_aaaaaaaaaaaa"}
    assert waiting.get(DOCUMENT)["id"] == "doc_aaaaaaaaaaaa"
    assert db.execute("SELECT target_id FROM registry_relationships WHERE id = 'rel_5'") == [
        ("doc_aaaaaaaaaaaa",)
    ]


@pytest.mark.parametrize("server", SERVERS)
def test_the_batched_copy_on_a_database_server(server):
    """Keyset pages over composite keys, the copy lock and moves on demand, on a server."""
    with fresh_database(server) as url:
        db = RegistryDB(url=url)
        try:
            reg = Registry(db, judge=None, clock=lambda: SPLIT_AT)
            # The tables exist and are empty; an older instance writes the old table.
            _fill_legacy(db)
            assert reg.get(RULE)["id"] == "dec_0000000000a1"
            assert reg.get("ABC-7")["source_system"] == "linear"

            counts = split.run_locked(db, now=SPLIT_AT)
            assert counts["records"]["no_ticket"] == 1
            assert _ids(db, "registry_decisions") == {
                "dec_00000000000d",
                "dec_0000000000a1",
                "dec_0000000000c1",
                "dec_0000000000b1",
            }
            assert _ids(db, "registry_work") == {"abc-7", "xyz-12"}
            assert db.execute("SELECT object_id FROM registry_anchors") == [("dec_00000000000d",)]
            assert db.execute(
                "SELECT first_id, second_id, subject_id FROM registry_pair_comparisons "
                "WHERE first_revision = 'r1'"
            ) == [("dec_00000000000d", "dec_0000000000a1", "dec_00000000000d")]
            assert _old_ids_left(db) == []
            assert db.execute("SELECT parent_id FROM registry_comments") == [("abc-7",)]
            assert not db.execute("SELECT 1 FROM registry_relationships WHERE type = 'addresses'")
            assert not db.execute(
                "SELECT 1 FROM registry_relationships WHERE source_id = target_id"
            )
            assert split.split_started(db) == pytest.approx(SPLIT_AT, abs=60)
            before = _counts(db)
            assert "refresh" not in split.run_locked(db, now=SPLIT_AT + 1)
            assert _counts(db) == before
        finally:
            db.close()


def test_the_registry_jobs_do_not_wait_on_the_copy(waiting, monkeypatch):
    """Startup work goes on while the first copy is still running."""
    import threading

    import mira.registry as registry_module

    release = threading.Event()
    copying = threading.Event()
    settled: list[bool] = []

    def slow_copy(registry: Any) -> None:
        copying.set()
        release.wait(10)

    monkeypatch.setattr(registry_module, "get_registry", lambda: waiting)
    monkeypatch.setattr(registry_module, "_split_catch_up", slow_copy)
    monkeypatch.setattr(registry_module, "_settle_approved_tiers", lambda r: settled.append(True))

    async def startup() -> None:
        jobs = asyncio.create_task(registry_module.run_jobs(initial_delay=3600))
        for _ in range(200):
            if copying.is_set() and settled:
                break
            await asyncio.sleep(0.01)
        done = copying.is_set() and bool(settled)
        release.set()
        jobs.cancel()
        assert done

    try:
        asyncio.run(startup())
    finally:
        release.set()


def test_a_reference_written_late_to_a_moved_record_is_rewritten(migrated):
    """An older instance links two records that had already moved: no alias is new."""
    db = migrated.db
    aliases = db.execute("SELECT COUNT(*) FROM registry_id_aliases")
    _link(db, "rel_late", CONSTRAINT, RULE, "derived_from")
    db.execute(
        "INSERT INTO registry_anchors (object_id, repo, path, qualified_name, created_at) "
        "VALUES (?, 'example/widget', 'src/late.py', 'late', 1000)",
        (RULE,),
    )
    split.run_locked(db, now=SPLIT_AT + 10)
    assert db.execute("SELECT COUNT(*) FROM registry_id_aliases") == aliases
    assert db.execute(
        "SELECT source_id, target_id FROM registry_relationships WHERE id = 'rel_late'"
    ) == [("dec_0000000000c1", "dec_0000000000a1")]
    assert _old_ids_left(db) == []


def test_a_decision_made_while_a_refresh_waits_is_kept(migrated):
    """The refresh rereads the row in its own transaction and applies only if unchanged."""
    db = migrated.db
    db.execute(
        "UPDATE registry_objects SET title = 'Retry twice', updated_at = ? WHERE id = ?",
        (SPLIT_AT + 100, DECISION),
    )
    stale = split._stale_rows(db)
    assert ("decision", DECISION) in stale
    # The newer release retires it after the refresh looked, before it applied.
    db.execute(
        "UPDATE registry_decisions SET status = 'retired', updated_at = ? "
        "WHERE id = 'dec_00000000000d'",
        (SPLIT_AT + 150,),
    )
    with db.transaction():
        assert split._refresh_row(db, "decision", DECISION) == 0
    got = migrated.get(DECISION)
    assert (got["status"], got["title"]) == ("retired", "Retry uploads three times")


def test_a_read_only_view_answers_only_for_the_right_kind(waiting, tmp_path):
    reader = Registry(RegistryDB(path=str(tmp_path / "r.db"), read_only=True), judge=None)
    with pytest.raises(NotFound):
        reader.get("cpt_0000000000a1")  # reg_..a1 is a rule, so a decision
    # Of a ticket's two copies, the one that will win.
    assert reader.get(WORK_COPY)["title"] == "Faster exports (Linear)"


def test_a_read_finds_a_record_another_copy_moved_first(waiting, monkeypatch):
    def raced(db: Any, object_id: str, *, now: float) -> bool:
        split.run(db, now=SPLIT_AT)  # the background pass got there first
        return False

    monkeypatch.setattr(split, "move_one", raced)
    assert waiting.get(RULE)["id"] == "dec_0000000000a1"


def test_a_moved_ticket_takes_its_pair_keys_along(tmp_path):
    from mira.registry.authority import pair_key

    reg = Registry(RegistryDB(path=str(tmp_path / "r.db")), judge=None, clock=lambda: 2000.0)
    item = {
        "source_id": "lin-9",
        "source_version": 1,
        "kind": "work",
        "ticket": "ABC-9",
        "title": "Move",
    }
    reg.import_items("linear", [item], HUMAN)
    other = "dec_00000000abcd"
    key = pair_key("abc-9", other, "conflicts_with")
    reg.db.execute(
        "INSERT INTO registry_relationships (id, source_id, target_id, type, status, pair_key) "
        "VALUES ('rel_p', 'abc-9', ?, 'conflicts_with', 'active', ?)",
        (other, key),
    )
    reg.db.execute(
        "INSERT INTO registry_relationship_evidence (id, relationship_id, relation_type, status, "
        "source_object_id, target_object_id, pair_key, corpus_id) "
        "VALUES ('rev_p', 'rel_p', 'conflicts_with', 'active', 'abc-9', ?, ?, '')",
        (other, key),
    )
    reg.import_items("linear", [{**item, "source_version": 2, "ticket": "NEW-3"}], HUMAN)
    want = pair_key("new-3", other, "conflicts_with")
    assert reg.db.execute("SELECT source_id, pair_key FROM registry_relationships") == [
        ("new-3", want)
    ]
    assert reg.db.execute(
        "SELECT source_object_id, pair_key FROM registry_relationship_evidence"
    ) == [("new-3", want)]


def test_a_read_only_lookup_of_work_with_no_ticket_is_a_miss(waiting, tmp_path):
    reader = Registry(RegistryDB(path=str(tmp_path / "r.db"), read_only=True), judge=None)
    with pytest.raises(NotFound):
        reader.get(WORK_NO_TICKET)
    assert WORK_NO_TICKET in [row["id"] for row in split.unmoved(waiting.db)]


def test_a_link_from_merged_work_moves_whole_with_the_record_it_names(waiting):
    """One end was merged before the copy, the other is copied in a record batch."""
    db = waiting.db
    assert waiting.get(WORK_COPY)["id"] == "abc-7"  # WORK_COPY is now a merged alias
    _link(db, "rel_mix", WORK_COPY, CONSTRAINT, "derived_from")
    after_records = None
    for step, _, _ in split.run_batches(db, now=SPLIT_AT):
        if step != "records":
            break
        # Read after each record batch, before any reference pass has run.
        after_records = db.execute(
            "SELECT source_id, target_id FROM registry_relationships WHERE id = 'rel_mix'"
        )
    assert after_records == [("abc-7", "dec_0000000000c1")]


def test_a_rewrite_leaves_a_row_another_writer_changed_after_it_was_read(migrated, monkeypatch):
    """A ticket re-key commits between the rewrite's read and its write."""
    db = migrated.db
    _link(db, "rel_x", WORK_COPY, DECISION, "derived_from")
    looked_up = split._alias_map

    def then_rekeyed(db_: Any, values: Any) -> dict[str, str]:
        found = looked_up(db_, values)
        db_.execute(
            "UPDATE registry_relationship_evidence SET source_object_id = 'xyz-99' "
            "WHERE id = 'rev_rel_x'"
        )
        return found

    monkeypatch.setattr(split, "_alias_map", then_rekeyed)
    with db.transaction():
        done = split._by_row(db, "registry_relationship_evidence", "id = ?", ["rev_rel_x"])
    assert done == {"moved": 0, "folded": 0}
    assert db.execute(
        "SELECT source_object_id FROM registry_relationship_evidence WHERE id = 'rev_rel_x'"
    ) == [("xyz-99",)]


def test_late_comments_attach_one_committed_page_at_a_time(migrated, tmp_path):
    db = migrated.db
    for n in range(3):
        db.execute(
            "INSERT INTO registry_comments (id, source_system, source_id, parent_source_id, "
            "author, body) VALUES (?, 'linear', ?, 'lin-1', 'Sam', 'Late')",
            (f"cmt_late{n}", f"c-late{n}"),
        )
    other = RegistryDB(path=str(tmp_path / "r.db"))

    def attached() -> int:
        return other.execute(
            "SELECT COUNT(*) FROM registry_comments WHERE id LIKE 'cmt_late%' AND parent_id = 'abc-7'"
        )[0][0]

    seen = []
    for step, _, counts in split.run_batches(db, now=SPLIT_AT + 10, batch=1):
        if step == "comments":
            seen.append((counts["comments"], attached()))
    assert seen == [(1, 1), (1, 2), (1, 3)]


@pytest.mark.parametrize("server", SERVERS)
def test_a_rewrite_leaves_a_row_another_connection_changed_on_a_server(server, monkeypatch):
    """The re-key commits on a second connection between the rewrite's read and its write."""
    with fresh_database(server) as url:
        db, other = RegistryDB(url=url), RegistryDB(url=url)
        try:
            _fill_legacy(db)
            split.run_locked(db, now=SPLIT_AT)
            _link(db, "rel_x", WORK_COPY, DECISION, "derived_from")
            looked_up = split._alias_map

            def then_rekeyed(db_: Any, values: Any) -> dict[str, str]:
                found = looked_up(db_, values)
                other.execute(
                    "UPDATE registry_relationship_evidence SET source_object_id = 'xyz-99' "
                    "WHERE id = 'rev_rel_x'"
                )
                return found

            monkeypatch.setattr(split, "_alias_map", then_rekeyed)
            with db.transaction():
                done = split._by_row(db, "registry_relationship_evidence", "id = ?", ["rev_rel_x"])
            assert done == {"moved": 0, "folded": 0}
            assert db.execute(
                "SELECT source_object_id, target_object_id FROM registry_relationship_evidence "
                "WHERE id = 'rev_rel_x'"
            ) == [("xyz-99", DECISION)]
        finally:
            other.close()
            db.close()


@pytest.mark.parametrize("server", SERVERS)
def test_a_late_comment_holds_its_parent_lock_until_written(server, monkeypatch):
    """Another connection cannot lock the parent until the comment is written; a re-key after
    that rewrites the comment."""
    with fresh_database(server) as url:
        db, other = RegistryDB(url=url), RegistryDB(url=url)
        try:
            _fill_legacy(db)
            split.run_locked(db, now=SPLIT_AT)
            db.execute(
                "INSERT INTO registry_comments (id, source_system, source_id, parent_source_id, "
                "author, body) VALUES ('cmt_late', 'linear', 'c-late', 'lin-1', 'Sam', 'Late')"
            )
            write = db.execute_rowcount
            probes: list[str] = []

            def probe_then_attach(sql: str, params: Any = ()) -> int:
                if sql.startswith("UPDATE registry_comments SET parent_id") and not probes:
                    try:
                        with other.transaction():
                            other.execute(
                                "SELECT id FROM registry_work WHERE id = 'abc-7' FOR UPDATE NOWAIT"
                            )
                        probes.append("free")
                    except Exception as exc:  # noqa: BLE001 - the lock error differs per server
                        # Postgres: lock_not_available (55P03). MySQL: ER_LOCK_NOWAIT
                        # (3572), whose SQLSTATE is the generic HY000, so its number.
                        exc = exc.__cause__ or exc  # RegistryBusy names no code
                        number = exc.args[0] if exc.args and isinstance(exc.args[0], int) else None
                        probes.append(str(number or getattr(exc, "sqlstate", None)))
                return write(sql, params)

            monkeypatch.setattr(db, "execute_rowcount", probe_then_attach)
            assert split.fill_comment_parents(db, "id = ?", ["cmt_late"]) == 1
            # The parent row was locked when the comment was written.
            assert probes == ["55P03" if server == "postgres" else "3572"]
            # Once committed, a re-key takes the comment along.
            with other.transaction():
                split.rekey_work(other, "abc-7", "new-3", now=SPLIT_AT + 20)
            assert db.execute("SELECT parent_id FROM registry_comments WHERE id = 'cmt_late'") == [
                ("new-3",)
            ]
        finally:
            other.close()
            db.close()
