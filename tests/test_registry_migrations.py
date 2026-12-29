"""Versioned additive registry migrations."""

from __future__ import annotations

import asyncio
import hashlib
import sqlite3
import threading
import zipfile
from contextlib import closing, nullcontext
from pathlib import Path
from typing import Any

import pytest

from mira.registry import Actor, Registry, migrations
from mira.registry.db import SCHEMA, RegistryDB
from mira.registry.migrations import Migration, MigrationError
from tests import registry_policy as rp
from tests.server_db import BACKENDS, SERVERS, fresh_database, server_url

NEW_TABLES = (
    "registry_import_runs",
    "registry_source_revisions",
    "registry_decision_evidence",
    "registry_attributions",
    "registry_decision_versions",
    "registry_relationship_evidence",
    "registry_anchor_evidence",
    "registry_corpus_policy",
    "registry_corpus_members",
    "registry_decision_classifications",
    "registry_import_work",
    "registry_sync_seen",
)


def _tables(path: Path) -> set[str]:
    with sqlite3.connect(path) as conn:
        return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def test_packaged_migrations_are_contiguous_and_load_from_the_package():
    found = migrations.available()
    assert [m.version for m in found] == list(range(1, len(found) + 1))
    assert found[0].name == "provenance"
    assert all(stmt for stmt in found[0].statements())


def test_fresh_database_applies_once_and_rerun_is_a_no_op(tmp_path):
    path = tmp_path / "r.db"
    db = RegistryDB(path=str(path))
    assert set(NEW_TABLES) <= _tables(path)
    assert migrations.applied(db).keys() == {m.version for m in migrations.available()}
    assert migrations.migrate(db) == []
    db.close()
    RegistryDB(path=str(path)).close()  # restart: still one ledger row per migration
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM registry_schema_migrations").fetchone() == (
            len(migrations.available()),
        )


def test_upgrade_from_todays_schema_keeps_rows(tmp_path):
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    for stmt in SCHEMA:
        conn.execute(stmt)
    conn.execute(
        "INSERT INTO registry_objects (id, kind, title, source_system, source_id) "
        "VALUES ('reg_1', 'work', 'Old', 'linear', 'uuid-1')"
    )
    conn.commit()
    conn.close()
    db = RegistryDB(path=str(path))
    rows = db.execute("SELECT id, title, corpus_id, authority_tier FROM registry_objects")
    assert rows == [("reg_1", "Old", "", "")]
    # 007: source record fields default to empty on rows written before them.
    assert db.execute(
        "SELECT source_created_at, source_updated_at, source_archived_at, source_refs "
        "FROM registry_objects"
    ) == [(0, 0, 0, "")]
    # 008: a ticket's planning fields default to empty on rows written before them.
    assert db.execute(
        "SELECT priority, priority_label, due_date, status_name FROM registry_objects"
    ) == [(0, "", "", "")]
    db.close()


def test_unknown_ledger_version_stops_startup(tmp_path):
    db = RegistryDB(path=str(tmp_path / "r.db"))
    db.execute(
        "INSERT INTO registry_schema_migrations (version, name, sha256) VALUES (99, 'future', 'x')"
    )
    with pytest.raises(MigrationError, match="does not know"):
        migrations.migrate(db)


def test_edited_released_migration_stops_startup(tmp_path):
    db = RegistryDB(path=str(tmp_path / "r.db"))
    edited = [Migration(1, "provenance", migrations.available()[0].sql + "\n-- edited")]
    with pytest.raises(MigrationError, match="immutable"):
        migrations.migrate(db, known=edited)


RELEASED_001_SHA256 = "0fcb1bff083ff2355aa5ee0e40d6162cf98bce2fe89b4235ee5aead63a9798c6"


