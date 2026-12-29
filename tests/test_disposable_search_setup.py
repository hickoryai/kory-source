"""The documented setup of a disposable search database, run exactly as it is written."""

from __future__ import annotations

import re
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from mira.registry import live_indexes
from mira.registry.db import RegistryDB
from mira.registry.model import Actor
from mira.registry.service import Registry
from tests.server_db import SERVERS, fresh_database

DOC = Path(__file__).resolve().parents[1] / "docs" / "decision-search.md"
INDEX = "registry_decisions_newest"

on_postgres = pytest.mark.parametrize("url", [SERVERS[0]], indirect=True)


@pytest.fixture
def url(request) -> Iterator[str]:
    """A database with a few decisions that no server has started on."""
    with fresh_database(request.param) as found:
        reg = Registry(RegistryDB(url=found))
        try:
            for i in range(20):
                row = reg._blank("decision", Actor("agent", "example-agent", model="example-model"))
                row.update(title=f"Synthetic decision {i}", repo=f"example/repo{i % 3}")
                reg._write(row, insert=True)
        finally:
            reg.db.close()
        yield found


@pytest.fixture
def prepare(monkeypatch) -> Callable[[str], None]:
    [recipe] = re.findall(
        r"runs this block as it is\. -->\n```python\n(.*?)```", DOC.read_text(), flags=re.S
    )

    def run(url: str) -> None:
        monkeypatch.setattr(sys, "argv", ["prepare.py", url])
        exec(compile(recipe, str(DOC), "exec"), {"__name__": "__main__"})  # noqa: S102

    return run


def _connect(url: str) -> Any:
    # Not at the top: a development install without the server drivers has no psycopg.
    import psycopg

    return psycopg.connect(url, autocommit=True)


@on_postgres
def test_the_recipe_prepares_a_database_and_can_run_again(prepare, url, capsys):
    prepare(url)
    prepare(url)
    assert capsys.readouterr().out.count("ready") == 2
    with _connect(url) as conn:
        assert conn.execute(
            "SELECT indisvalid FROM pg_index WHERE indexrelid = to_regclass(%s)", (INDEX,)
        ).fetchone() == (True,)


@on_postgres
def test_the_recipe_says_when_a_server_holds_the_lock(prepare, url):
    with _connect(url) as server:
        server.execute("SELECT pg_advisory_lock(%s)", (live_indexes.LOCK_KEY,))
        with pytest.raises(SystemExit, match="a server holds the lock"):
            prepare(url)


@on_postgres
def test_the_recipe_refuses_statistics_that_analyze_never_filled(prepare, url):
    prepare(url)
    name, on = live_indexes.STATISTICS, live_indexes.STATISTICS_ON
    with _connect(url) as conn:
        conn.execute(f"DROP STATISTICS {name}")
        conn.execute(f"CREATE STATISTICS {name} ON {on} FROM registry_decisions")
        with pytest.raises(SystemExit, match="index True, statistics False"):
            prepare(url)
        conn.execute("ANALYZE registry_decisions")
    prepare(url)


@on_postgres
def test_the_recipe_refuses_statistics_on_another_expression(prepare, url):
    prepare(url)
    name = live_indexes.STATISTICS
    with _connect(url) as conn:
        conn.execute(f"DROP STATISTICS {name}")
        conn.execute(f"CREATE STATISTICS {name} ON (lower(title)) FROM registry_decisions")
        conn.execute("ANALYZE registry_decisions")
    with pytest.raises(SystemExit, match="index True, statistics False"):
        prepare(url)


@on_postgres
def test_the_recipe_refuses_statistics_on_a_table_in_another_schema(prepare, url):
    prepare(url)
    name = live_indexes.STATISTICS
    with _connect(url) as conn:
        conn.execute("CREATE SCHEMA other")
        conn.execute("CREATE TABLE other.registry_decisions AS SELECT * FROM registry_decisions")
        conn.execute(
            f"CREATE STATISTICS other.{name} ON (lower(repo)) FROM other.registry_decisions"
        )
        conn.execute("ANALYZE other.registry_decisions")
        conn.execute(f"DROP STATISTICS {name}")
        conn.execute(f"CREATE STATISTICS {name} ON (lower(repo)) FROM registry_decisions")
    with pytest.raises(SystemExit, match="index True, statistics False"):
        prepare(url)


@on_postgres
def test_the_recipe_closes_its_connection_when_the_build_fails(prepare, url, monkeypatch):
    closed, close = [], RegistryDB.close
    monkeypatch.setattr(RegistryDB, "close", lambda db: (closed.append(db), close(db)))

    def fails(db):
        raise RuntimeError("no build")

    monkeypatch.setattr(live_indexes, "build", fails)
    with pytest.raises(RuntimeError, match="no build"):
        prepare(url)
    assert len(closed) == 1


@on_postgres
def test_the_recipe_refuses_an_index_with_other_columns(prepare, url):
    prepare(url)
    with _connect(url) as conn:
        conn.execute(f"DROP INDEX {INDEX}")
        conn.execute(f"CREATE INDEX {INDEX} ON registry_decisions (created_at)")
    with pytest.raises(SystemExit, match="index False, statistics True"):
        prepare(url)
