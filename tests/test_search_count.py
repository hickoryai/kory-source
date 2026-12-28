"""A wide word search counts its scope from an index, with the join's exact answers (HAI-16637)."""

from __future__ import annotations

import asyncio
import logging
import random
import threading
from contextlib import closing

import pytest

import mira.registry as registry_pkg
from mira.registry import Actor, migrations, readable_words, search_words
from mira.registry.access import AccessContext
from mira.registry.db import RegistryDB
from mira.registry.service import Registry, _search_words_readable
from mira.registry.wording import Viewer
from tests import registry_policy as rp
from tests.server_db import BACKENDS, SERVERS, fresh_database

AGENT = Actor("agent", "example-agent", model="example-model")
PERSON = "person@example.com"
VIEWERS = {
    "nobody": Viewer(frozenset()),
    "typist": Viewer(frozenset({PERSON})),
    "someone else": Viewer(frozenset({"other@example.com"})),
}
ACCESS = {
    "one corpus": AccessContext(
        principal=PERSON, purpose="read", corpus_ids=frozenset({"corpus-a"})
    ),
    # Reads their own Personal decisions too, as every signed-in person does.
    "one person": AccessContext(
        principal=PERSON,
        purpose="read",
        corpus_ids=frozenset({"corpus-a"}),
        people=frozenset({PERSON}),
    ),
    "no corpus": AccessContext(principal=PERSON, purpose="read", corpus_ids=frozenset()),
}
POSTGRES = SERVERS[0]
JOIN = f"JOIN {search_words.DOCS}"


@pytest.fixture
def reg(request, tmp_path):
    def opened(**where):
        found = Registry(RegistryDB(**where))
        for i in range(60):
            _add(found, i)
        return found

    search_words._filled_cache.clear()
    with rp.policy():
        if request.param == "sqlite":
            found = opened(path=str(tmp_path / "registry.db"))
            yield found
            found.db.close()
            return
        with fresh_database(request.param) as url:
            found = opened(url=url)
            yield found
            found.db.close()


def _add(reg: Registry, i: int, **changes) -> str:
    with reg.db.transaction():
        row = reg._blank("decision", AGENT, object_id=f"dec_{i:012x}")
        hand = i % 5 == 0
        row.update(
            title=f"Release audit {i}",
            summary="A gauge for the queue." if i % 2 else "A window for the label.",
            body="Release the queue after the audit.",
            plain_title=f"Check release {i}" if i % 3 else "",
            repo=f"example/repo{i % 3}",
            corpus_id="corpus-a" if i % 4 == 0 else "",
            wording_source="hand_typed" if hand else "bot_steering",
            typed_by=PERSON if hand else "",
            created_at=1000.0 + i % 7,
        )
        row.update(changes)
        reg._write(row, insert=True)
    return row["id"]


def _change(reg: Registry, object_id: str, **changes) -> None:
    record = reg.get(object_id)
    record.update(changes)
    with reg.db.transaction():
        reg._write(record)


def _search(reg: Registry, viewer: Viewer, access: AccessContext, repo: str | None):
    result, following, *_ = reg.decision_search_page(
        "release audit queue gauge",
        concept=None,
        repo=repo,
        path=None,
        symbol=None,
        statuses=None,
        access=access,
        viewer=viewer,
        limit=100,
        offset=0,
        expected_view=None,
        grouped=False,
        promoted=[],
    )
    return [(row["id"], row["title"], row["status"]) for row in result["items"]], following


def _answers(reg: Registry) -> dict:
    """What every reader gets, and the three counts behind it."""
    out = {}
    for name, viewer in VIEWERS.items():
        readable = _search_words_readable(viewer)
        for corpus, access in ACCESS.items():
            for repo in (None, "example/repo1"):
                where, params, *_ = reg._search_where(
                    "",
                    **dict.fromkeys(("kinds", "concept", "path", "symbol", "statuses", "who")),
                    kind="decision",
                    repo=repo,
                    access=access,
                    match="any",
                    viewer=viewer,
                )
                out[name, corpus, repo] = (
                    search_words.scope_counts(reg.db, where, params, *readable),
                    _search(reg, viewer, access, repo),
                )
    return out