def _released_001() -> Migration:
    """Migration 001 exactly as v0.11.0 shipped it (only its first comment line differed)."""
    current = migrations.available()[0]
    first = "-- " + "HAI" + "-12825: decision provenance. Additive only; never edit after release."
    body = current.sql.split("\n", 1)[1]
    return Migration(1, "provenance", first + "\n" + body)


def _stamp(path: Path, sha: str) -> None:
    """A database migrated by a release whose migration 001 had checksum ``sha``."""
    db = RegistryDB(path=str(path))
    db.close()
    with sqlite3.connect(path) as conn:
        conn.execute("DELETE FROM registry_schema_migrations WHERE version > 1")
        conn.execute("DROP TABLE IF EXISTS registry_decision_classifications")
        conn.execute("DROP TABLE IF EXISTS registry_sync_seen")
        for column in ("source_created_at", "source_updated_at", "source_archived_at"):
            conn.execute(f"ALTER TABLE registry_objects DROP COLUMN {column}")
        conn.execute("ALTER TABLE registry_objects DROP COLUMN source_refs")
        for column in ("priority", "priority_label", "due_date", "status_name"):
            conn.execute(f"ALTER TABLE registry_objects DROP COLUMN {column}")
        conn.execute("ALTER TABLE registry_comments DROP COLUMN author_kind")
        _undo_016(conn)
        conn.execute("UPDATE registry_schema_migrations SET sha256 = ? WHERE version = 1", (sha,))


_TABLES_016 = (
    "registry_decisions",
    "registry_work",
    "registry_concepts",
    "registry_evidence",
    "registry_documents",
    "registry_id_aliases",
    "registry_split_state",
)


def _undo_016(conn: Any) -> None:
    """A SQLite registry as it was before migration 016 split the tables."""
    conn.execute("DELETE FROM registry_schema_migrations WHERE version >= 16")
    conn.execute("DROP INDEX IF EXISTS registry_comments_parent_id")
    conn.execute("ALTER TABLE registry_comments DROP COLUMN parent_id")
    for table in (
        "registry_objects",
        "registry_anchors",
        "registry_source_revisions",
        "registry_agent_sessions",
    ):
        conn.execute(f"ALTER TABLE {table} DROP COLUMN repo_platform")
    for column in ("workstation_id", "launch_request", "listed_only", "moved_to", "roadmap_item"):
        conn.execute(f"ALTER TABLE registry_agent_sessions DROP COLUMN {column}")

    conn.execute("ALTER TABLE map_work_links DROP COLUMN on_behalf_of")
    conn.execute("ALTER TABLE map_raci DROP COLUMN letters")
    conn.execute("ALTER TABLE registry_jev_calls DROP COLUMN after_first_ms")
    for column in ("started_at", "released_by", "release_count", "retry_at"):
        conn.execute(f"ALTER TABLE registry_ticket_assignments DROP COLUMN {column}")
    conn.execute("ALTER TABLE registry_workstation_pools DROP COLUMN ahead_read_at")
    conn.execute("ALTER TABLE registry_conflict_rechecks DROP COLUMN jev_candidates")
    conn.execute("ALTER TABLE roadmap_items DROP COLUMN file_proposed")
    conn.execute("ALTER TABLE roadmap_work_links DROP COLUMN linked_at")
    for column in ("brands_json",):
        conn.execute(f"ALTER TABLE roadmap_roadmaps DROP COLUMN {column}")
    for column in ("week_on", "uses", "sender", "sender_owner"):
        conn.execute(f"ALTER TABLE roadmap_proofs DROP COLUMN {column}")
    for column in ("measured_at", "sender", "sender_owner"):
        conn.execute(f"ALTER TABLE roadmap_measure_values DROP COLUMN {column}")
    for column in ("proof_brands", "proof_uses"):
        conn.execute(f"ALTER TABLE roadmap_briefs DROP COLUMN {column}")
    for column in ("file_proposed", "decided_question", "decided_result"):
        conn.execute(f"ALTER TABLE roadmap_milestones DROP COLUMN {column}")
    for column in ("note", "system_approved_by", "system_approved_at"):
        conn.execute(f"ALTER TABLE roadmap_briefs DROP COLUMN {column}")
    conn.execute("ALTER TABLE roadmap_initiatives DROP COLUMN file_measure_json")
    conn.execute("ALTER TABLE roadmap_user_tests DROP COLUMN recorded_by")
    conn.execute("ALTER TABLE registry_workstation_recovery_bindings DROP COLUMN machine_owner")

    for table in _TABLES_016:
        conn.execute(f"DROP TABLE IF EXISTS {table}")


