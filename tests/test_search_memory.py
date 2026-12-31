"""Matching words in memory gives exactly what the database gives (HAI-16668)."""

from __future__ import annotations

import logging
import random
import tempfile
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, suppress
from pathlib import Path

import psycopg
import pytest

import mira.registry as registry_pkg
from mira.registry import search_postings, search_words, side_reads
from mira.registry.db import RegistryDB
from mira.registry.search_postings import Copy, Keeper
from mira.registry.service import Registry
from mira.registry.service import _search_words_readable as search_readable
from mira.registry.side_reads import SideReads
from tests import registry_policy as rp
from tests import test_search_count as counting
from tests.server_db import BACKENDS, fresh_database

GIB = 1024**3
STEMS = ["release", "audit", "queue", "gauge", "win", "lab", "check", "absent", "a"]
FIRST = counting.FIRST


@pytest.fixture
def reg(request, tmp_path, monkeypatch):
    monkeypatch.setattr(search_postings, "memory_use", lambda: (0, 6 * GIB))
    search_words._filled_cache.clear()
    search_words._ready_cache.clear()

    def opened(**where):
        found = Registry(RegistryDB(**where))
        for i in range(60):
            counting._add(found, i)
        return found

    with rp.policy():
        if getattr(request, "param", "postgres") == "sqlite":
            found = opened(path=str(tmp_path / "registry.db"))
            yield found
            found.db.close()
            return
        with fresh_database(getattr(request, "param", "postgres")) as url:
            found = opened(url=url)
            yield found
            found.db.close()


def _copy(db: RegistryDB) -> Copy:
    """A copy built in this process, and used by searches on ``db`` from now on."""
    keeper = search_postings._KEEPERS[db] = Keeper(db)
    with tempfile.TemporaryFile() as out:
        search_postings.build(db._url, out)
        keeper.copy = Copy(out)
    return keeper.copy


def _write(db: RegistryDB, sql: str, params: tuple = ()) -> None:
    db.execute(sql, params)


def _by_sql(db: RegistryDB, stems: list[str], wanted: int) -> tuple[dict[str, int], int]:
    union = " UNION ALL ".join(
        f"SELECT object_id, {i} AS term FROM {search_words.WORDS} WHERE word >= ? AND word <= ?"  # noqa: S608
        for i in range(len(stems))
    )
    rows = db.execute(
        f"SELECT object_id, COUNT(DISTINCT term) FROM ({union}) m GROUP BY object_id",  # noqa: S608
        [v for stem in stems for v in search_words.word_range(stem)],
    )
    hits = sorted((count for _, count in rows), reverse=True)
    least = hits[min(wanted, len(hits)) - 1] if hits else 0
    return {i: n for i, n in rows if n >= least}, len(rows)


def _same(db: RegistryDB, stems: list[str], wanted: int, reason: str = "exact") -> None:
    """In one snapshot, memory and SQL find the same decisions with the same counts."""
    with db.reader() as reader, reader.transaction(snapshot=True):
        _same_here(reader, stems, wanted, reason)


def _same_here(reader: RegistryDB, stems: list[str], wanted: int, reason: str = "exact") -> None:
    found, why = search_postings.find(reader, stems, wanted)
    assert why == reason
    if reason != "exact":
        assert found is None
        return
    assert len(found.ids) == len(set(found.ids))
    assert (dict(zip(found.ids, found.hits, strict=True)), found.counted) == _by_sql(
        reader, stems, wanted
    )


@contextmanager
def _matchers(caplog):
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=search_words.logger.name):
        seen: list[str] = []
        yield seen
        seen += [
            r.getMessage().split("matcher=")[1]
            for r in caplog.records
            if "matcher=" in r.getMessage()
        ]


CHANGES = {
    **counting.CHANGES,
    "renamed": lambda reg: reg.db.execute(
        f"UPDATE {search_words.WORDS} SET object_id = 'dec_renamed' WHERE object_id = ?",  # noqa: S608
        (FIRST,),
    ),
    "one word changed": lambda reg: reg.db.execute(
        f"UPDATE {search_words.WORDS} SET word = 'auditor' WHERE word = 'audit'"  # noqa: S608
    ),
    "index rows deleted": lambda reg: reg.db.execute(
        f"DELETE FROM {search_words.WORDS} WHERE object_id = ?",  # noqa: S608
        (FIRST,),
    ),
    "all indexed again": lambda reg: search_words.reindex(
        reg.db, [r[0] for r in reg.db.execute("SELECT id FROM registry_decisions")]
    ),
}


@pytest.mark.parametrize("change", CHANGES)
def test_every_reader_gets_what_the_database_finds(reg, change, caplog):
    _copy(reg.db)
    CHANGES[change](reg)
    with _matchers(caplog) as seen:
        ours = counting._answers(reg)
    assert "memory reason=exact" in seen
    for wanted in (1, 7, 30, 1000):
        _same(reg.db, STEMS, wanted)
    search_postings._KEEPERS.pop(reg.db)
    with _matchers(caplog) as seen:
        assert ours == counting._answers(reg)
    assert not any("memory" in line for line in seen)


def _same_words(reg: Registry) -> None:
    """The words and title words of each match are the ones the index rows give."""
    with reg.db.reader() as reader, reader.transaction(snapshot=True):
        # Matches whose index rows are not current are read from their text instead.
        current = {
            row[0]
            for row in reader.execute(
                f"SELECT id FROM registry_decisions WHERE EXISTS ({search_words._CURRENT_DOC})"  # noqa: S608
            )
        }
        for stems in (STEMS, ["rel", "release", "releases"], ["absent"], ["secret"]):
            found, why = search_postings.find(reader, stems, 1000)
            assert why == "exact"
            ids = [i for i in found.ids if i in current]
            for viewer in counting.VIEWERS.values():
                test = search_readable(viewer)
                with SideReads(reader) as side:
                    ours, theirs = (
                        search_words._details(side, ids, stems, test, search_words.Timer(), memory)
                        for memory in (found, None)
                    )
                for row in (*ours.values(), *theirs.values()):
                    row["words"].sort()
                    row["title_words"].sort()
                assert ours == theirs
                assert ids == [] or any(row["words"] for row in ours.values())


@pytest.mark.parametrize("change", CHANGES)
def test_the_words_of_each_match_are_those_of_the_index(reg, change):
    """HAI-16782: only their place comes from the row, never a word the reader may not see."""
    hand = {"wording_source": "hand_typed", "typed_by": "other@example.com"}
    counting._add(reg, 70, **hand, title="Secret audit", plain_title="", plain_summary="Queue it.")
    counting._add(reg, 71, **hand, body="Secret gauge", plain_title="Audits", plain_summary="Win")
    counting._add(reg, 72, title="RELEASE-audit's Queue", plain_summary="Secret label")
    _copy(reg.db)
    CHANGES[change](reg)
    _same_words(reg)


def test_only_changed_decisions_read_their_words_from_the_index(reg, monkeypatch, caplog):
    """HAI-16782: the read took one index lookup for each match and query word."""
    _copy(reg.db)
    seen = counting._sql(monkeypatch)

    def read() -> list[str]:
        seen.clear()
        with _matchers(caplog) as matchers:
            assert counting._search(
                reg, counting.VIEWERS["nobody"], counting.ACCESS["one corpus"], None
            )[0]
        assert matchers == ["memory reason=exact"]
        return [sql for sql in seen if f"original, plain FROM {search_words.WORDS}" in sql]

    assert read() == []
    counting._change(reg, FIRST, body="Release the gauge.")
    [sql] = read()
    assert FIRST in sql
    assert sql.count("dec_") == 1