def _joined(reg: Registry, monkeypatch) -> dict:
    """The same with the count that joins every decision to its index row."""
    with monkeypatch.context() as patch:
        patch.setattr(search_words, "filled", lambda db: False)
        return _answers(reg)


def _sql(monkeypatch) -> list[str]:
    seen: list[str] = []
    execute = RegistryDB.execute

    def watched(self, sql, params=()):
        seen.append(sql)
        return execute(self, sql, params)

    monkeypatch.setattr(RegistryDB, "execute", watched)
    return seen


FIRST = f"dec_{1:012x}"
CHANGES = {
    "nothing": lambda reg: None,
    "added": lambda reg: _add(reg, 100),
    "edited": lambda reg: _change(reg, FIRST, body="Nothing in common.", title="Other"),
    "superseded": lambda reg: _change(reg, FIRST, status="superseded"),
    "moved to a corpus": lambda reg: _change(reg, FIRST, corpus_id="corpus-a"),
    "moved out of reach": lambda reg: _change(reg, FIRST, corpus_id="corpus-b"),
    "made personal": lambda reg: _change(reg, FIRST, scope="personal", scope_owner=PERSON),
    "now hand typed": lambda reg: _change(
        reg, FIRST, wording_source="hand_typed", typed_by="other@example.com"
    ),
    "deleted": lambda reg: reg.db.execute("DELETE FROM registry_decisions WHERE id = ?", (FIRST,)),
    "stale": lambda reg: reg.db.execute(
        "UPDATE registry_decisions SET body = 'Gauge the audit.', updated_at = updated_at + 1 "
        "WHERE id = ?",
        (FIRST,),
    ),
    "stale and set back": lambda reg: reg.db.execute(
        "UPDATE registry_decisions SET updated_at = updated_at - 5 WHERE id = ?", (FIRST,)
    ),
}


@pytest.mark.parametrize("change", CHANGES)
@pytest.mark.parametrize("reg", BACKENDS, indirect=True)
def test_every_reader_gets_what_the_join_gives(reg, change, monkeypatch):
    before = _answers(reg)
    CHANGES[change](reg)
    after = _answers(reg)
    assert after == _joined(reg, monkeypatch)
    stale = {key: counts[1] for key, (counts, _) in after.items()}
    assert any(stale.values()) == change.startswith("stale")
    if change != "nothing" and not change.startswith("stale"):
        assert after != before


@pytest.mark.parametrize("reg", [b for b in BACKENDS if b.id != "mysql"], indirect=True)
def test_a_search_joins_only_while_a_row_is_stale(reg, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger=search_words.logger.name)
    seen = _sql(monkeypatch)

    def joins() -> bool:
        seen.clear()
        caplog.clear()
        assert _search(reg, VIEWERS["nobody"], ACCESS["one corpus"], None)[0]
        joined = any(JOIN in sql for sql in seen)
        [line] = [r.getMessage() for r in caplog.records if "word search" in r.getMessage()]
        assert f"joined={int(joined)}" in line
        return joined

    assert not joins()
    CHANGES["stale"](reg)
    assert joins()
    assert search_words.catch_up(reg.db)["indexed"] == 1
    assert not joins()