def test_released_v0_11_0_checksum_is_reproduced_and_statements_are_unchanged():
    released, current = _released_001(), migrations.available()[0]
    assert released.sha256 == RELEASED_001_SHA256
    assert current.sha256 != RELEASED_001_SHA256
    assert current.statements() == released.statements()
    assert current.ledger_sha256 == RELEASED_001_SHA256


def test_database_stamped_by_v0_11_0_starts_without_rewriting_the_ledger(tmp_path):
    path = tmp_path / "v0110.db"
    _stamp(path, RELEASED_001_SHA256)
    db = RegistryDB(path=str(path))
    assert migrations.migrate(db) == []
    assert migrations.applied(db)[1] == ("provenance", RELEASED_001_SHA256)
    assert migrations.applied(db).keys() == {m.version for m in migrations.available()}
    db.close()


def test_released_checksum_stays_compatible_but_new_schema_blocks_old_binary(tmp_path):
    db = RegistryDB(path=str(tmp_path / "fresh.db"))
    assert migrations.applied(db)[1][1] == RELEASED_001_SHA256
    # The historical checksum stays valid for a historical ledger. As designed,
    # a genuinely newer migration requires disabling features with current code
    # rather than starting an older binary that cannot understand its schema.
    migrations._check([_released_001()], {1: migrations.applied(db)[1]})
    with pytest.raises(MigrationError, match="does not know"):
        migrations._check([_released_001()], migrations.applied(db))
    db.close()


@pytest.mark.parametrize(
    "recorded",
    [
        hashlib.sha256(b"tampered").hexdigest(),
        # The packaged file's own digest is not the released ledger value.
        "b5fb28a0e97ea1a944831b571fe558fdd9faa2efbfa4e053745c986be57f7cfd",
        # An unreleased intermediate edit of the comment.
        "f5b9c505b2160898f5311c4d57a866ada2ec2c64e43bc45cb7f61b5082ccd281",
    ],
)
def test_unknown_ledger_checksum_for_001_still_stops_startup(tmp_path, recorded):
    path = tmp_path / "tampered.db"
    _stamp(path, recorded)
    with pytest.raises(MigrationError, match="immutable"):
        RegistryDB(path=str(path))


def test_released_alias_does_not_cover_any_other_edit_of_001(tmp_path):
    path = tmp_path / "v0110.db"
    _stamp(path, RELEASED_001_SHA256)
    db = RegistryDB(path=str(path))
    current = migrations.available()[0]
    for edited_sql in (
        current.sql + "\n-- edited",
        current.sql.replace("CREATE TABLE", "CREATE  TABLE", 1),
        _released_001().sql + "\n",
    ):
        edited = Migration(1, "provenance", edited_sql)
        assert edited.ledger_sha256 == edited.sha256
        with pytest.raises(MigrationError, match="immutable"):
            migrations.migrate(db, known=[edited])
    db.close()


def test_ledger_aliases_only_cover_comment_lines():
    by_version = {m.version: m for m in migrations.available()}
    for (version, file_sha), ledger_sha in migrations.LEDGER_CHECKSUMS.items():
        mig = by_version[version]
        assert mig.sha256 == file_sha
        assert ledger_sha == RELEASED_001_SHA256 and version == 1
        assert mig.statements() == _released_001().statements()


