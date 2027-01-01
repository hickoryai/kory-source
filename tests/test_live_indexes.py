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
NAMES = [
    NAME,
    "registry_attributions_author",
    "registry_rel_evidence_approving_source",
    "registry_rel_evidence_approving_target",
]
BUILT = [live_indexes.STATISTICS, *NAMES]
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


def _valid(url: str, name: str = NAME) -> list[bool]:
    import psycopg

    with psycopg.connect(url) as conn:
        rows = conn.execute(
            "SELECT indisvalid FROM pg_index WHERE indexrelid = to_regclass(%s)", (name,)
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

    assert live_indexes.build(registry.db) == (BUILT if registry.db.postgres else [])
    if registry.db.postgres:
        # The table is so small that PostgreSQL would rather scan and sort it.
        for method in ("seqscan", "bitmapscan", "sort"):
            registry.db.execute(f"SET enable_{method} = off")
    for (sql, params), rows in zip(reads, before, strict=True):
        if registry.db.postgres:
            assert NAME in str(registry.db.execute("EXPLAIN " + sql, params))
        assert registry.db.execute(sql, params) == rows


@pytest.mark.parametrize("registry", [POSTGRES], indirect=True)
def test_a_second_build_does_nothing(registry):
    assert live_indexes.build(registry.db) == BUILT
    assert live_indexes.build(registry.db) == []


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("registry", [POSTGRES], indirect=True)
def test_an_interrupted_build_is_replaced(registry, name):
    url = registry.db._url
    live_indexes.build(registry.db)
    # What PostgreSQL leaves behind when a concurrent build is cut short.
    registry.db.execute(
        "UPDATE pg_index SET indisvalid = false WHERE indexrelid = to_regclass(?)", (name,)
    )
    assert [_valid(url, n) for n in NAMES] == [[n != name] for n in NAMES]
    assert live_indexes.build(registry.db) == [name]
    assert [_valid(url, n) for n in NAMES] == [[True] for _ in NAMES]


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("registry", [POSTGRES], indirect=True)
def test_only_a_missing_index_is_built_when_the_statistics_exist(registry, name):
    live_indexes.build(registry.db)
    registry.db.execute(f"DROP INDEX {name}")
    assert live_indexes.build(registry.db) == [name]


@pytest.mark.parametrize("registry", [POSTGRES], indirect=True)
def test_no_index_is_built_when_the_statistics_fail(registry, monkeypatch):
    import psycopg

    monkeypatch.setattr(live_indexes, "STATISTICS_ON", "(lower(no_such_column))")
    with pytest.raises(psycopg.errors.UndefinedColumn):
        live_indexes.build(registry.db)
    assert [_valid(registry.db._url, name) for name in NAMES] == [[] for _ in NAMES]


def _seed_small_and_large(reg: Registry) -> None:
    """5 decisions in one repository and 19,995 in another.

    PostgreSQL reads every row of a table this size for its statistics, so its
    estimates, and with them the plans, do not vary between runs.
    """
    _seed(reg, 1)
    columns = [
        row[0]
        for row in reg.db.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = 'registry_decisions'"
        )
    ]
    changed = {
        "id": "'copy_' || n",
        "repo": "CASE WHEN n <= 5 THEN 'example/small' ELSE 'example/large' END",
        "status": "'recorded'",
        "confidence": "mod(n, 100) / 100.0",
        "created_at": "n",
    }
    reg.db.execute(
        f"INSERT INTO registry_decisions ({', '.join(columns)}) "  # noqa: S608 - fixed names
        f"SELECT {', '.join(changed.get(c, c) for c in columns)} "
        "FROM registry_decisions, generate_series(1, 20000) AS n"
    )


@pytest.mark.parametrize("registry", [POSTGRES], indirect=True)
def test_a_small_repository_is_not_searched_by_walking_the_index(registry):
    _seed_small_and_large(registry)

    def walks(repo: str | None) -> bool:
        sql, params = _wide(registry, repo)
        return NAME in str(registry.db.execute("EXPLAIN " + sql, params))

    live_indexes.build(registry.db)
    assert walks(None)
    assert walks("example/large")
    assert not walks("example/small")
    # The statistics are what makes the difference.
    registry.db.execute(f"DROP STATISTICS {live_indexes.STATISTICS}")
    assert walks("example/small")


@pytest.mark.parametrize("registry", [POSTGRES], indirect=True)
def test_a_reused_search_connection_still_plans_for_the_small_repository(registry):
    from psycopg import sql as pg_sql

    _seed_small_and_large(registry)
    live_indexes.build(registry.db)
    read, params = _wide(registry, "example/small")
    with registry.db.search_reader(time.monotonic() + 60) as reader:
        for _ in range(15):
            assert len(reader.execute(read, params)) == 5
        # The driver prepares a repeated read. Ask for the plan of its next run.
        [(name,)] = reader.execute(
            "SELECT name FROM pg_prepared_statements WHERE position('LOWER(repo)' in statement) > 0"
        )
        values = ", ".join(pg_sql.Literal(value).as_string() for value in params)
        plan = str(reader.execute(f'EXPLAIN EXECUTE "{name}" ({values})'))
    assert "registry_decisions" in plan
    assert NAME not in plan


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
            assert live_indexes.build(registry.db) is None
            assert thread.is_alive()
        finally:
            holder.rollback()
            thread.join(10)
    assert built == [BUILT]
    assert _valid(url) == [True]


@pytest.mark.parametrize("registry", [POSTGRES], indirect=True)
def test_a_server_that_found_the_lock_taken_builds_once_it_is_free(registry, monkeypatch):
    import psycopg

    url = registry.db._url
    build, answers = live_indexes.build, []

    def recorded(db):
        answers.append(build(db))
        return answers[-1]

    monkeypatch.setattr(live_indexes, "build", recorded)
    monkeypatch.setattr(live_indexes, "RETRY_S", 0.05)

    def wait_for(done, what: str) -> None:
        deadline = time.monotonic() + 10
        while not done():
            assert time.monotonic() < deadline, what
            time.sleep(0.02)

    with closing(psycopg.connect(url, autocommit=True)) as other:
        other.execute("SELECT pg_advisory_lock(%s)", (live_indexes.LOCK_KEY,))
        live_indexes.build_in_background(registry.db)
        wait_for(lambda: len(answers) >= 2, "the lock was not asked for again")
        assert set(answers) == {None}
        assert _valid(url) == []
    # The other server is gone, and this one was not started again.
    wait_for(lambda: answers[-1] is not None, "the index was never built")
    assert answers[-1] == BUILT
    assert _valid(url) == [True]


async def test_the_jobs_build_at_startup_without_waiting(tmp_path, monkeypatch):
    import mira.registry as registry_pkg

    started, release = threading.Event(), threading.Event()

    def slow(db):
        started.set()
        release.wait(10)
        return []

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


def test_a_build_that_lost_its_connection_is_tried_again(monkeypatch, caplog):
    import psycopg

    # The lock is taken, then the database restarts, then the build succeeds.
    outcomes = [None, psycopg.OperationalError("synthetic lost connection"), []]
    done = threading.Event()

    def build(db):
        outcome = outcomes.pop(0)
        if not outcomes:
            done.set()
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(live_indexes, "build", build)
    monkeypatch.setattr(live_indexes, "RETRY_S", 0.05)
    live_indexes.build_in_background(None)
    assert done.wait(5), "the build was not tried again"
    assert "trying again" in caplog.text