@pytest.mark.parametrize("reg", [POSTGRES], indirect=True)
@pytest.mark.parametrize("disabled", [False, True])
def test_the_count_and_the_stale_test_read_only_their_indexes(reg, disabled, monkeypatch):
    from mira.core.repository_control import RepositoryKey
    from mira.registry import repository_scope

    keys = frozenset({RepositoryKey("github", "example", "repo2")} if disabled else ())
    monkeypatch.setattr(repository_scope, "disabled_repositories", lambda: keys)
    asked: list[tuple] = []
    execute = RegistryDB.execute

    def watched(self, sql, params=()):
        asked.append((sql, params))
        return execute(self, sql, params)

    monkeypatch.setattr(RegistryDB, "execute", watched)
    _answers(reg)
    monkeypatch.undo()
    # The table is so small that PostgreSQL would rather scan it.
    reg.db.execute("VACUUM ANALYZE registry_decisions")
    for method in ("seqscan", "bitmapscan"):
        reg.db.execute(f"SET enable_{method} = off")
    counts = [a for a in asked if a[0].startswith("SELECT COUNT(*), COUNT(CASE")]
    stale = [a for a in asked if "search_indexed_at" in a[0]]
    assert counts and stale
    for reads, index in ((counts, "search_scope"), (stale, "search_stale")):
        for sql, params in reads:
            plan = str(reg.db.execute("EXPLAIN " + sql, params))
            assert f"Index Only Scan using registry_decisions_{index}" in plan, plan


@pytest.mark.parametrize("reg", BACKENDS, indirect=True)
def test_disabled_repositories_hide_the_same_records_with_one_test_for_the_rest(reg, monkeypatch):
    """HAI-16745: a wide count tested every record's repository once for each disabled one."""
    from mira.core.repository_control import RepositoryKey
    from mira.registry import repository_scope

    places = [
        ("repo", "Example/Repo1", "github", "", ""),
        ("repo", "example/repo1", "gitlab", "", ""),
        ("repo", "example/repo1", "", "github", "7"),
        ("repo", "example/repo1", "", "mira_learned_rule", "gitlab/example/repo1/3"),
        ("repo", "example/repo1", "", "", ""),
        ("repo", "example/repo2", "forgejo", "", ""),
        ("repo", "", "", "", ""),
        ("org", "example/repo1", "", "", ""),
    ]
    for i, (scope, repo, platform, system, source_id) in enumerate(places):
        _add(reg, 100 + i)
        reg.db.execute(
            "UPDATE registry_decisions SET scope = ?, repo = ?, repo_platform = ?, "
            "source_system = ?, source_id = ? WHERE id = ?",
            (scope, repo, platform, system, source_id, f"dec_{100 + i:012x}"),
        )
    names = ("id", "scope", "repo", "repo_platform", "source_system", "source_id")
    rows = [
        dict(zip(names, row, strict=True))
        for row in reg.db.execute(f"SELECT {', '.join(names)} FROM registry_decisions")
    ]
    others = {RepositoryKey("github", "example", f"off{i}") for i in range(30)}
    for keys in (
        {RepositoryKey("github", "example", "repo1")},
        {RepositoryKey("gitlab", "example", "repo1"), RepositoryKey("forgejo", "example", "repo2")},
        {RepositoryKey("github", "example", "repo1"), *others},
    ):
        monkeypatch.setattr(repository_scope, "disabled_repositories", lambda keys=keys: keys)
        where, params = repository_scope.visible_sql()
        shown = {
            r[0] for r in reg.db.execute(f"SELECT id FROM registry_decisions WHERE {where}", params)
        }
        assert shown == {row["id"] for row in rows if repository_scope.record_visible(row, keys)}
        assert 0 < len(shown) < len(rows)
        # The first test alone clears a record of any other repository.
        first = where.split(" OR ")[1]
        assert first.count("LOWER(repo)") == 1 and first.count("?") == len(keys)


@pytest.mark.parametrize("reg", [b for b in BACKENDS if b.id != "mysql"], indirect=True)
def test_a_value_too_long_for_an_index_row_stops_no_save_and_no_upgrade(reg, monkeypatch):
    # Random text, which PostgreSQL cannot compress to fit.
    long = random.Random(1).randbytes(6000).hex()
    before = _answers(reg)
    _change(reg, FIRST, source_id=long)
    for name in ("scope", "stale"):
        reg.db.execute(f"DROP INDEX registry_decisions_search_{name}")
    migrations._search_count_indexes(reg.db)
    seen = _sql(monkeypatch)
    assert _answers(reg) == before
    assert any(JOIN in sql for sql in seen)
    # The fill and the jobs treat it as any other decision.
    _unfill(reg)
    search_words.catch_up(reg.db)
    assert search_words.filled(reg.db) and not _missing(reg)
    assert _answers(reg) == before
    # Without it, searches count from the index again.
    _change(reg, FIRST, source_id="short")
    seen.clear()
    assert _answers(reg) == before
    assert not any(JOIN in sql for sql in seen)