def test_failed_migration_rolls_back_whole_file(tmp_path):
    db = RegistryDB(path=str(tmp_path / "r.db"))
    bad = [
        *migrations.available(),
        Migration(
            len(migrations.available()) + 1,
            "broken",
            "CREATE TABLE ok_table (a TEXT);\nTHIS IS NOT SQL;\n",
        ),
    ]
    with pytest.raises(sqlite3.OperationalError):
        migrations.migrate(db, known=bad)
    assert migrations.applied(db).keys() == {m.version for m in migrations.available()}
    assert db.execute("SELECT name FROM sqlite_master WHERE name = 'ok_table'") == []


def test_concurrent_sqlite_startups_apply_once(tmp_path):
    path = str(tmp_path / "r.db")
    errors: list[BaseException] = []
    barrier = threading.Barrier(4)

    def start() -> None:
        try:
            barrier.wait()
            RegistryDB(path=path).close()
        except BaseException as exc:  # pragma: no cover - reported below
            errors.append(exc)

    threads = [threading.Thread(target=start) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM registry_schema_migrations").fetchone() == (
            len(migrations.available()),
        )


def test_built_wheel_contains_the_migration_sql():
    dist = Path(__file__).resolve().parents[1] / "dist"
    wheels = sorted(dist.glob("*.whl")) if dist.exists() else []
    if not wheels:
        pytest.skip("no built wheel; `uv build --wheel` then rerun")
    with zipfile.ZipFile(wheels[-1]) as zf:
        for migration in migrations.available():
            assert (
                f"mira/registry/migrations/{migration.version:03}_{migration.name}.sql"
                in zf.namelist()
            )


@pytest.mark.parametrize("server", SERVERS)
def test_server_concurrent_startups_apply_once(server):
    errors: list[BaseException] = []
    barrier = threading.Barrier(3)
    dbs: list[RegistryDB] = []

    def start() -> None:
        try:
            barrier.wait()
            dbs.append(RegistryDB(url=server_url(server)))
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=start) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    try:
        assert errors == []
        assert migrations.applied(dbs[0]).keys() == {m.version for m in migrations.available()}
        assert dbs[0].execute("SELECT COUNT(*) FROM registry_schema_migrations") == [
            (len(migrations.available()),)
        ]
    finally:
        rp.drop_registry_tables(dbs[0])
        for db in dbs:
            db.close()


def _mysql_schema(db: RegistryDB) -> dict[str, list[tuple]]:
    """Columns, indexes and ledger of a MySQL registry database."""
    raw = db._conn.raw
    with raw.cursor() as cur:
        cur.execute(
            "SELECT table_name, column_name, column_type, is_nullable, column_default, extra "
            "FROM information_schema.columns WHERE table_schema = DATABASE() "
            "ORDER BY table_name, column_name"
        )
        columns = [tuple(r) for r in cur.fetchall()]
        cur.execute(
            "SELECT table_name, index_name, seq_in_index, column_name, sub_part, non_unique "
            "FROM information_schema.statistics WHERE table_schema = DATABASE() "
            "ORDER BY table_name, index_name, seq_in_index"
        )
        indexes = [tuple(r) for r in cur.fetchall()]
        cur.execute("SELECT version, name, sha256 FROM registry_schema_migrations ORDER BY version")
        ledger = [tuple(r) for r in cur.fetchall()]
    return {"columns": columns, "indexes": indexes, "ledger": ledger}


