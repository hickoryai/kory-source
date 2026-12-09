"""Relationship overrides and custom edges live in the application database.

With a server ``DATABASE_URL`` nothing is written beside the indexes; without
one the local ``_relationships.db`` is used as before.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from mira.dashboard.db import AppDatabase
from mira.index.relationships import RelationshipStore, _imported
from tests.server_db import BACKENDS, app_database


@pytest.mark.parametrize("kind", BACKENDS)
def test_overrides_and_custom_edges_round_trip(kind: str, tmp_path: Path) -> None:
    index_dir = tmp_path / "indexes"
    with app_database(kind, str(tmp_path / "app.db")) as db:
        rs = RelationshipStore(str(index_dir), app_db=db)
        try:
            rs.set_override("acme/api", "acme/lib", "confirmed")
            rs.set_override("acme/api", "acme/lib", "denied")
            rs.set_override("acme/web", "acme/api", "confirmed")
            overrides = {(o.source_repo, o.target_repo): o.status for o in rs.list_overrides()}
            assert overrides == {
                ("acme/api", "acme/lib"): "denied",
                ("acme/web", "acme/api"): "confirmed",
            }
            rs.delete_override("acme/api", "acme/lib")
            assert [(o.source_repo, o.target_repo) for o in rs.list_overrides()] == [
                ("acme/web", "acme/api")
            ]

            first = rs.add_custom_edge("acme/web", "acme/lib", "shared schema")
            second = rs.add_custom_edge("acme/api", "acme/web", "")
            assert first.id != second.id
            edges = rs.list_custom_edges()
            assert [(e.id, e.source_repo, e.target_repo, e.reason) for e in edges] == [
                (first.id, "acme/web", "acme/lib", "shared schema"),
                (second.id, "acme/api", "acme/web", ""),
            ]
            rs.delete_custom_edge(first.id)
            assert [e.id for e in rs.list_custom_edges()] == [second.id]

            # A second store (another replica) sees the same rows.
            other = RelationshipStore(str(tmp_path / "other"), app_db=db)
            assert [e.id for e in other.list_custom_edges()] == [second.id]
            other.close()
        finally:
            rs.close()
    assert not (index_dir / "_relationships.db").exists()


def test_server_database_url_keeps_no_local_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql://db.example.test/app")
    db = AppDatabase(url=str(tmp_path / "app.db"), admin_password="admin")
    index_dir = tmp_path / "indexes"
    with patch("mira.dashboard.api._app_db", db):
        rs = RelationshipStore(str(index_dir))
        rs.set_override("acme/api", "acme/lib", "denied")
        rs.add_custom_edge("acme/web", "acme/lib", "manual")
        rs.close()
    assert not (index_dir / "_relationships.db").exists()
    assert db.list_relationship_overrides()[0][:3] == ("acme/api", "acme/lib", "denied")
    assert [e[1:4] for e in db.list_custom_edges()] == [("acme/web", "acme/lib", "manual")]
    db.close()


def test_without_database_url_the_local_file_is_used(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)
    rs = RelationshipStore(str(tmp_path))
    rs.set_override("acme/api", "acme/lib", "confirmed")
    edge = rs.add_custom_edge("acme/web", "acme/lib", "manual")
    assert edge.id == 1
    rs.close()
    assert (tmp_path / "_relationships.db").exists()
    rs = RelationshipStore(str(tmp_path))
    assert [o.status for o in rs.list_overrides()] == ["confirmed"]
    assert [e.reason for e in rs.list_custom_edges()] == ["manual"]
    rs.close()


def _legacy_file(index_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Write a ``_relationships.db`` the way a deployment without a server did."""
    monkeypatch.delenv("DATABASE_URL", raising=False)
    rs = RelationshipStore(str(index_dir))
    rs.set_override("acme/api", "acme/lib", "denied")
    rs.set_override("acme/web", "acme/api", "confirmed")
    rs.add_custom_edge("acme/web", "acme/lib", "shared schema")
    rs.add_custom_edge("acme/api", "acme/web", "")
    rs.close()