@pytest.mark.parametrize("reg", [POSTGRES], indirect=True)
def test_the_longest_row_in_the_count_index_fits_there(reg):
    longest = random.Random(1).choices([chr(c) for c in range(0x20000, 0x2A000)], k=600)
    others = "LENGTH(status) + LENGTH(repo) + LENGTH(scope) + LENGTH(corpus_id)"
    [(used,)] = reg.db.execute(
        f"SELECT {others} + LENGTH(wording_source) FROM registry_decisions WHERE id = ?",  # noqa: S608
        (FIRST,),
    )
    _change(reg, FIRST, typed_by="", source_id="".join(longest[used:]))
    assert not search_words._any(reg.db, search_words._NOT_COUNTED)
    _change(reg, FIRST, typed_by="", source_id="".join(longest[used - 1 :]))
    assert search_words._any(reg.db, search_words._NOT_COUNTED)


@pytest.mark.parametrize("predicate", [search_words._STALE, search_words._NOT_COUNTED])
@pytest.mark.parametrize("reg", [POSTGRES], indirect=True)
def test_the_stale_test_never_scans_the_table_after_many_saves(reg, predicate, monkeypatch):
    """With the planner's own choice, on a table that no vacuum has visited since."""
    columns = [
        row[0]
        for row in reg.db.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = 'registry_decisions'"
        )
    ]
    picked = ", ".join("'copy_' || n" if c == "id" else c for c in columns)
    reg.db.execute("ALTER TABLE registry_decisions SET (autovacuum_enabled = off)")
    reg.db.execute(
        f"INSERT INTO registry_decisions ({', '.join(columns)}) SELECT {picked} "  # noqa: S608
        "FROM registry_decisions, generate_series(1, 20000) AS n WHERE id = ?",
        (FIRST,),
    )
    reg.db.execute("UPDATE registry_decisions SET updated_at = updated_at + 1")
    reg.db.execute("UPDATE registry_decisions SET search_indexed_at = updated_at")
    reg.db.execute("ANALYZE registry_decisions")
    seen = _sql(monkeypatch)
    assert not search_words._any(reg.db, predicate)
    [sql] = seen
    assert "using registry_decisions_search_stale" in str(reg.db.execute("EXPLAIN " + sql))


def _unfill(reg: Registry) -> None:
    """As after migration 046 on a registry with records."""
    reg.db.execute("UPDATE registry_decisions SET search_indexed_at = -1")
    reg.db.execute("DELETE FROM registry_split_state WHERE name = ?", (search_words.FILLED,))
    search_words._filled_cache.clear()


def _missing(reg: Registry) -> list[str]:
    return [
        row[0]
        for row in reg.db.execute(
            "SELECT id FROM registry_decisions WHERE search_indexed_at <> updated_at ORDER BY id"
        )
    ]


@pytest.mark.parametrize("reg", [b for b in BACKENDS if b.id != "mysql"], indirect=True)
def test_the_fill_stops_at_its_budget_and_the_next_run_goes_on(reg, monkeypatch):
    monkeypatch.setattr(search_words, "_FILL_BATCH", 25)
    before = _answers(reg)
    _unfill(reg)
    left = []
    while not search_words.filled(reg.db):
        done = search_words.catch_up(reg.db, budget_seconds=0)
        left.append(len(_missing(reg)))
        assert done["pending"] == bool(left[-1])
        assert _answers(reg) == before
    assert left == [35, 10, 0]