def test_mysql_migration_resumes_after_failing_at_any_statement(monkeypatch):
    """MySQL commits each DDL statement on its own, so a failed migration can
    leave its first statements applied and no ledger row. A restart must skip
    what exists, finish the rest, and end on the same schema as a clean run."""
    from tests.server_db import fresh_database

    if not server_url("mysql"):
        pytest.skip("REGISTRY_TEST_MYSQL_URL not set")
    with fresh_database("mysql") as url:
        clean = RegistryDB(url=url)
        expected = _mysql_schema(clean)
        clean.close()
    known = migrations.available()
    # Up to and including every statement: the last crash point is "all DDL
    # committed, ledger row not yet written".
    cases = [(m, k) for m in known for k in range(1, len(m.statements()) + 1)]
    assert cases
    for mig, applied_count in cases:
        with fresh_database("mysql") as url:
            earlier = [m for m in known if m.version < mig.version]
            monkeypatch.setattr(migrations, "available", lambda earlier=earlier: earlier)
            db = RegistryDB(url=url)
            # The crash: this migration's first statements ran, its ledger row did not.
            for stmt in mig.statements()[:applied_count]:
                db.execute(stmt)
            db.close()
            monkeypatch.setattr(migrations, "available", lambda: known)
            restarted = RegistryDB(url=url)
            try:
                assert _mysql_schema(restarted) == expected, (mig.name, applied_count)
            finally:
                restarted.close()


def test_015_turns_proposals_and_approvals_into_records(tmp_path):
    """HAI-15354: records, not proposals. Expired rows wait for recover_expired."""
    db = RegistryDB(path=str(tmp_path / "r.db"))
    db.execute("DELETE FROM registry_schema_migrations WHERE version = 15")
    rows = [
        ("reg_p", "proposed", "agent_authored", "bot_proposal"),
        ("reg_a", "approved", "", "explicit_human"),
        ("reg_x", "rejected", "expired", "bot_proposal"),
        ("reg_k", "rejected", "conflicts_with_approved", "bot_proposal"),
        ("reg_r", "rejected", "not what we decided", ""),
        ("reg_s", "superseded", "superseded", ""),
    ]
    for oid, status, reason, tier in rows:
        db.execute(
            "INSERT INTO registry_objects (id, kind, title, status, status_reason, "
            "authority_tier) VALUES (?, 'decision', ?, ?, ?, ?)",
            (oid, oid, status, reason, tier),
        )
    for source, type, status in (
        ("reg_p", "conflicts_with", "proposed"),
        ("reg_a", "supersedes", "proposed"),
        ("reg_s", "corrects", "active"),
    ):
        db.execute(
            "INSERT INTO registry_relationships (id, source_id, target_id, type, status) "
            "VALUES (?, ?, 'reg_x', ?, ?)",
            (f"rel_{source}", source, type, status),
        )
    assert migrations.migrate(db) == [15]
    assert db.execute(
        "SELECT id, status, status_reason, authority_tier FROM registry_objects ORDER BY id"
    ) == [
        # Marked for settle_approved_tiers; its tier is untouched.
        ("reg_a", "recorded", "approved_before_records", "explicit_human"),
        ("reg_k", "retired", "conflicts_with_existing", "agent_authored"),
        ("reg_p", "recorded", "", "agent_authored"),
        ("reg_r", "retired", "not what we decided", ""),
        ("reg_s", "superseded", "superseded", ""),
        ("reg_x", "rejected", "expired", "agent_authored"),
    ]
    assert db.execute(
        "SELECT source_id, type, status, relation FROM registry_relationships ORDER BY source_id"
    ) == [
        ("reg_a", "supersedes", "withdrawn", "awaiting_person"),
        ("reg_p", "conflicts_with", "active", ""),
        ("reg_s", "corrects", "active", ""),
    ]
    db.close()


def _legacy_lifecycle_event(db: RegistryDB, object_id: str, event: str, actor: str) -> None:
    """A lifecycle event as releases before 016 stored it: named by the record's reg_ id."""
    import json

    labels = json.dumps({"event": event, "object_id": object_id, "actor": actor})
    db.execute(
        "INSERT INTO registry_source_revisions (evidence_id, source_system, source_type, "
        "source_id, source_labels, content_sha256, observation_sha256, corpus_id, "
        "policy_version) VALUES (?, 'registry', 'registry_lifecycle_event', ?, ?, ?, ?, '', '')",
        (f"ev_{object_id}_{event}", f"{object_id}:{event}", labels, "c" * 64, object_id + event),
    )