@pytest.mark.parametrize("kind", BACKENDS)
def test_existing_local_overrides_are_copied_once(
    kind: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    index_dir = tmp_path / "indexes"
    _legacy_file(index_dir, monkeypatch)
    before = (index_dir / "_relationships.db").read_bytes()
    with app_database(kind, str(tmp_path / "app.db")) as db:
        rs = RelationshipStore(str(index_dir), app_db=db)
        assert {(o.source_repo, o.target_repo, o.status) for o in rs.list_overrides()} == {
            ("acme/api", "acme/lib", "denied"),
            ("acme/web", "acme/api", "confirmed"),
        }
        assert [(e.source_repo, e.target_repo, e.reason) for e in rs.list_custom_edges()] == [
            ("acme/web", "acme/lib", "shared schema"),
            ("acme/api", "acme/web", ""),
        ]
        # From now on only the database is used.
        rs.delete_override("acme/api", "acme/lib")
        rs.close()
        again = RelationshipStore(str(index_dir), app_db=db)
        assert [(o.source_repo, o.target_repo) for o in again.list_overrides()] == [
            ("acme/web", "acme/api")
        ]
        assert len(again.list_custom_edges()) == 2
        again.close()
    # The file is kept, unchanged.
    assert (index_dir / "_relationships.db").read_bytes() == before


@pytest.mark.parametrize("kind", BACKENDS)
def test_no_copy_when_the_database_already_has_rows(
    kind: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    index_dir = tmp_path / "indexes"
    _legacy_file(index_dir, monkeypatch)
    with app_database(kind, str(tmp_path / "app.db")) as db:
        db.add_custom_edge("acme/ops", "acme/api", "already here", 1.0)
        rs = RelationshipStore(str(index_dir), app_db=db)
        assert rs.list_overrides() == []
        assert [e.reason for e in rs.list_custom_edges()] == ["already here"]
        rs.close()
        assert db.import_relationships([("a/b", "c/d", "denied", 1.0)], []) is False
        assert db.list_relationship_overrides() == []
    assert (index_dir / "_relationships.db").exists()


@pytest.mark.parametrize("kind", BACKENDS)
def test_rows_deleted_after_the_copy_do_not_come_back(
    kind: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    index_dir = tmp_path / "indexes"
    _legacy_file(index_dir, monkeypatch)
    with app_database(kind, str(tmp_path / "app.db")) as db:
        rs = RelationshipStore(str(index_dir), app_db=db)
        for o in rs.list_overrides():
            rs.delete_override(o.source_repo, o.target_repo)
        for e in rs.list_custom_edges():
            rs.delete_custom_edge(e.id)
        rs.close()
        # A new process with the same database and file: the tables are empty
        # again, but the copy is recorded, so nothing is copied.
        _imported.clear()
        again = RelationshipStore(str(index_dir), app_db=db)
        assert again.list_overrides() == []
        assert again.list_custom_edges() == []
        again.close()


def test_copy_reads_a_file_under_a_path_with_reserved_characters(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    index_dir = tmp_path / "my indexes #1?"
    _legacy_file(index_dir, monkeypatch)
    with app_database("sqlite", str(tmp_path / "app.db")) as db:
        rs = RelationshipStore(str(index_dir), app_db=db)
        assert len(rs.list_overrides()) == 2
        assert len(rs.list_custom_edges()) == 2
        rs.close()


def test_a_transient_read_error_is_retried_by_the_next_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sqlite3

    index_dir = tmp_path / "indexes"
    _legacy_file(index_dir, monkeypatch)
    real_connect = sqlite3.connect
    calls: list[str] = []

    def flaky(database: str, *args: object, **kwargs: object):  # noqa: ANN202
        if "mode=ro" in str(database) and not calls:
            calls.append(str(database))
            raise sqlite3.OperationalError("database is locked")
        return real_connect(database, *args, **kwargs)

    with (
        app_database("sqlite", str(tmp_path / "app.db")) as db,
        patch("mira.index.relationships.sqlite3.connect", side_effect=flaky),
    ):
        first = RelationshipStore(str(index_dir), app_db=db)
        assert first.list_overrides() == []
        first.close()
        second = RelationshipStore(str(index_dir), app_db=db)
        assert len(second.list_overrides()) == 2
        second.close()
    assert calls