def _index_reads(seen: list[str]) -> list[int]:
    """How many decisions each read of the index rows names."""
    return [
        sql.count("dec_") for sql in seen if f"original, plain FROM {search_words.WORDS}" in sql
    ]


def test_stems_of_too_many_words_read_the_index_rows(reg, monkeypatch, caplog):
    """HAI-16782: going through thousands of words would hold up the server's other requests."""
    copy = _copy(reg.db)
    monkeypatch.setattr(search_words, "_DETAILS", 10)
    seen = counting._sql(monkeypatch)
    answers = []
    for most in (search_postings.MAX_READ, 0):
        monkeypatch.setattr(search_postings, "MAX_READ", most)
        seen.clear()
        with _matchers(caplog) as matchers:
            answers.append(
                counting._search(
                    reg, counting.VIEWERS["nobody"], counting.ACCESS["one corpus"], None
                )
            )
        assert matchers == ["memory reason=exact"]
        reads = _index_reads(seen)
        # In the same small batches as without a copy: PostgreSQL plans a large one badly.
        assert bool(reads) == (most == 0)
        assert max(reads, default=0) <= 10
    assert answers[0] == answers[1]
    assert answers[0][0]
    # More words, and more decisions to look for among the same words, cost more.
    assert copy._cost(["release", "audit"], 50) > copy._cost(["release"], 50)
    assert copy._cost(["release"], 1000) > copy._cost(["release"], 50) > 0


def test_every_read_of_a_search_counts_toward_one_budget(reg, monkeypatch):
    """HAI-16782: a search that widens goes through the same words again for each read."""
    copy = _copy(reg.db)
    stems = ["release", "audit", "queue", "gauge"]

    def best(budget: int) -> tuple[list[str], list[int]]:
        with (
            monkeypatch.context() as patch,
            reg.db.reader() as reader,
            reader.transaction(snapshot=True),
        ):
            patch.setattr(search_postings, "MAX_READ", budget)
            seen = counting._sql(patch)
            # Everything it keeps at first turns out to match less, so it has to look further.
            rows = search_words.candidates(
                reader,
                stems,
                "1 = 1",
                [],
                *search_readable(counting.VIEWERS["nobody"]),
                2,
                stale=False,
                total=60,
                recount=lambda rows: [{**row, "words": row["words"][:1]} for row in rows],
            )
            return [row["id"] for row in rows], _index_reads(seen)

    monkeypatch.setattr(search_words, "_CHUNK", 5)
    monkeypatch.setattr(search_words, "_SPARE", 0)
    chunk = copy._cost(stems, 5)
    whole, none = best(10**9)
    first, some = best(chunk * 2)
    never, every = best(0)
    assert none == []
    assert 0 < len(some) < len(every)
    assert len(whole) == 2
    assert whole == first == never


def test_many_changed_matches_are_read_in_batches(reg, monkeypatch):
    """HAI-16782: a copy may be used with 1,023 changed decisions, all of them matches."""
    _copy(reg.db)
    for i in range(1, 26):
        counting._change(reg, f"dec_{i:012x}", body="Release the gauge.")
    monkeypatch.setattr(search_words, "_DETAILS", 10)
    _same_words(reg)
    seen = counting._sql(monkeypatch)
    with reg.db.reader() as reader, reader.transaction(snapshot=True):
        found, _ = search_postings.find(reader, STEMS, 1000)
        assert len(found.changed) == 25
        with SideReads(reader) as side:
            search_words._details(
                side, found.ids, STEMS, search_readable(None), search_words.Timer(), found
            )
    assert sorted(_index_reads(seen)) == [5, 10, 10]


def test_later_batches_of_changed_matches_are_side_reads(reg, monkeypatch):
    """HAI-16804: they ran one after another, each as long as a whole read without a copy."""
    _copy(reg.db)
    changed = {f"dec_{i:012x}" for i in range(1, 26)}
    for object_id in sorted(changed):
        counting._change(reg, object_id, body="Release the gauge.")
    monkeypatch.setattr(search_words, "_DETAILS", 10)
    batches: list[tuple[bool, list[str], bool]] = []
    # Opens only when a statement of all three batches is due, so not one after another.
    together = threading.Barrier(3, timeout=20)
    due = threading.local()
    failed: list[BaseException] = []
    real, execute = search_words._batch, RegistryDB.execute

    with reg.db.reader() as reader, reader.transaction(snapshot=True):
        found, _ = search_postings.find(reader, STEMS, 1000)

        def details(memory) -> dict[str, dict]:
            with SideReads(reader) as side:
                return search_words._details(
                    side, found.ids, STEMS, search_readable(None), search_words.Timer(), memory
                )

        with monkeypatch.context() as patch:
            # One batch after another on this connection, from the index rows alone.
            patch.setattr(SideReads, "begin", lambda side, read: lambda: read(side.db))
            expected = details(None)

        def batch(db, ids, terms, test, memory=None):
            batches.append((db is reader, ids, memory is not None))
            if db is reader and memory is None:
                # A side read that failed is repeated here, where nothing would wait with it.
                raise AssertionError("a later batch is not a side read") from next(
                    iter(failed), None
                )
            due.first = True
            return real(db, ids, terms, test, memory)

        def first_together(db, sql, params=()):
            if getattr(due, "first", False):
                due.first = False
                try:
                    together.wait()
                except threading.BrokenBarrierError:
                    raise AssertionError("the batches are not read at the same time") from next(
                        iter(failed), None
                    )
            return execute(db, sql, params)

        def submit(read):
            def noted():
                try:
                    return read()
                except BaseException as exc:
                    # Before the future ends, which is when the search may go on.
                    failed.append(exc)
                    together.abort()
                    raise

            return ThreadPoolExecutor.submit(threads, noted)

        monkeypatch.setattr(search_words, "_batch", batch)
        monkeypatch.setattr(RegistryDB, "execute", first_together)
        # Its own threads, so that no other search takes one. They end before the snapshot.
        with ThreadPoolExecutor(2) as threads:
            monkeypatch.setattr(threads, "submit", submit)
            monkeypatch.setattr(side_reads, "_pool", threads)
            monkeypatch.setattr(side_reads, "_free", threading.Semaphore(2))
            try:
                got = details(found)
            finally:
                together.abort()
    for row in (*got.values(), *expected.values()):
        row["words"].sort()
        row["title_words"].sort()
    assert got == expected
    assert found.changed == changed
    # The search itself reads all that the copy knows, and other connections the rest.
    [(own, first, _)] = [b for b in batches if b[2]]
    later = [b for b in batches if not b[2]]
    assert own
    assert [own for own, _, _ in later] == [False, False]
    assert set(found.ids) - changed <= set(first)
    assert len(changed & set(first)) == 10
    # No decision is read twice, and the rows of every batch are in the result.
    assert sorted(i for _, ids, _ in batches for i in ids) == sorted(found.ids) == sorted(got)
    assert all(got[i]["words"] for _, ids, _ in later for i in ids)


