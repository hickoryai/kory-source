"""Pages that count their rows get every row, or the true total beside a cut list."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mira.dashboard import api
from mira.dashboard.db import AppDatabase
from mira.index.pg_store import PgIndexStore
from mira.index.store import IndexStore
from tests.server_db import SERVERS, index_store_connection


@pytest.fixture
def client(tmp_path, monkeypatch):
    db = AppDatabase(str(tmp_path / "_app.db"), admin_password="fixture")
    monkeypatch.setattr(api, "_app_db", db)
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    app = FastAPI()
    app.include_router(api.router)

    @app.middleware("http")
    async def user(request, call_next):
        request.state.user = SimpleNamespace(is_admin=True)
        return await call_next(request)

    with TestClient(app) as test_client:
        yield test_client
    db.close()


def _packages(names, path="package.json"):
    return [{"name": n, "kind": "npm", "version": "1.0.0", "file_path": path} for n in names]


def test_vulnerabilities_have_no_row_limit(client):
    store = IndexStore.open("example", "app")
    store.replace_vulnerabilities_for_package(
        "fixture",
        "npm",
        "1.0.0",
        [
            {
                "cve_id": f"CVE-{i}",
                "summary": "",
                "severity": "low",
                "advisory_url": "",
                "fixed_in": "",
            }
            for i in range(5_100)
        ],
    )
    store.close()
    rows = client.get("/api/vulnerabilities").json()
    assert len(rows) == 5_100
    assert client.get("/api/vulnerabilities/summary").json()["total"] == len(rows)


def test_learnings_have_no_row_limit(client):
    store = IndexStore.open("example", "app")
    store._conn.executemany(
        "INSERT INTO learned_rules (rule_text, status) VALUES (?, 'pending')",
        [(f"Rule {i}",) for i in range(2_100)],
    )
    store._conn.commit()
    store.close()
    assert len(client.get("/api/learned-rules").json()) == 2_100
    assert len(client.get("/api/learned-rules?status=pending").json()) == 2_100
    assert client.get("/api/learned-rules?status=approved").json() == []


def test_package_totals_count_past_the_shown_rows(client):
    store = IndexStore.open("example", "app")
    store.replace_manifest_packages("package.json", _packages(f"pkg-{i:04}" for i in range(600)))
    # The same packages in a lockfile are the same matches, not new ones.
    store.replace_manifest_packages(
        "package-lock.json", _packages((f"PKG-{i:04}" for i in range(600)), "package-lock.json")
    )
    store.close()
    # This repository sorts after the cut, so only the totals can show it.
    other = IndexStore.open("example", "other")
    other.replace_manifest_packages("package.json", _packages(["pkg-zzz"]))
    other.close()

    page = client.get("/api/packages/search?totals=true").json()
    assert len(page["hits"]) == 500
    assert {h["file_path"] for h in page["hits"]} == {"package-lock.json"}
    assert (page["total"], page["repositories"]) == (601, 2)

    one = client.get("/api/packages/search?totals=true&name=pkg-zzz").json()
    assert (len(one["hits"]), one["total"], one["repositories"]) == (1, 1, 1)
    none = client.get("/api/packages/search?totals=true&name=absent").json()
    assert none == {"hits": [], "total": 0, "repositories": 0}


@pytest.mark.parametrize("server", SERVERS)
def test_a_server_database_returns_every_row(client, monkeypatch, server):
    with index_store_connection(server) as url:
        monkeypatch.setenv("DATABASE_URL", url)
        store = PgIndexStore("example", "app", url)
        store.replace_manifest_packages(
            "package.json", _packages(f"pkg-{i:04}" for i in range(600))
        )
        store.replace_vulnerabilities_for_package(
            "fixture",
            "npm",
            "1.0.0",
            [
                {
                    "cve_id": f"CVE-{i}",
                    "summary": "",
                    "severity": "low",
                    "advisory_url": "",
                    "fixed_in": "",
                }
                for i in range(1_100)
            ],
        )
        for i in range(550):
            store._exec(
                "INSERT INTO learned_rules (owner, repo, rule_text, source_signal, category, status) "
                "VALUES (%s, %s, %s, %s, %s, %s)",
                ("example", "app", f"Rule {i}", "manual", "", "pending"),
            )
        page = client.get("/api/packages/search?totals=true").json()
        assert (len(page["hits"]), page["total"], page["repositories"]) == (500, 600, 1)
        assert len(client.get("/api/vulnerabilities").json()) == 1_100
        assert len(client.get("/api/learned-rules").json()) == 550


def test_indexes_predating_feature_tables_contribute_no_rows(client, tmp_path):
    import sqlite3
    from contextlib import closing

    old = tmp_path / "example" / "old.db"
    old.parent.mkdir(exist_ok=True)
    with closing(sqlite3.connect(old)) as conn:
        conn.execute("CREATE TABLE files (path TEXT)")
    with closing(IndexStore.open("example", "current")) as store:
        store.replace_manifest_packages("package.json", _packages(["example"]))
    assert client.get("/api/packages/search?totals=true").json()["total"] == 1
    assert client.get("/api/learned-rules").json() == []
    assert client.get("/api/vulnerabilities").json() == []
    assert client.get("/api/vulnerabilities/summary").json()["total"] == 0
    old.write_bytes(b"malformed index")
    with pytest.raises(sqlite3.DatabaseError):
        client.get("/api/packages/search?totals=true")