def test_015_keeps_provenance_and_only_a_persons_approval_gives_explicit_human(tmp_path):
    """Approved alone never meant a person: only an approve() by a person upgrades the tier.

    The rows and events are as an older release left them, named by reg_ ids;
    015 and the table split (016) then run in order, as on a real upgrade.
    """
    from mira.registry.service import Registry

    reg = Registry(RegistryDB(path=str(tmp_path / "r.db")))
    db = reg.db
    db.execute("DELETE FROM registry_schema_migrations WHERE version = 15")
    _undo_016(db)
    rows = [
        # (id, kind, author_kind, tier, basis)
        ("reg_0000000000a1", "rule", "agent", "inference", "review_learning"),
        ("reg_0000000000a2", "decision", "agent", "bot_proposal", "merged_pr"),
        ("reg_0000000000a3", "work", "agent", "", "statement"),
        ("reg_0000000000a4", "decision", "agent", "bot_proposal", "statement"),
        ("reg_0000000000a5", "decision", "agent", "bot_proposal", "statement"),
        ("reg_0000000000a6", "decision", "agent", "bot_proposal", "statement"),
        ("reg_0000000000a7", "decision", "agent", "bot_proposal", "statement"),
    ]
    for oid, kind, author_kind, tier, basis in rows:
        db.execute(
            "INSERT INTO registry_objects (id, kind, title, status, author_kind, "
            "authority_tier, basis, decided_by, ticket) "
            "VALUES (?, ?, ?, 'approved', ?, ?, ?, ?, ?)",
            (
                oid,
                kind,
                oid,
                author_kind,
                tier,
                basis,
                "session-123",
                "ABC-1" if kind == "work" else "",
            ),
        )
    # What the old routes wrote: approve() and resolve_conflict(supersede) by a
    # person; a source restore by the registry's automation; an "approved"
    # event whose actor is an agent proves the actor, not the event, counts.
    _legacy_lifecycle_event(db, "reg_0000000000a5", "approved", "human:pat")
    _legacy_lifecycle_event(db, "reg_0000000000a6", "approved_supersede", "human:sam")
    _legacy_lifecycle_event(db, "reg_0000000000a4", "restored", "automation:registry")
    _legacy_lifecycle_event(db, "reg_0000000000a7", "approved", "agent:importer")

    assert migrations.migrate(db) == [m.version for m in migrations.available() if m.version >= 15]
    # Startup creates 016's tables; the registry jobs copy the rows into them.
    from mira.registry import split

    split.run(db, now=1.0)
    tiers = dict(db.execute("SELECT id, authority_tier FROM registry_objects"))
    # The migration itself upgrades nothing; only the bot_proposal rename.
    assert tiers == {
        "reg_0000000000a1": "inference",
        "reg_0000000000a2": "agent_authored",
        "reg_0000000000a3": "",
        "reg_0000000000a4": "agent_authored",
        "reg_0000000000a5": "agent_authored",
        "reg_0000000000a6": "agent_authored",
        "reg_0000000000a7": "agent_authored",
    }

    assert reg.settle_approved_tiers() == {"explicit_human": 2, "unchanged": 4}
    after = {
        r[0]: r[1:]
        for r in db.execute(
            "SELECT id, status, status_reason, author_kind, authority_tier FROM registry_decisions"
        )
    }
    # The rule is a decision; the work moved to its ticket key.
    assert after == {
        "dec_0000000000a1": ("recorded", "", "agent", "inference"),
        "dec_0000000000a2": ("recorded", "", "agent", "agent_authored"),
        "dec_0000000000a4": ("recorded", "", "agent", "agent_authored"),
        "dec_0000000000a5": ("recorded", "", "agent", "explicit_human"),
        "dec_0000000000a6": ("recorded", "", "agent", "explicit_human"),
        "dec_0000000000a7": ("recorded", "", "agent", "agent_authored"),
    }
    assert db.execute("SELECT id, status, authority_tier FROM registry_work") == [
        ("abc-1", "recorded", "")
    ]
    events = [
        r[0]
        for r in db.execute(
            "SELECT source_id FROM registry_source_revisions "
            "WHERE source_type = 'registry_lifecycle_event' AND source_id LIKE ?",
            ("%:tier_from_person_approval",),
        )
    ]
    assert sorted(events) == [
        "dec_0000000000a5:tier_from_person_approval",
        "dec_0000000000a6:tier_from_person_approval",
    ]
    # Repeat-safe.
    assert reg.settle_approved_tiers() == {"explicit_human": 0, "unchanged": 0}
    reg.db.close()