@pytest.mark.parametrize("table", [search_words.WORDS, "registry_decisions"])
@pytest.mark.parametrize("copied", [True, False], ids=["copy", "no copy"])
def test_later_batches_do_not_wait_behind_a_truncate(reg, monkeypatch, table, copied):
    """It waits for the search, which waited for its side read until the deadline."""
    _copy(reg.db)
    for i in range(1, 26):
        counting._change(reg, f"dec_{i:012x}", body="Release the gauge.")
    monkeypatch.setattr(search_words, "_DETAILS", 10)
    real, execute, readers = search_words._batch, RegistryDB.execute, []
    # Each lock that a side read asked for: its connection, and why it was refused.
    asked: list[tuple[RegistryDB, str | None]] = []
    refused = threading.Event()

    def batch(db, *args):
        if not readers:
            # Else the search could take back every side read before one asks for the lock.
            assert refused.wait(20), "no side read was refused the lock"
        readers.append(db)
        return real(db, *args)

    def noted(db, sql, params=()):
        if sql != search_words._LOCK_BESIDE:
            return execute(db, sql, params)
        try:
            rows = execute(db, sql, params)
        except psycopg.Error as exc:
            asked.append((db, exc.sqlstate))
            refused.set()
            raise
        asked.append((db, None))
        return rows

    with (
        closing(psycopg.connect(reg.db._url, autocommit=True)) as other,
        reg.db.reader(deadline=time.monotonic() + 30) as reader,
        reader.transaction(snapshot=True),
    ):
        found, _ = search_postings.find(reader, STEMS, 1000)
        ids = [
            row[0]
            for row in reader.execute(
                "SELECT id FROM registry_decisions WHERE id = ANY(?)", (found.ids,)
            )
        ]

        def details() -> dict[str, dict]:
            with SideReads(reader) as side:
                got = search_words._details(
                    side,
                    ids,
                    STEMS,
                    search_readable(None),
                    search_words.Timer(),
                    found if copied else None,
                )
            for row in got.values():
                row["words"].sort()
                row["title_words"].sort()
            return got

        expected = details()

        def truncate() -> None:
            with suppress(psycopg.errors.QueryCanceled):
                other.execute(f"TRUNCATE {table} CASCADE")

        waiting = threading.Thread(target=truncate, daemon=True)
        waiting.start()
        try:
            queued = f"SELECT 1 FROM pg_locks WHERE pid = {other.info.backend_pid} AND NOT granted"
            until = time.monotonic() + 30
            while not reg.db.execute(queued):
                assert time.monotonic() < until
                time.sleep(0.01)
            monkeypatch.setattr(search_words, "_batch", batch)
            monkeypatch.setattr(RegistryDB, "execute", noted)
            # Its own threads, so that no other search takes one. They end before the snapshot.
            with ThreadPoolExecutor(2) as threads:
                monkeypatch.setattr(side_reads, "_pool", threads)
                monkeypatch.setattr(side_reads, "_free", threading.Semaphore(2))
                assert details() == expected
            # Still queued, so it was when the side reads asked.
            assert waiting.is_alive()
        finally:
            other.cancel()
            waiting.join(30)
            assert not waiting.is_alive()
    assert asked
    assert all(db is not reader and why == "55P03" for db, why in asked)
    # Every batch was read once, on the search's own connection and in its snapshot.
    assert len(readers) == (3 if copied else len(range(0, len(ids), 10)))
    assert all(db is reader for db in readers)


def test_a_read_of_changed_matches_only_skips_the_words_of_the_copy(reg, monkeypatch):
    """HAI-16804: it went through every word that starts with a stem and found nothing."""
    copy = _copy(reg.db)
    counting._change(reg, FIRST, body="Release the gauge.")
    with reg.db.reader() as reader, reader.transaction(snapshot=True):
        found, _ = search_postings.find(reader, STEMS, 1000)
    assert found.changed == {FIRST}
    kept = next(i for i in found.ids if i != FIRST)
    # Each match that was counted in the copy has its own number there.
    assert set(found.numbers) == set(found.ids) - {FIRST}
    assert all(copy._id(n).decode() == i for i, n in found.numbers.items())
    whole = found.words(STEMS, [FIRST, kept], lambda: None)
    assert list(whole) == [kept]
    assert whole[kept]

    looked: list[str] = []
    word_range = Copy._range
    monkeypatch.setattr(
        Copy, "_range", lambda self, stem: looked.append(stem) or word_range(self, stem)
    )
    assert found.words(STEMS, [FIRST], lambda: None) == {}
    assert looked == []
    assert found.words(STEMS, [FIRST, kept], lambda: None) == whole
    assert looked == STEMS


def test_random_words_ties_and_edits(reg):
    rng = random.Random(16668)
    vocabulary = [f"{a}{b}" for a in "abcdef" for b in ("", "a", "b1", "cab", "zz", "9")]
    ids = [f"dec_{'x' * (i % 5)}{i}" for i in range(700)]

    def rows(chosen: list[str]) -> None:
        with reg.db.transaction():
            reg.db.execute(
                f"DELETE FROM {search_words.WORDS} WHERE object_id = ANY(?)",  # noqa: S608
                (chosen,),
            )
            held = [(i, w) for i in chosen for w in rng.sample(vocabulary, rng.randint(0, 9))]
            reg.db.execute(
                f"INSERT INTO {search_words.WORDS} (object_id, word) "  # noqa: S608
                "SELECT * FROM unnest(?::text[], ?::text[])",
                ([i for i, _ in held], [w for _, w in held]),
            )

    rows(ids)
    copy = _copy(reg.db)
    for _ in range(25):
        stems = rng.choices([*vocabulary, "abc", "q"], k=rng.randint(1, 26))
        _same(reg.db, stems, rng.choice([1, 5, 40, 300, 5000]))
        rows([*rng.sample(ids, 8), f"dec_new{rng.random()}"])
    assert not copy.spent


def _word_reads(monkeypatch) -> list[tuple[RegistryDB, list[str]]]:
    """Each later read of all words of changed decisions: its connection and the decisions."""
    reads: list[tuple[RegistryDB, list[str]]] = []
    real = RegistryDB.execute

    def execute(self, sql, params=()):
        if "string_agg(word" in sql:
            reads.append((self, list(params[1])))
        return real(self, sql, params)

    monkeypatch.setattr(RegistryDB, "execute", execute)
    return reads


def _wait_for_side_reads(monkeypatch) -> None:
    """A read that no thread has begun runs on the search's own connection. Wait for it."""
    real = SideReads.begin

    def begin(self, read):
        begun = threading.Event()

        def noted(db):
            begun.set()
            return read(db)

        result = real(self, noted)

        def wait():
            assert begun.wait(30)
            return result()

        return wait

    monkeypatch.setattr(SideReads, "begin", begin)


def _find(reader: RegistryDB, stems: list[str]) -> None:
    """A search with a side read finds what the SQL does."""
    with SideReads(reader) as side:
        found, why = search_postings.find(reader, stems, 1000, side)
    assert why == "exact"
    assert (dict(zip(found.ids, found.hits, strict=True)), found.counted) == _by_sql(
        reader, stems, 1000
    )


