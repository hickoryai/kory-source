"""Indexes built after startup: the same search results, and a build that repairs itself."""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Iterator
from contextlib import closing

import pytest

from mira.registry import Actor, jev, live_indexes
from mira.registry.access import DENIED
from mira.registry.db import RegistryDB
from mira.registry.service import Registry
from mira.registry.wording import Viewer
from tests.server_db import BACKENDS, SERVERS, fresh_database

NAME = "registry_decisions_newest"
POSTGRES = SERVERS[0]


@pytest.fixture
def registry(request, tmp_path) -> Iterator[Registry]:
    if request.param == "sqlite":
        reg = Registry(RegistryDB(path=str(tmp_path / "registry.db")))
        yield reg
        reg.db.close()
        return
    with fresh_database(request.param) as url:
        reg = Registry(RegistryDB(url=url))
        yield reg
        reg.db.close()


def _seed(reg: Registry, count: int = 400) -> None:
    """Decisions with many ties on confidence and on created_at."""
    actor = Actor("agent", "example-agent", model="example-model")
    with reg.db.transaction():
        for i in range(count):
            row = reg._blank("decision", actor)
            row.update(
                title=f"Synthetic decision {i}",
                repo=f"example/repo{i % 3}",
                confidence=(i % 4) / 4,
                created_at=1000.0 + i % 7,
                status="superseded" if i % 11 == 0 else "recorded",
            )
            reg._write(row, insert=True)


def _wide(reg: Registry, repo: str | None) -> tuple[str, list]:
    where, params, order, _, _ = reg._search_where(
        "",
        kind="decision",
        kinds=None,
        concept=None,
        repo=repo,
        path=None,
        symbol=None,
        statuses=None,
        who=None,
        access=DENIED,
        match="any",
        viewer=Viewer(frozenset()),
    )
    sql = f"SELECT id, confidence, created_at FROM registry_decisions WHERE {where} {order} LIMIT ?"  # noqa: S608
    return sql, [*params, jev.POOL_SIZE]


def _valid(url: str) -> list[bool]:
    import psycopg

    with psycopg.connect(url) as conn:
        rows = conn.execute(
            "SELECT indisvalid FROM pg_index WHERE indexrelid = to_regclass(%s)", (NAME,)
        )
        return [row[0] for row in rows]


@pytest.mark.parametrize("registry", BACKENDS, indirect=True)
def test_the_wide_read_returns_the_same_rows_with_the_index(registry):
    _seed(registry)
    reads = [_wide(registry, repo) for repo in (None, "example/repo1")]
    before = [registry.db.execute(*read) for read in reads]
    for rows in before:
        assert len(rows) == jev.POOL_SIZE
        assert rows == sorted(rows, key=lambda r: (-r[1], -r[2], r[0]))
        assert len({r[1:] for r in rows}) < len(rows)  # ties, settled by id

    assert live_indexes.build(registry.db) == ([NAME] if registry.db.postgres else [])
    if registry.db.postgres:
        registry.db.execute("ANALYZE registry_decisions")
        # The table is so small that PostgreSQL would rather scan and sort it.
        for method in ("seqscan", "bitmapscan", "sort"):
            registry.db.execute(f"SET enable_{method} = off")
    for (sql, params), rows in zip(reads, before, strict=True):
        if registry.db.postgres:
            assert NAME in str(registry.db.execute("EXPLAIN " + sql, params))
        assert registry.db.execute(sql, params) == rows


@pytest.mark.parametrize("registry", [POSTGRES], indirect=True)
def test_a_second_build_does_nothing(registry):
    assert live_indexes.build(registry.db) == [NAME]
    assert live_indexes.build(registry.db) == []


@pytest.mark.parametrize("registry", [POSTGRES], indirect=True)
def test_an_interrupted_build_is_replaced(registry):
    url = registry.db._url
    live_indexes.build(registry.db)
    # What PostgreSQL leaves behind when a concurrent build is cut short.
    registry.db.execute(
        "UPDATE pg_index SET indisvalid = false WHERE indexrelid = to_regclass(?)", (NAME,)
    )
    assert _valid(url) == [False]
    assert live_indexes.build(registry.db) == [NAME]
    assert _valid(url) == [True]


@pytest.mark.parametrize("registry", [POSTGRES], indirect=True)
def test_saves_go_on_while_a_build_waits_and_only_one_server_builds(registry):
    import psycopg

    url = registry.db._url
    _seed(registry, 5)
    built: list[list[str]] = []
    thread = threading.Thread(target=lambda: built.append(live_indexes.build(registry.db)))
    with closing(psycopg.connect(url)) as holder:
        # An import with an open write to the table: the build waits for it to end.
        holder.execute("UPDATE registry_decisions SET title = title")
        thread.start()
        try:
            deadline = time.monotonic() + 10
            while _valid(url) != [False]:
                assert time.monotonic() < deadline, "the build never started"
                time.sleep(0.02)
            registry.db.limit_lock_waits(1.0)
            _seed(registry, 5)
            assert live_indexes.build(registry.db) == []
            assert thread.is_alive()
        finally:
            holder.rollback()
            thread.join(10)
    assert built == [[NAME]]
    assert _valid(url) == [True]


async def test_the_jobs_build_at_startup_without_waiting(tmp_path, monkeypatch):
    import mira.registry as registry_pkg

    started, release = threading.Event(), threading.Event()

    def slow(db):
        started.set()
        release.wait(10)

    monkeypatch.setattr(live_indexes, "build", slow)
    reg = Registry(RegistryDB(path=str(tmp_path / "registry.db")))
    reached = asyncio.Event()

    async def settled(*_args):
        reached.set()

    monkeypatch.setattr(registry_pkg, "_split_after_startup", settled)
    jobs = asyncio.create_task(registry_pkg._run_registry_jobs(reg, 3600.0, 3600.0))
    try:
        await asyncio.wait_for(reached.wait(), 5)
        assert await asyncio.to_thread(started.wait, 5)
        assert not jobs.done()
    finally:
        release.set()
        jobs.cancel()
        await asyncio.gather(jobs, return_exceptions=True)
        reg.db.close()


def test_a_failed_build_is_logged_and_raises_nothing(monkeypatch, caplog):
    def fail(db):
        raise RuntimeError("synthetic failure")

    monkeypatch.setattr(live_indexes, "build", fail)
    live_indexes.build_in_background(None)
    for thread in threading.enumerate():
        if thread.name == "live-indexes":
            thread.join(5)
    assert "live indexes failed" in caplog.text