@pytest.mark.parametrize("reg", [b for b in BACKENDS if b.id != "mysql"], indirect=True)
def test_the_fill_leaves_a_row_whose_index_is_old(reg):
    _unfill(reg)
    CHANGES["stale"](reg)
    assert search_words._fill_batch(reg.db) == 59
    assert _missing(reg) == [FIRST]


@pytest.mark.parametrize("reg", BACKENDS, indirect=True)
def test_mysql_keeps_the_join_and_records_nothing(reg):
    _unfill(reg)
    search_words.catch_up(reg.db)
    assert search_words.filled(reg.db) != reg.db.mysql
    assert len(_missing(reg)) == (60 if reg.db.mysql else 0)


@pytest.mark.parametrize("reg", [POSTGRES], indirect=True)
def test_the_fill_skips_a_row_that_a_save_holds(reg):
    import psycopg

    _unfill(reg)
    with closing(psycopg.connect(reg.db._url)) as save:
        save.execute("UPDATE registry_decisions SET title = title WHERE id = %s", (FIRST,))
        done = search_words.catch_up(reg.db)
        assert (done["filled"], done["pending"]) == (59, False)
        assert _missing(reg) == [FIRST]
        # Not recorded as done, so searches still use the join.
        assert not search_words.filled(reg.db)
        save.rollback()
    assert search_words.catch_up(reg.db)["filled"] == 1
    assert search_words.filled(reg.db)


@pytest.mark.parametrize("reg", [POSTGRES], indirect=True)
def test_one_server_fills_and_another_skips(reg):
    _unfill(reg)
    with reg.db.import_lock(search_words.LOCK_KEY) as locked:
        assert locked
        assert search_words.catch_up(reg.db)["locked"]
    assert len(_missing(reg)) == 60


@pytest.mark.parametrize("reg", [POSTGRES], indirect=True)
def test_reindexing_a_current_row_writes_no_new_version_of_it(reg):
    def versions():
        return reg.db.execute("SELECT id, xmin::text, ctid::text FROM registry_decisions")

    before = versions()
    search_words.reindex(reg.db, [row[0] for row in before])
    assert versions() == before


def test_a_registry_with_records_waits_for_the_fill(tmp_path):
    db = RegistryDB(path=str(tmp_path / "registry.db"))
    reg = Registry(db)
    assert search_words.filled(db)
    with rp.policy():
        _add(reg, 1)
    _unfill(reg)
    migrations._search_count_indexes(db)
    assert not search_words.filled(db)
    db.close()


@pytest.mark.parametrize("ran_by", ["this server", "another server"])
async def test_a_server_checks_hidden_words_again_once_the_fill_is_done(ran_by, monkeypatch):
    passes, warmed = [], []

    def index(_registry):
        passes.append(1)
        return {"locked": True, "pending": True} if ran_by == "another server" else {}

    class Fake:
        db = object()

    monkeypatch.setattr(registry_pkg, "get_registry", lambda create=True: Fake)
    monkeypatch.setattr(registry_pkg, "_index_search_words", index)
    monkeypatch.setattr(search_words, "filled", lambda db: len(passes) >= 3)
    monkeypatch.setattr(readable_words, "warm_in_background", warmed.append)
    loop = asyncio.create_task(registry_pkg._search_words_loop(0.001, warm_again=True))
    try:
        async with asyncio.timeout(5):
            while len(passes) < 6:
                await asyncio.sleep(0.001)
    finally:
        loop.cancel()
        await asyncio.gather(loop, return_exceptions=True)
    assert warmed == [Fake.db]


def test_a_new_background_check_ends_the_one_that_runs(monkeypatch):
    class Database:
        pass

    db, stops, both = Database(), [], threading.Event()

    def warm(_db, stop):
        stops.append(stop)
        if len(stops) == 2:
            both.set()

    monkeypatch.setattr(readable_words, "warm", warm)
    readable_words.warm_in_background(db)
    readable_words.warm_in_background(db)
    assert both.wait(5)
    assert sorted(stop.is_set() for stop in stops) == [False, True]