def test_half_of_many_changed_decisions_are_a_side_read(reg, monkeypatch):
    """HAI-16807: a bulk edit made each search compare all their words with every stem."""
    _copy(reg.db)
    ids = [f"dec_{i:012x}" for i in range(1, 26)]
    for object_id in ids:
        counting._change(reg, object_id, body="Release the gauge.")
    _write(reg.db, f"DELETE FROM {search_words.WORDS} WHERE object_id = ?", (ids[4],))  # noqa: S608
    monkeypatch.setattr(search_postings, "_READ_AT_ONCE", 5)
    _wait_for_side_reads(monkeypatch)
    reads = _word_reads(monkeypatch)
    for split, aside in ((26, 0), (25, 13)):
        monkeypatch.setattr(search_postings, "_SPLIT", split)
        reads.clear()
        with reg.db.reader() as reader, reader.transaction(snapshot=True):
            _find(reader, STEMS)
            assert sum(len(read) for db, read in reads if db is not reader) == aside
        # Each is read once.
        assert sorted(i for _, read in reads for i in read) == ids


def _large_counts(monkeypatch) -> list[dict[str, int]]:
    """What the database counted for the decisions whose words a search does not get."""
    counted: list[dict[str, int]] = []
    real = search_postings._count_large

    def count(db, stems, ids):
        found = real(db, stems, ids)
        assert set(found) <= set(ids)
        if ids:
            counted.append({object_id: found.get(object_id, 0) for object_id in ids})
        return found

    monkeypatch.setattr(search_postings, "_count_large", count)
    return counted


def test_the_database_counts_a_decision_of_too_many_words(reg, monkeypatch):
    _copy(reg.db)
    large, small = "dec_000000000001", "dec_000000000002"
    # Many words match both stems, and the database returns one count for them.
    counting._change(reg, large, body="absent " + " ".join(f"gauge{i}" for i in range(400)))
    counting._change(reg, small, body="Release the gauge.")
    monkeypatch.setattr(search_postings, "_MOST_WORDS", 300)
    counted = _large_counts(monkeypatch)
    _same(reg.db, ["gauge", "gau", "nothing"], 1000)
    # It takes no room, so the one after it in the same read is counted from its words.
    assert counted == [{large: 2}]


@pytest.mark.parametrize("split", [100, 2])
def test_a_search_never_gets_more_words_than_its_limit(reg, monkeypatch, split):
    """The limit falls inside a read of several decisions, in each of the two parts."""
    _copy(reg.db)
    ids = [f"dec_{i:012x}" for i in range(1, 21)]
    for n, object_id in enumerate(ids):
        counting._change(reg, object_id, body="gauge " + " ".join(f"w{i}" for i in range(n, 40)))
    monkeypatch.setattr(search_postings, "_SPLIT", split)
    monkeypatch.setattr(search_postings, "_READ_AT_ONCE", 4)
    _wait_for_side_reads(monkeypatch)
    counted = _large_counts(monkeypatch)
    got: list[tuple[RegistryDB, list[int]]] = []
    real = RegistryDB.execute

    def execute(self, sql, params=()):
        rows = real(self, sql, params)
        if "string_agg(word" in sql:
            got.append((self, [len(words) for _, _, words in rows if words is not None]))
        return rows

    monkeypatch.setattr(RegistryDB, "execute", execute)
    # One decision has about 170 characters, so a part ends within its second read or so.
    for limit in (0, 1, 400, 1999, 2000, 2001, 100_000):
        monkeypatch.setattr(search_postings, "MAX_WORDS_READ", limit)
        got.clear()
        counted.clear()
        with reg.db.reader() as reader, reader.transaction(snapshot=True):
            _find(reader, [*STEMS, "w1", "w"])
        parts: dict[RegistryDB, list[list[int]]] = {}
        for db, sizes in got:
            parts.setdefault(db, []).append(sizes)
        room = limit if split == 100 else limit // 2
        assert all(sum(map(sum, reads)) <= room for reads in parts.values())
        assert sum(len(sizes) for _, sizes in got) + sum(map(len, counted)) == len(ids)
        if limit == 2000:
            # Some decisions of one read came with their words, and the others without.
            assert any(0 < len(reads[-1]) < 4 for reads in parts.values())
            # Nothing was read after that one.
            assert all(len(sizes) == 4 for reads in parts.values() for sizes in reads[:-1])
        assert bool(counted) == (limit < 100_000)


def test_many_large_decisions_leave_the_room_to_the_others(reg, monkeypatch):
    _copy(reg.db)
    ids = [f"dec_{i:012x}" for i in range(1, 8)]
    for object_id in ids[:-1]:
        counting._change(reg, object_id, body="gauge " + " ".join(f"w{i}" for i in range(60)))
    counting._change(reg, ids[-1], body="Release the gauge.")
    monkeypatch.setattr(search_postings, "_MOST_WORDS", 50)
    monkeypatch.setattr(search_postings, "_READ_AT_ONCE", 2)
    monkeypatch.setattr(search_postings, "MAX_WORDS_READ", 200)
    counted = _large_counts(monkeypatch)
    _same(reg.db, [*STEMS, "w1", "w"], 1000)
    assert [sorted(part) for part in counted] == [ids[:-1]]


def _plan_nodes(node: dict, above: dict | None = None) -> Iterator[tuple[dict, dict | None]]:
    """Each node of a query plan, with the node directly above it."""
    yield node, above
    for below in node.get("Plans", ()):
        yield from _plan_nodes(below, node)


def test_the_database_looks_up_each_large_decision_and_stem_once(reg, monkeypatch):
    """With an EXISTS, PostgreSQL could read all words of the index and join them."""
    _copy(reg.db)
    large = "dec_000000000001"
    counting._change(reg, large, body=" ".join(f"gauge{i}" for i in range(400)))
    asked = []
    real = RegistryDB.execute

    def execute(self, sql, params=()):
        if "starts_with(w.word" in sql:
            asked.append((sql, params))
        return real(self, sql, params)

    with reg.db.reader() as reader, reader.transaction(snapshot=True):
        monkeypatch.setattr(RegistryDB, "execute", execute)
        # Many words match both stems.
        assert search_postings._count_large(reader, ["gauge", "gau", "nothing"], [large]) == {
            large: 2
        }
        monkeypatch.undo()
        # A planner that avoids this kind of join still has no other way.
        reader.execute("SET LOCAL enable_nestloop = off")
        [(sql, params)] = asked
        [([explained],)] = reader.execute("EXPLAIN (FORMAT JSON) " + sql, params)
    nodes = list(_plan_nodes(explained["Plan"]))
    # A bitmap scan collects every matching word before the limit applies.
    assert not [node for node, _ in nodes if node["Node Type"].startswith("Bitmap")]
    # Only one node reads the word index, and the limit stops it at the first match.
    [(read, above)] = [
        (node, above) for node, above in nodes if node.get("Relation Name") == search_words.WORDS
    ]
    assert read["Node Type"] in ("Index Scan", "Index Only Scan")
    assert above is not None and above["Node Type"] == "Limit"
    for condition in ("object_id = i.i", "word >= s.a", "word <= s.b"):
        assert condition in read["Index Cond"]


