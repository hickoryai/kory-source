"""The search benchmark's database has the indexes that a running server has."""

from __future__ import annotations

import importlib.util
import sys
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from mira.registry import live_indexes
from tests.server_db import SERVERS, fresh_database

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "bench_decision_search.py"
INDEX = "registry_decisions_newest"
RECORDS = 60


@pytest.fixture
def bench(monkeypatch) -> ModuleType:
    spec = importlib.util.spec_from_file_location("bench_decision_search", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    # Another process could not import the script by this name.
    monkeypatch.setattr(module, "ProcessPoolExecutor", ThreadPoolExecutor)
    return module


@pytest.fixture
def url(request) -> Iterator[str]:
    with fresh_database(request.param) as found:
        yield found


def _connect(url: str) -> Any:
    # Not at the top: a development install without the server drivers has no psycopg.
    import psycopg

    return psycopg.connect(url, autocommit=True)


on_postgres = pytest.mark.parametrize("url", [SERVERS[0]], indirect=True)


@on_postgres
def test_a_filled_database_has_usable_live_indexes(bench, url, capsys):
    bench.fill(url, RECORDS, 1)
    assert bench.missing_live_indexes(url) == []
    assert "live indexes: ready" in capsys.readouterr().out
    with _connect(url) as conn:
        assert conn.execute("SELECT COUNT(*) FROM registry_decisions").fetchone() == (RECORDS,)
        assert conn.execute(
            "SELECT indisvalid FROM pg_index WHERE indexrelid = to_regclass(%s)", (INDEX,)
        ).fetchone() == (True,)


@on_postgres
def test_a_fill_fails_when_the_build_was_skipped(bench, url):
    with _connect(url) as server:
        server.execute("SELECT pg_advisory_lock(%s)", (live_indexes.LOCK_KEY,))
        with pytest.raises(SystemExit, match="a server holds their lock"):
            bench.fill(url, RECORDS, 1)


@on_postgres
def test_a_fill_fails_when_the_index_is_not_usable(bench, url, monkeypatch):
    monkeypatch.setattr(live_indexes, "build", lambda db: [])
    with pytest.raises(SystemExit, match=f"not usable after the build: {INDEX}"):
        bench.fill(url, RECORDS, 1)


@on_postgres
def test_the_check_before_timing_reports_and_changes_nothing(bench, url):
    bench.fill(url, RECORDS, 1)
    with _connect(url) as conn:
        conn.execute(
            "UPDATE pg_index SET indisvalid = false WHERE indexrelid = to_regclass(%s)", (INDEX,)
        )
        assert bench.missing_live_indexes(url) == [INDEX]
        conn.execute(f"DROP INDEX {INDEX}")
        conn.execute(f"DROP STATISTICS {live_indexes.STATISTICS}")
    for _ in range(2):
        assert bench.missing_live_indexes(url) == [INDEX, live_indexes.STATISTICS]


@on_postgres
def test_statistics_count_only_once_analyze_has_filled_them(bench, url):
    bench.fill(url, RECORDS, 1)
    name = live_indexes.STATISTICS
    with _connect(url) as conn:
        conn.execute(f"DROP STATISTICS {name}")
        conn.execute(
            f"CREATE STATISTICS {name} ON {live_indexes.STATISTICS_ON} FROM registry_decisions"
        )
        assert bench.missing_live_indexes(url) == [name]
        conn.execute("ANALYZE registry_decisions")
        assert bench.missing_live_indexes(url) == []


@on_postgres
def test_the_check_follows_the_search_path_of_the_url(bench, url):
    bench.fill(url, RECORDS, 1)
    from psycopg.conninfo import conninfo_to_dict, make_conninfo

    with _connect(url) as conn:
        # An index of the same name on an unrelated table, which the name alone finds first.
        conn.execute("CREATE SCHEMA first")
        conn.execute("CREATE TABLE first.unrelated (id INT)")
        conn.execute(f"CREATE INDEX {INDEX} ON first.unrelated (id)")
    given = conninfo_to_dict(url).get("options", "")

    def on_path(path: str) -> str:
        return make_conninfo(url, options=f"{given} -csearch_path={path}".strip())

    # The table is in ``public``, the second schema here.
    assert bench.missing_live_indexes(on_path("first,public")) == []
    both = [INDEX, live_indexes.STATISTICS]
    assert bench.missing_live_indexes(on_path("first")) == both


@on_postgres
def test_an_index_of_that_name_with_other_columns_is_missing(bench, url):
    bench.fill(url, RECORDS, 1)
    with _connect(url) as conn:
        conn.execute(f"DROP INDEX {INDEX}")
        conn.execute(f"CREATE INDEX {INDEX} ON registry_decisions (created_at)")
    assert bench.missing_live_indexes(url) == [INDEX]
    with pytest.raises(SystemExit, match=f"not usable after the build: {INDEX}"):
        bench.build_live_indexes(url)


def test_live_indexes_that_cannot_be_imported_are_an_error(bench, monkeypatch):
    # The module is there, so this is no older version: one of its own imports fails.
    monkeypatch.delattr("mira.registry.live_indexes")
    monkeypatch.delitem(sys.modules, "mira.registry.live_indexes")
    monkeypatch.setitem(sys.modules, "mira.db.write_log", None)
    for step in (bench.build_live_indexes, bench.missing_live_indexes):
        with pytest.raises(ImportError, match="write_log"):
            step("postgresql://unused")


@on_postgres
def test_an_older_version_without_live_indexes_still_fills(bench, url, monkeypatch, capsys):
    monkeypatch.delattr("mira.registry.live_indexes")
    monkeypatch.setitem(sys.modules, "mira.registry.live_indexes", None)
    bench.fill(url, RECORDS, 1)
    assert "this version has none" in capsys.readouterr().out
    assert bench.missing_live_indexes(url) == []