@pytest.mark.parametrize("kind", BACKENDS)
def test_044_keeps_bindings_made_for_dashboard_accounts(tmp_path, monkeypatch, kind):
    known = migrations.available()
    manager = nullcontext("") if kind == "sqlite" else fresh_database(kind)
    with manager as url:
        target = {"url": url, "path": str(tmp_path / "r.db")}
        monkeypatch.setattr(migrations, "available", lambda: [m for m in known if m.version < 44])
        with closing(RegistryDB(**target)) as db:
            db.execute(
                "INSERT INTO registry_workstation_recovery_bindings "
                "(workstation_id, machine_sha256, credential_version) VALUES ('w-1', 'm', 3)"
            )
        monkeypatch.setattr(migrations, "available", lambda: known)
        with closing(RegistryDB(**target)) as db:
            assert db.execute(
                "SELECT workstation_id, machine_sha256, credential_version, machine_owner "
                "FROM registry_workstation_recovery_bindings"
            ) == [("w-1", "m", 3, 0)]


@pytest.mark.parametrize("kind", BACKENDS)
def test_054_queues_only_open_conflicts_for_screening(tmp_path, monkeypatch, kind):
    known = migrations.available()
    manager = nullcontext("") if kind == "sqlite" else fresh_database(kind)
    with manager as url:
        target = {"url": url, "path": str(tmp_path / "r.db")}
        monkeypatch.setattr(migrations, "available", lambda: [m for m in known if m.version < 54])
        with closing(RegistryDB(**target)) as db:
            reg = Registry(db)
            ids = {}
            for title, status in (
                ("Open", "active"),
                ("Limit", "active"),
                ("Kept", "kept_existing"),
                ("None", ""),
            ):
                made = asyncio.run(
                    reg.put_object(
                        {"title": title, "repo": "example/widget", "session": title, "branch": "b"},
                        Actor("agent", "worker"),
                    )
                )
                ids[title] = made["object"]["id"]
                if status:
                    reg._add_rel(
                        ids[title], "dec_old" + title, "conflicts_with", Actor("agent", "worker")
                    )
                    db.execute(
                        "UPDATE registry_relationships SET status = ? WHERE source_id = ?",
                        (status, ids[title]),
                    )
            db.execute("UPDATE registry_decisions SET conflict_check = 'done'")
            db.execute(
                "UPDATE registry_decisions SET conflict_check = 'partial', "
                "conflict_check_reason = 'candidate_limit' WHERE id = ?",
                (ids["Limit"],),
            )
        monkeypatch.setattr(migrations, "available", lambda: known)
        with closing(RegistryDB(**target)) as db:
            checks = dict(db.execute("SELECT id, conflict_check FROM registry_decisions"))
            reasons = dict(db.execute("SELECT id, conflict_check_reason FROM registry_decisions"))
            assert reasons[ids["Open"]] == reasons[ids["Limit"]] == "timeout"
            assert {title: checks[key] for title, key in ids.items()} == {
                "Open": "partial",
                "Limit": "partial",
                "Kept": "done",
                "None": "done",
            }