def test_a_truncate_that_waits_does_not_hold_up_a_side_read(reg, monkeypatch):
    """The search has the lock that the TRUNCATE waits for, and must not wait behind it."""
    _copy(reg.db)
    for i in range(1, 5):
        counting._change(reg, f"dec_{i:012x}", body="Release the gauge.")
    monkeypatch.setattr(search_postings, "_SPLIT", 2)
    _wait_for_side_reads(monkeypatch)
    reads = _word_reads(monkeypatch)
    real = search_postings._count_now

    with closing(psycopg.connect(reg.db._url, autocommit=True)) as other:
        truncate = threading.Thread(
            target=other.execute, args=(f"TRUNCATE {search_words.WORDS}",), daemon=True
        )

        def count(db, stems, ids, side):
            # After the search took its lock, and before the side read.
            truncate.start()
            waiting = f"SELECT 1 FROM pg_locks WHERE pid = {other.info.backend_pid} AND NOT granted"
            until = time.monotonic() + 30
            while not reg.db.execute(waiting):
                assert time.monotonic() < until
                time.sleep(0.01)
            return real(db, stems, ids, side)

        monkeypatch.setattr(search_postings, "_count_now", count)
        with (
            reg.db.reader(deadline=time.monotonic() + 20) as reader,
            reader.transaction(snapshot=True),
        ):
            _find(reader, STEMS)
            assert truncate.is_alive()
            # Both halves were read on the search's own connection.
            assert [db is reader for db, _ in reads] == [True, True]
        truncate.join(30)
        assert not truncate.is_alive()


def test_a_repeated_side_read_has_only_the_room_that_is_left(reg, monkeypatch):
    _copy(reg.db)
    for i in range(1, 21):
        body = "gauge " + " ".join(f"w{n}" for n in range(40))
        counting._change(reg, f"dec_{i:012x}", body=body)
    monkeypatch.setattr(search_postings, "_SPLIT", 2)
    monkeypatch.setattr(search_postings, "_READ_AT_ONCE", 4)
    # Enough for all, but not for reading one batch twice.
    whole = 0
    real = RegistryDB.execute
    got: list[tuple[RegistryDB, int]] = []
    fail = False

    def execute(self, sql, params=()):
        if "string_agg(word" in sql:
            if fail and self is not reader and any(db is self for db, _ in got):
                raise RuntimeError("the connection is gone")
            rows = real(self, sql, params)
            got.append((self, sum(len(words or "") for _, _, words in rows)))
            return rows
        return real(self, sql, params)

    monkeypatch.setattr(RegistryDB, "execute", execute)
    _wait_for_side_reads(monkeypatch)
    for fail in (False, True):
        with reg.db.reader() as reader, reader.transaction(snapshot=True):
            _find(reader, [*STEMS, "w1", "w"])
            total = sum(size for _, size in got)
            if not fail:
                whole = total
                monkeypatch.setattr(search_postings, "MAX_WORDS_READ", whole + 2)
                got.clear()
                continue
            # The side read got one batch before it failed.
            assert len([1 for db, _ in got if db is not reader]) == 1
            assert total <= whole + 2


def test_a_stem_matches_only_the_start_of_a_changed_word(reg, monkeypatch):
    _copy(reg.db)
    counting._change(reg, FIRST, body="Regauge the prerelease, 9lives and gauges.")
    for most in (5000, 0):
        monkeypatch.setattr(search_postings, "_MOST_WORDS", most)
        for stem in ("gauge", "release", "lives", "9", "regauge", "s"):
            _same(reg.db, [stem], 1000)


def test_a_search_older_than_the_copy_uses_the_database(reg):
    with reg.db.reader() as before, before.transaction(snapshot=True):
        assert before.execute("SELECT COUNT(*) FROM registry_decisions") == [(60,)]
        CHANGES["index rows deleted"](reg)
        copy = _copy_beside(reg.db, before)
        _same_here(before, STEMS, 10, "snapshot")
        assert not copy.spent
    _same(reg.db, STEMS, 10)


def _copy_beside(db: RegistryDB, reader: RegistryDB) -> Copy:
    assert reader.wording_cache_key is db
    return _copy(db)


def test_writes_open_while_the_copy_is_read_are_counted_once_they_commit(reg):
    import psycopg

    with (
        closing(psycopg.connect(reg.db._url)) as early,
        closing(psycopg.connect(reg.db._url)) as late,
    ):
        early.execute(f"DELETE FROM {search_words.WORDS} WHERE object_id = %s", (FIRST,))  # noqa: S608
        late.execute(
            f"INSERT INTO {search_words.WORDS} (object_id, word) VALUES ('dec_late', 'audit')"  # noqa: S608
        )
        _copy(reg.db)
        _same(reg.db, STEMS, 5)
        with reg.db.reader() as reader, reader.transaction(snapshot=True):
            _same_here(reader, STEMS, 1000)
            late.commit()
            # This snapshot does not see it. A newer one does.
            _same_here(reader, STEMS, 1000)
            _same(reg.db, STEMS, 1000)
            early.commit()
            _same(reg.db, STEMS, 1000)
            _same_here(reader, STEMS, 1000)


def test_a_rolled_back_write_changes_nothing(reg):
    copy = _copy(reg.db)
    with pytest.raises(RuntimeError), reg.db.transaction():
        CHANGES["index rows deleted"](reg)
        raise RuntimeError
    with reg.db.reader() as reader, reader.transaction(snapshot=True):
        assert copy.check(reader) == ("", [])


def _age(reg: Registry, seconds: float) -> None:
    reg.db.execute("UPDATE registry_search_changes SET changed_at = changed_at - ?", (seconds,))


DAY = search_postings.KEEP_CHANGES_SECONDS


def _resolved(reg: Registry) -> None:
    """Wait for writes open anywhere on the server: a copy counts from the oldest of them."""
    newest = "(SELECT xid FROM registry_search_changes ORDER BY xid DESC LIMIT 1)"
    for _ in range(3000):
        if reg.db.execute(f"SELECT pg_snapshot_xmin(pg_current_snapshot()) > {newest}")[0][0]:  # noqa: S608
            return
        time.sleep(0.01)
    raise AssertionError("a write stayed open")


def test_pruning_refuses_only_a_copy_that_needed_the_rows(reg, monkeypatch):
    monkeypatch.setattr(search_postings, "_PRUNE_BATCH", 7)
    _age(reg, DAY + 60)
    _resolved(reg)
    copy = _copy(reg.db)
    # Every pruned change is in the copy.
    assert search_postings.prune(reg.db, time.time()) == 60
    _same(reg.db, STEMS, 10)
    CHANGES["index rows deleted"](reg)
    # Fresh rows stay.
    assert search_postings.prune(reg.db, time.time()) == 0
    _same(reg.db, STEMS, 10)
    _age(reg, DAY + 60)
    with reg.db.reader() as reader, reader.transaction(snapshot=True):
        _same_here(reader, STEMS, 10)
        assert search_words.catch_up(reg.db)["indexed"] == 0
        assert reg.db.execute("SELECT COUNT(*) FROM registry_search_changes") == [(0,)]
        # The older snapshot still has the row and the former floor.
        _same_here(reader, STEMS, 10)
    _same(reg.db, STEMS, 10, "pruned")
    assert copy.spent == "pruned"
    CHANGES["one word changed"](reg)
    _resolved(reg)
    _copy(reg.db)
    _same(reg.db, STEMS, 10)


def test_a_change_that_commits_after_a_day_is_not_lost_to_pruning(reg):
    import psycopg

    with closing(psycopg.connect(reg.db._url)) as slow:
        slow.execute(f"DELETE FROM {search_words.WORDS} WHERE object_id = %s", (FIRST,))  # noqa: S608
        slow.execute(
            "UPDATE registry_search_changes SET changed_at = 1 WHERE object_id = %s", (FIRST,)
        )
        _copy(reg.db)
        # A newer change is pruned first, while the old one is still open.
        search_postings.prune(reg.db, time.time())
        _same(reg.db, STEMS, 10)
        slow.commit()
    _same(reg.db, STEMS, 10)
    assert search_postings.prune(reg.db, time.time()) >= 1
    _same(reg.db, STEMS, 10, "pruned")


@pytest.mark.parametrize("how", ["truncated", "not tracked for a while", "trigger missing"])
def test_a_change_that_was_not_recorded_refuses_the_copy(reg, how):
    copy = _copy(reg.db)
    words = search_words.WORDS
    if how == "truncated":
        reg.db.execute(f"TRUNCATE {words}")
    elif how == "trigger missing":
        reg.db.execute(f"DROP TRIGGER {words}_deleted ON {words}")
    else:
        reg.db.execute(f"ALTER TABLE {words} DISABLE TRIGGER USER")
        CHANGES["index rows deleted"](reg)
        for name, _, _ in search_postings._TRIGGERS:
            reg.db.execute(f"ALTER TABLE {words} ENABLE ALWAYS TRIGGER {words}_{name}")
    _same(reg.db, STEMS, 10, "tracking")
    assert copy.spent == "tracking"
    if how == "trigger missing":
        with pytest.raises(search_postings._Untracked):
            _copy(reg.db)
    else:
        _copy(reg.db)
        _same(reg.db, STEMS, 10)


def test_a_truncate_that_an_older_search_cannot_see_refuses_the_copy(reg):
    """The search's snapshot is from before it, and yet the SQL finds an empty table."""
    _copy(reg.db)
    with reg.db.reader() as reader, reader.transaction(snapshot=True):
        assert reader.execute("SELECT COUNT(*) FROM registry_decisions") == [(60,)]
        reg.db.execute(f"TRUNCATE {search_words.WORDS}")
        assert _by_sql(reader, STEMS, 10) == ({}, 0)
        _same_here(reader, STEMS, 10, "tracking")


def test_a_truncate_waits_for_a_search_that_uses_the_copy(reg):
    _copy(reg.db)
    with (
        closing(psycopg.connect(reg.db._url, autocommit=True)) as other,
        reg.db.reader() as reader,
        reader.transaction(snapshot=True),
    ):
        _same_here(reader, STEMS, 10)
        other.execute("SET lock_timeout = 50")
        with pytest.raises(psycopg.errors.LockNotAvailable):
            other.execute(f"TRUNCATE {search_words.WORDS}")
        _same_here(reader, STEMS, 10)


def test_too_many_equal_matches_are_left_to_the_database(reg, monkeypatch):
    before = counting._answers(reg)
    copy = _copy(reg.db)
    monkeypatch.setattr(search_postings, "MAX_FOUND", 59)
    monkeypatch.setattr(Copy, "_id", lambda self, n: pytest.fail("a match was read"))
    _same(reg.db, ["audit"], 1, "ties")
    monkeypatch.undo()
    monkeypatch.setattr(search_postings, "MAX_FOUND", 60)
    _same(reg.db, ["audit"], 1)
    assert counting._answers(reg) == before and not copy.spent


def test_a_long_match_stops_at_the_deadline(reg):
    from mira.registry.db import DecisionSearchTimeout

    copy = _copy(reg.db)
    asked = []

    def check() -> None:
        asked.append(1)
        if len(asked) == 3:
            raise DecisionSearchTimeout

    with pytest.raises(DecisionSearchTimeout):
        copy.best(["a", "r", "q"], 10, [], {}, check)


def test_a_session_that_replays_rows_is_recorded_too(reg):
    _copy(reg.db)
    with reg.db.transaction():
        reg.db.execute("SET LOCAL session_replication_role = replica")
        CHANGES["index rows deleted"](reg)
    _same(reg.db, STEMS, 10)


def test_the_switch_works_in_each_snapshot_without_a_restart(reg):
    copy = _copy(reg.db)

    def switch(value: int) -> None:
        reg.db.execute(
            "UPDATE registry_split_state SET value = ? WHERE name = 'search_memory_enabled'",
            (value,),
        )

    switch(0)
    _same(reg.db, STEMS, 10, "disabled")
    switch(1)
    _same(reg.db, STEMS, 10)
    assert not copy.spent
    reg.db.execute("DELETE FROM registry_split_state WHERE name = 'search_memory_enabled'")
    _same(reg.db, STEMS, 10)
    # The command in docs/decision-search.md.
    reg.db.execute(
        "INSERT INTO registry_split_state (name, value) VALUES ('search_memory_enabled', 0) "
        "ON CONFLICT (name) DO UPDATE SET value = excluded.value"
    )
    _same(reg.db, STEMS, 10, "disabled")


@pytest.mark.parametrize("change_log", [True, False])
def test_without_the_switch_row_only_a_missing_change_log_stops_a_build(
    reg, monkeypatch, change_log
):
    reg.db.execute("DELETE FROM registry_split_state WHERE name = 'search_memory_enabled'")
    if not change_log:  # As migration 049 leaves PostgreSQL 12.
        reg.db.execute(f"DROP FUNCTION {search_postings._NOTE} CASCADE")
        reg.db.execute("DROP TABLE registry_search_changes, registry_search_memory")
    keeper = search_postings._KEEPERS[reg.db] = Keeper(reg.db)
    builds = _counted_builds(keeper, monkeypatch)
    keeper.step(0.0)
    assert len(builds) == change_log
    _same(reg.db, STEMS, 10, *(() if change_log else ("untracked",)))


def test_a_failed_probe_leaves_the_search_working(reg, caplog):
    before = counting._answers(reg)
    _copy(reg.db)
    reg.db.execute("DROP TABLE registry_search_changes CASCADE")
    with _matchers(caplog) as seen:
        assert counting._answers(reg) == before
    assert "sql reason=error" in seen


def test_a_copy_that_cannot_be_read_leaves_the_search_working(reg, monkeypatch, caplog):
    before = counting._answers(reg)
    _copy(reg.db)
    monkeypatch.setattr(Copy, "_holders", lambda self, stem, check: self._map[0].missing)
    with _matchers(caplog) as seen:
        assert counting._answers(reg) == before
    assert "sql reason=error" in seen


def test_a_probe_that_runs_out_of_time_ends_the_search(reg, monkeypatch):
    import psycopg

    _copy(reg.db)

    def slow(self, db):
        db._conn.execute("SET LOCAL statement_timeout = 20")
        db.execute("SELECT pg_sleep(5)")

    monkeypatch.setattr(Copy, "check", slow)
    with (
        pytest.raises(psycopg.errors.QueryCanceled),
        reg.db.reader() as reader,
        reader.transaction(snapshot=True),
    ):
        search_postings.find(reader, STEMS, 10)


def test_a_query_word_the_index_cannot_hold_uses_the_database(reg):
    _copy(reg.db)
    _same(reg.db, ["caf\u00e9"], 10, "words")
    _same(reg.db, ["z" * 48, "9"], 10)


@pytest.mark.parametrize("reg", [b for b in BACKENDS if b.id != "postgres"], indirect=True)
def test_other_databases_never_look_for_a_copy(reg, monkeypatch, caplog):
    seen = counting._sql(monkeypatch)
    search_postings.start(reg.db)()
    with _matchers(caplog) as matchers:
        assert counting._answers(reg)
    search_words.catch_up(reg.db)
    assert set(matchers) == {"sql reason=scope"}
    assert not any("registry_search_c" in sql or "pg_" in sql for sql in seen)
    names = "registry_search_changes", "registry_search_copies", "search_memory_enabled"
    assert not reg.db.execute("SELECT 1 FROM registry_split_state WHERE name = ?", names[2:])


# ── building, dropping and replacing ──────────────────────────────────


def _settle(keeper: Keeper, now: float) -> None:
    """Two polls: one may drop the copy, the next may build."""
    keeper.step(now)
    keeper.step(now)


def test_the_builder_process_and_a_second_server(reg):
    keeper = search_postings._KEEPERS[reg.db] = Keeper(reg.db)
    _same(reg.db, STEMS, 10, "loading")
    keeper.step(0.0)
    assert (keeper.copy.decisions, keeper.copy.spent) == (60, "")
    _same(reg.db, STEMS, 10)
    other = Registry(RegistryDB(url=reg.db._url))
    try:
        _copy(other.db)
        counting._change(other, FIRST, body="Nothing in common.", title="Other")
        counting._add(reg, 100)
        for db in (reg.db, other.db):
            _same(db, STEMS, 10)
            _same(db, STEMS, 1000)
    finally:
        other.db.close()


def _touch(reg: Registry, count: int, offset: int = 0) -> None:
    reg.db.execute(
        f"INSERT INTO {search_words.WORDS} (object_id, word) "  # noqa: S608
        "SELECT 'dec_bulk' || n, 'audit' FROM generate_series(?::int, ?::int) AS n",
        (offset, offset + count - 1),
    )


def test_an_overflow_waits_for_quiet_and_then_builds_once(reg, monkeypatch):
    monkeypatch.setattr(search_postings, "MAX_CHANGED", 50)
    keeper = search_postings._KEEPERS[reg.db] = Keeper(reg.db)
    keeper.step(0.0)
    keeper.step(1.0)
    first = keeper.copy
    _touch(reg, 49)
    _same(reg.db, STEMS, 10)
    _touch(reg, 1, 49)
    _same(reg.db, STEMS, 10, "overflow")
    # Found without a search, too.
    first.spent = ""
    keeper.step(100.0)
    assert (keeper.copy, keeper.reason) == (None, "overflow")
    _touch(reg, 1, 50)
    keeper.step(120.0)
    keeper.step(149.0)
    _same(reg.db, STEMS, 10, "overflow")
    del first
    keeper.step(150.0)
    assert keeper.copy is not None
    _same(reg.db, STEMS, 1000)


def test_writes_that_never_stop_delay_a_new_copy_only_so_long(reg, monkeypatch):
    monkeypatch.setattr(search_postings, "MAX_CHANGED", 50)
    keeper = search_postings._KEEPERS[reg.db] = Keeper(reg.db)
    keeper.step(0.0)
    keeper.step(1.0)
    search_words.reindex(
        reg.db, [r[0] for r in reg.db.execute("SELECT id FROM registry_decisions")]
    )
    builds = []
    build = keeper._build
    monkeypatch.setattr(keeper, "_build", lambda: builds.append(now) or build())
    now = 0.0
    for now in range(10, 700, 10):
        _touch(reg, 10, now)
        keeper.step(float(now))
        _same(reg.db, STEMS, 10, "exact" if keeper.copy else "overflow")
    assert builds[0] == 310
    # That copy overflowed as well, so there is another once the writes settle.
    _settle(keeper, 2000.0)
    _settle(keeper, 2031.0)
    assert keeper.copy is not None
    _same(reg.db, STEMS, 1000)


def test_an_import_in_bulk_through_the_registry(reg, monkeypatch):
    monkeypatch.setattr(search_postings, "MAX_CHANGED", 20)
    keeper = search_postings._KEEPERS[reg.db] = Keeper(reg.db)
    keeper.step(0.0)
    keeper.step(1.0)
    for i in range(200, 230):
        counting._add(reg, i)
    ours = counting._answers(reg)
    _settle(keeper, 10.0)
    _settle(keeper, 41.0)
    assert keeper.copy is not None
    assert counting._answers(reg) == ours
    _same(reg.db, STEMS, 10)


def _counted_builds(keeper: Keeper, monkeypatch) -> list[int]:
    builds: list[int] = []
    build = keeper._build
    monkeypatch.setattr(keeper, "_build", lambda: builds.append(1) or build())
    return builds


def test_no_copy_is_built_that_pruning_already_refuses(reg, monkeypatch):
    keeper = search_postings._KEEPERS[reg.db] = Keeper(reg.db)
    builds = _counted_builds(keeper, monkeypatch)
    # As after a dump is restored into a new server.
    reg.db.execute("UPDATE registry_search_memory SET pruned = '900000000000'")
    for now in range(0, 2000, 100):
        keeper.step(float(now))
        _same(reg.db, STEMS, 10, "pruned")
    assert not builds
    reg.db.execute("UPDATE registry_search_memory SET pruned = '0'")
    keeper.step(2000.0)
    assert len(builds) == 1
    _same(reg.db, STEMS, 10)


def test_a_copy_refused_at_its_first_check_is_not_replaced_at_once(reg, monkeypatch):
    monkeypatch.setattr(search_postings, "MAX_CHANGED", 50)
    # Changes by transactions this server has not reached, also from a dump.
    reg.db.execute(
        "INSERT INTO registry_search_changes SELECT '900000000000', 'dec_' || n, "
        "EXTRACT(EPOCH FROM now()) FROM generate_series(1, 60) AS n"
    )
    keeper = search_postings._KEEPERS[reg.db] = Keeper(reg.db)
    builds = _counted_builds(keeper, monkeypatch)
    for now in range(0, 600, 5):
        keeper.step(float(now))
    assert len(builds) == 2
    _same(reg.db, STEMS, 10, "overflow")


BROKEN = {
    "untracked": (
        f"ALTER TABLE {search_words.WORDS} DISABLE TRIGGER {search_words.WORDS}_deleted",
        f"ALTER TABLE {search_words.WORDS} ENABLE ALWAYS TRIGGER {search_words.WORDS}_deleted",
    ),
    "error": (
        "ALTER TABLE registry_search_copies RENAME TO moved",
        "ALTER TABLE moved RENAME TO registry_search_copies",
    ),
}


@pytest.mark.parametrize("reason", BROKEN)
def test_a_build_that_can_work_later_is_tried_again(reg, monkeypatch, caplog, reason):
    broken, repaired = BROKEN[reason]
    keeper = search_postings._KEEPERS[reg.db] = Keeper(reg.db)
    builds = _counted_builds(keeper, monkeypatch)
    reg.db.execute(broken)
    keeper.step(0.0)
    assert f"Decision word copy not built: {reason}" in caplog.messages
    _same(reg.db, STEMS, 10, reason)
    reg.db.execute(repaired)
    keeper.step(search_postings.RETRY_SECONDS - 1)
    assert len(builds) == 1
    keeper.step(search_postings.RETRY_SECONDS)
    assert len(builds) == 2
    _same(reg.db, STEMS, 10)


def test_an_unsupported_sort_order_starts_one_builder_only(monkeypatch, caplog):
    monkeypatch.setattr(search_postings, "memory_use", lambda: (0, 6 * GIB))
    search_words._filled_cache.clear()
    search_words._ready_cache.clear()
    started = []
    popen = search_postings.subprocess.Popen
    monkeypatch.setattr(
        search_postings.subprocess,
        "Popen",
        lambda args, **kw: started.append(args) or popen(args, **kw),
    )
    icu = "TEMPLATE template0 LOCALE_PROVIDER icu ICU_LOCALE 'en' LOCALE 'C'"
    switch = "UPDATE registry_split_state SET value = ? WHERE name = 'search_memory_enabled'"
    with rp.policy(), fresh_database("postgres", icu) as url:
        found = Registry(RegistryDB(url=url))
        try:
            for i in range(5):
                counting._add(found, i)
            keeper = search_postings._KEEPERS[found.db] = Keeper(found.db)
            keeper.step(0.0)
            assert "Decision word copy not built: sort_order" in caplog.messages
            for now in range(100, 2000, 100):
                keeper.step(float(now))
                _same(found.db, STEMS, 10, "sort_order")
            # Also after the switch was off for a while.
            for value, reason in ((0, "disabled"), (1, "sort_order")):
                found.db.execute(switch, (value,))
                keeper.step(5000.0)
                assert keeper.reason == reason
            assert len(started) == 1
        finally:
            found.db.close()


def test_a_reader_keeps_the_old_copy_and_a_third_waits(reg):
    keeper = search_postings._KEEPERS[reg.db] = Keeper(reg.db)
    keeper.step(0.0)
    reading = keeper.copy
    reading.spent = "tracking"
    _settle(keeper, 10.0)
    assert keeper.copy is None
    assert reading._holders("audit", lambda: None).bit_count() == 60
    del reading
    keeper.step(20.0)
    assert keeper.copy is not None


def test_memory_limits(reg, monkeypatch):
    keeper = search_postings._KEEPERS[reg.db] = Keeper(reg.db)
    for use in (None, (6 * GIB, 6 * GIB), (5.5 * GIB, 6 * GIB)):
        monkeypatch.setattr(search_postings, "memory_use", lambda use=use: use)
        keeper.step(0.0)
        _same(reg.db, STEMS, 10, "memory_limit")
    monkeypatch.setattr(search_postings, "memory_use", lambda: (0, 6 * GIB))
    keeper.step(0.0)
    _same(reg.db, STEMS, 10)
    monkeypatch.setattr(search_postings, "memory_use", lambda: (6 * GIB, 6 * GIB))
    keeper.step(0.0)
    _same(reg.db, STEMS, 10, "memory_limit")
    monkeypatch.setattr(search_postings, "MAX_COPY", 100)
    with pytest.raises(search_postings._TooLarge):
        _copy(reg.db)


def test_a_build_ends_when_memory_runs_out_or_the_server_stops(reg, monkeypatch):
    keeper = Keeper(reg.db)
    uses = iter([(0, 6 * GIB)])
    monkeypatch.setattr(search_postings, "memory_use", lambda: next(uses, None))
    keeper.step(0.0)
    assert (keeper.copy, keeper.reason) == (None, "memory_limit")
    monkeypatch.setattr(search_postings, "memory_use", lambda: (0, 6 * GIB))
    # A failed build is not tried again at once.
    keeper.step(10.0)
    assert keeper.copy is None
    keeper.stopping.set()
    keeper.step(1000.0)
    assert (keeper.copy, keeper.reason) == (None, "loading")


@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize("version", [1, 2])
def test_the_container_limit_is_read(tmp_path, monkeypatch, version, nested):
    real = search_postings.Path
    moved = {"/sys/fs/cgroup": tmp_path, "/proc/self/cgroup": tmp_path / "own"}
    monkeypatch.setattr(search_postings, "Path", lambda p: moved.get(p) or real(p))
    line = "0::/a/b" if version == 2 else "5:cpu:/x\n4:memory:/a/b"
    (tmp_path / "own").write_text(line + "\n")
    machine = search_postings.memory_use()
    assert machine is None or machine[0] > 0
    base = tmp_path if version == 2 else tmp_path / "memory"
    names = (
        ("memory.max", "memory.current", "inactive_file")
        if version == 2
        else ("memory.limit_in_bytes", "memory.usage_in_bytes", "total_inactive_file")
    )

    def group(folder: Path, limit: int | str, used: int) -> None:
        folder.mkdir(parents=True, exist_ok=True)
        (folder / names[0]).write_text(f"{limit}\n")
        (folder / names[1]).write_text(f"{used}\n")
        (folder / "memory.stat").write_text(f"other 5\n{names[2]} {GIB}\n")

    if not nested:
        # The path is the host's and is not here.
        group(base, 4 * GIB, 2 * GIB)
        assert search_postings.memory_use() == (GIB, 3 * GIB)
        group(base, 16 * GIB, 3 * GIB)
        assert search_postings.memory_use() == (2 * GIB, 6 * GIB)
        return
    group(base, "max" if version == 2 else 2**63 - 4096, 90 * GIB)
    group(base / "a" / "b", 16 * GIB, 3 * GIB)
    assert search_postings.memory_use() == (2 * GIB, 6 * GIB)
    # The group around it has less room.
    group(base / "a", 8 * GIB, 6 * GIB)
    assert search_postings.memory_use() == (5 * GIB, 6 * GIB)
    # Other services there use more than 6 GiB, with much left.
    group(base / "a", 64 * GIB, 11 * GIB)
    assert search_postings.memory_use() == (2 * GIB, 6 * GIB)
    # The own group has no limit.
    group(base / "a" / "b", "max" if version == 2 else 2**63 - 4096, 3 * GIB)
    assert search_postings.memory_use() == (2 * GIB, 6 * GIB)
    group(base / "a" / "b", "max" if version == 2 else 2**63 - 4096, 8 * GIB)
    assert search_postings.memory_use() == (7 * GIB, 6 * GIB)


async def test_the_server_starts_and_stops_it(reg, monkeypatch):
    monkeypatch.setattr(search_postings, "POLL_SECONDS", 0.01)
    monkeypatch.setattr(registry_pkg, "get_registry", lambda create=True: reg)
    built = threading.Event()

    async def jobs(*_args):
        import asyncio

        for _ in range(3000):
            if search_postings._KEEPERS[reg.db].copy is not None:
                built.set()
                return
            await asyncio.sleep(0.01)

    monkeypatch.setattr(registry_pkg, "_run_registry_jobs", jobs)
    await registry_pkg._run_server_jobs(1.0, 1.0)
    assert built.is_set()
    keeper = search_postings._KEEPERS[reg.db]
    assert keeper.copy is None and not keeper.thread.is_alive()


def test_no_address_reaches_the_command_line(reg, monkeypatch):
    asked = []
    popen = search_postings.subprocess.Popen
    monkeypatch.setattr(
        search_postings.subprocess,
        "Popen",
        lambda args, **kw: asked.append(args) or popen(args, **kw),
    )
    Keeper(reg.db).step(0.0)
    assert asked and not any("postgres" in part for part in asked[0])
    assert Path(asked[0][0]).name.startswith("python")
