"""Decision searches and reads by id answer within a firm budget (HAI-15663).

Word searches read the word index (``search_words``) instead of scanning every
decision's text, and reads by id use their own pooled read connections, so
neither waits on a write, an import or the agent network.
"""

from __future__ import annotations

import asyncio
import threading
import time
from contextlib import ExitStack

import pytest

from mira.registry import Actor, mcp, mcp_limits, search_rank, search_words, set_registry
from mira.registry import service as registry_service
from mira.registry.db import RegistryDB
from mira.registry.service import Registry
from mira.registry.wording import Viewer
from tests import decision_search_corpus as corpus
from tests import registry_policy as rp
from tests.server_db import BACKENDS, fresh_database

AGENT = Actor("agent", rp.READER_SUB, model="m")
HUMAN = Actor("human", corpus.PERSON)
# A production-sized corpus for the budget tests, in decisions.
CORPUS_SIZE = 20_000
SEARCH_BUDGET = 1.0
TICKET_READ_BUDGET = 0.5
ID_READ_BUDGET = 0.2
LONG_QUERY = (
    "decision searches and reads by id must return within a firm budget every time for agents"
)


def _registry(stack: ExitStack, backend: str, tmp_path) -> Registry:
    connection = (
        {"path": str(tmp_path / "registry.db")}
        if backend == "sqlite"
        else {"url": stack.enter_context(fresh_database(backend))}
    )
    reg = Registry(RegistryDB(**connection))
    stack.callback(reg.db.close)
    set_registry(reg)
    stack.callback(set_registry, None)
    stack.enter_context(rp.policy())
    return reg


def _search(query: str, **extra) -> list[str]:
    result = asyncio.run(mcp.call_tool("search_decisions", {"query": query, **extra}, AGENT))
    return [row["id"] for row in result["items"]]


def _scanned(reg: Registry, monkeypatch, query: str, **extra) -> list[str]:
    """The same search with the word index switched off: the former scan."""
    with monkeypatch.context() as patch:
        patch.setattr(search_words, "ready", lambda db: False)
        return _search(query, **extra)


@pytest.mark.parametrize("backend", BACKENDS)
def test_a_fresh_registry_searches_the_word_index_with_the_same_results(
    backend, tmp_path, monkeypatch
):
    with ExitStack() as stack:
        reg = _registry(stack, backend, tmp_path)
        assert search_words.ready(reg.db)
        corpus.seed(reg, fillers=300)
        for query, _key in corpus.QUERIES:
            indexed = _search(query, limit=10)
            assert indexed == _scanned(reg, monkeypatch, query, limit=10), query
        assert _search(LONG_QUERY, limit=10)


@pytest.mark.parametrize("backend", BACKENDS)
def test_a_write_reindexes_its_words_in_the_same_transaction(backend, tmp_path):
    with ExitStack() as stack:
        reg = _registry(stack, backend, tmp_path)
        corpus.seed(reg, fillers=20)
        record_id = reg.db.execute(
            "SELECT id FROM registry_decisions WHERE wording_source = 'bot_steering' "
            "ORDER BY id LIMIT 1"
        )[0][0]
        record = reg.get(record_id)
        old_word = corpus.filler(1)[0][0].split()[0].lower()
        record.update(
            title="Ship quarterly zeppelins",
            summary="Zeppelins ship each quarter.",
            body="Zeppelins ship each quarter.",
            plain_title="Ship quarterly zeppelins",
            plain_summary="Zeppelins ship each quarter.",
        )
        with reg.db.transaction():
            reg._write(record)
        assert _search("quarterly zeppelins") == [record_id]
        words = {
            row[0]
            for row in reg.db.execute(
                f"SELECT word FROM {search_words.WORDS} WHERE object_id = ?", (record_id,)
            )
        }
        assert words == {"ship", "quarterly", "zeppelins", "each", "quarter"}
        assert old_word not in words


@pytest.mark.parametrize("backend", BACKENDS)
def test_words_only_in_text_the_viewer_may_not_read_never_match(backend, tmp_path):
    with ExitStack() as stack:
        reg = _registry(stack, backend, tmp_path)
        with reg.db.transaction():
            row = reg._blank("decision", HUMAN)
            row.update(
                title="Quokka rollout stays private",
                summary="Typed by a person.",
                body="Typed by a person.",
                plain_title="Rollout plan is private",
                plain_summary="A person's plan for a rollout.",
                wording_source="hand_typed",
                typed_by=corpus.PERSON,
                author_kind="human",
                authority_tier="explicit_human",
            )
            reg._write(row, insert=True)
        assert _search("quokka") == []
        assert _search("rollout private") == [row["id"]]


@pytest.mark.parametrize("backend", BACKENDS)
def test_the_registry_jobs_index_rows_written_without_the_index(backend, tmp_path):
    with ExitStack() as stack:
        reg = _registry(stack, backend, tmp_path)
        ids = corpus.seed(reg, fillers=50)
        # As after the table split or an older release's writes: no index rows.
        reg.db.execute(f"DELETE FROM {search_words.WORDS}")
        reg.db.execute(f"DELETE FROM {search_words.DOCS}")
        reg.db.execute("DELETE FROM registry_split_state WHERE name = ?", (search_words.READY,))
        search_words._ready_cache.clear()
        assert not search_words.ready(reg.db)
        # Until the backfill completes, searches scan as before.
        assert ids["release"] in _search("audit image")
        done = search_words.catch_up(reg.db)
        assert done["indexed"] >= len(ids)
        assert not done["pending"]
        assert search_words.ready(reg.db)
        assert ids["release"] in _search("audit image")
        # A row whose updated_at moved is indexed again by the next pass.
        reg.db.execute(
            "UPDATE registry_decisions SET plain_title = ?, updated_at = updated_at + 1 "
            "WHERE id = ?",
            ("Zebra crossings get a release audit", ids["release"]),
        )
        assert search_words.pending(reg.db, 10) == [ids["release"]]
        assert ids["release"] in _search("zebra")
        reg.db.execute(f"DELETE FROM {search_words.WORDS} WHERE object_id = ?", (ids["release"],))
        reg.db.execute(f"DELETE FROM {search_words.DOCS} WHERE object_id = ?", (ids["release"],))
        assert ids["release"] in _search("zebra")
        assert search_words.catch_up(reg.db)["indexed"] == 1
        assert ids["release"] in _search("zebra")


VIEWERS = {
    "everything": None,
    "nobody": Viewer(frozenset()),
    "typist": Viewer(frozenset({corpus.PERSON})),
    "someone else": Viewer(frozenset({"other@example.com"})),
}


def _candidates(reg: Registry, terms: list[str], readable: str, params: list, cap: int):
    _, stale = search_words.scope_counts(reg.db, "1=1", [])
    return search_words.candidates(reg.db, terms, "1=1", [], readable, params, cap, stale=stale)


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize("cause", ["changed", "never indexed"])
def test_one_read_counts_the_scope_and_finds_a_stale_row_in_it(
    backend, cause, tmp_path, monkeypatch
):
    with ExitStack() as stack:
        reg = _registry(stack, backend, tmp_path)
        row_id = corpus.seed(reg, fillers=50)["gate"]
        total = reg.db.execute("SELECT COUNT(*) FROM registry_decisions")[0][0]
        assert search_words.scope_counts(reg.db, "1=1", []) == (total, False)
        assert search_words.scope_counts(reg.db, "1=0", []) == (0, False)
        if cause == "changed":
            reg.db.execute(
                "UPDATE registry_decisions SET updated_at = updated_at + 1 WHERE id = ?", (row_id,)
            )
        else:
            reg.db.execute(f"DELETE FROM {search_words.DOCS} WHERE object_id = ?", (row_id,))
        assert search_words.scope_counts(reg.db, "1=1", []) == (total, True)
        assert search_words.scope_counts(reg.db, "id = ?", [row_id]) == (1, True)
        # A stale row outside the scope does not slow a search that cannot return it.
        assert search_words.scope_counts(reg.db, "id <> ?", [row_id]) == (total - 1, False)
        # A search reads its scope's freshness and size once.
        counts, read = [], search_words.scope_counts
        monkeypatch.setattr(
            search_words, "scope_counts", lambda *a: counts.append(read(*a)) or counts[-1]
        )
        assert _search("release audit")
        assert len(counts) == 1 and counts[0][1]


def _expected(reg: Registry, terms: list[str], viewer: Viewer | None, cap: int) -> list[tuple]:
    """The best candidates, worked out from each decision's stored text."""
    found = []
    for rid, *texts, source, typist, confidence, created in reg.db.execute(
        "SELECT id, title, summary, body, plain_title, plain_summary, wording_source, typed_by, "
        "confidence, created_at FROM registry_decisions"
    ):
        if viewer and source == "hand_typed" and typist not in viewer.identities:
            texts[:3] = ["", "", ""]
        places = {
            word: max(ranks)
            for word, ranks in search_words.word_parts(*texts).items()
            if any(word.startswith(term) for term in terms)
        }
        hits = sum(any(word.startswith(term) for word in places) for term in terms)
        if hits:
            titles = sorted(word for word, rank in places.items() if rank == 2)
            found.append((-hits, -confidence, -created, rid, sorted(places), titles))
    return [(row[3], -row[0], row[4], row[5]) for row in sorted(found)[:cap]]


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize("terms", ["short", "more than one integer's bits"])
def test_candidates_are_exactly_the_best_readable_matches(backend, terms, tmp_path):
    with ExitStack() as stack:
        reg = _registry(stack, backend, tmp_path)
        ids = corpus.seed(reg, fillers=250)
        # Stale, unindexed and hand-typed decisions, and words a stem matches twice.
        reg.db.execute(
            "UPDATE registry_decisions SET plain_title = ?, updated_at = updated_at + 1 "
            "WHERE id = ?",
            ("Release releases released audit", ids["merge"]),
        )
        for table in (search_words.WORDS, search_words.DOCS):
            reg.db.execute(f"DELETE FROM {table} WHERE object_id = ?", (ids["gate"],))
        reg.db.execute(
            "UPDATE registry_decisions SET wording_source = 'hand_typed', typed_by = ? "
            "WHERE title LIKE ?",
            (corpus.PERSON, "%1"),
        )
        wanted = search_rank.query_terms(
            "release audit page owner history imports authorized never commit"
        )
        if terms != "short":
            wanted += [f"absent{n}" for n in range(search_words._MAX_BITS)]
        for name, viewer in VIEWERS.items():
            readable, params = registry_service._search_words_readable(viewer)
            # A small cap leaves most matches unread.
            for cap in (1, 7, 60, 1000):
                got = _candidates(reg, wanted, readable, params, cap)
                assert [
                    (r["id"], r["hits"], sorted(r["words"]), sorted(r["title_words"])) for r in got
                ] == _expected(reg, wanted, viewer, cap), (name, cap)


def test_matches_in_readable_decisions_come_from_the_word_index_alone(tmp_path, monkeypatch):
    """Reading each match's row took most of a search that matched most decisions."""
    with ExitStack() as stack:
        reg = _registry(stack, "sqlite", tmp_path)
        corpus.seed(reg, fillers=50)
        plans = []
        execute = reg.db.execute

        def explained(sql, params=()):
            if "GROUP BY m.object_id" in sql:
                plans.append([row[3] for row in execute("EXPLAIN QUERY PLAN " + sql, params)])
            return execute(sql, params)

        monkeypatch.setattr(reg.db, "execute", explained)
        readable, params = registry_service._search_words_readable(VIEWERS["nobody"])
        _candidates(reg, ["page", "owner"], readable, params, 10)
        [plan] = plans
        reads = [step for step in plan if search_words.WORDS in step]
        assert reads and all("COVERING INDEX" in step for step in reads), plan
        assert not any(search_words.DOCS in step for step in plan), plan


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize(("ahead", "chunk"), [(2, 1), (2, 500), (10, 4)])
def test_hidden_words_near_the_top_never_push_out_a_readable_match(
    backend, ahead, chunk, tmp_path, monkeypatch
):
    """Decisions with hidden wording that seem to match best come first and must not crowd it."""
    with ExitStack() as stack:
        reg = _registry(stack, backend, tmp_path)
        with reg.db.transaction():
            for n in range(20):
                row = reg._blank("decision", HUMAN if n < 12 else AGENT)
                row.update(
                    title="Quokka zeppelin lantern" if n < 12 else "Quokka zeppelin",
                    plain_title="Private quokka" if n % 2 else "Private",
                    wording_source="hand_typed" if n < 12 else "bot_steering",
                    typed_by=corpus.PERSON if n < 12 else "",
                )
                reg._write(row, insert=True)
        reads = []
        read = search_words._top_matches
        monkeypatch.setattr(
            search_words, "_top_matches", lambda *a: reads.append(a[-1]) or read(*a)
        )
        monkeypatch.setattr(search_words, "_READ_AHEAD", ahead)
        monkeypatch.setattr(search_words, "_CHUNK", chunk)
        terms, caps = ["quokka", "zeppelin", "lantern"], (3, 5, 9, 50)
        for name, viewer in VIEWERS.items():
            readable, params = registry_service._search_words_readable(viewer)
            for cap in caps:
                got = _candidates(reg, terms, readable, params, cap)
                assert [(r["id"], r["hits"]) for r in got] == [
                    r[:2] for r in _expected(reg, terms, viewer, cap)
                ], (name, cap)
        # With no room to read ahead, the first read cannot settle the cut.
        widened = {n for n in reads if n not in caps and n / ahead not in caps}
        assert bool(widened) is (ahead == 2)


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize("hidden", [0, 12, 30, 230])
def test_pages_are_the_same_whatever_the_first_batch_holds(backend, hidden, tmp_path, monkeypatch):
    """Matches whose words are hidden from the reader fill part or all of the first batches."""
    typed = "quokka zeppelin lantern orchard violet harbour"
    with ExitStack() as stack:
        reg = _registry(stack, backend, tmp_path)

        def write(actor, **fields):
            row = reg._blank("decision", actor)
            row.update(fields)
            return reg._write(row, insert=True)["id"]

        with reg.db.transaction():
            write(
                HUMAN,
                title=typed,
                plain_title="A private note",
                wording_source="hand_typed",
                typed_by=corpus.PERSON,
                authority_tier="explicit_human",
            )
            # Two words in the title rank these copies of a person's words first.
            for n in range(hidden):
                write(AGENT, title=typed, plain_title=f"Copy {n}", wording_source="bot_steering")
            shown = [
                write(AGENT, title=f"Quokka zeppelin {n}", wording_source="bot_steering")
                for n in range(43)
            ]

        def pages(limit):
            out, cursor = [], None
            while True:
                args = {"query": "quokka zeppelin", "limit": limit, "cursor": cursor}
                page = asyncio.run(mcp.call_tool("search_decisions", args, AGENT))
                out.append([row["id"] for row in page["items"]])
                cursor = page["next_cursor"]
                assert page["has_more"] is (cursor is not None)
                if cursor is None:
                    return out

        loaded = []
        select = Registry._select

        def counted(self, *args, **kwargs):
            rows = select(self, *args, **kwargs)
            loaded.append(len(rows))
            return rows

        monkeypatch.setattr(Registry, "_select", counted)
        whole = [row for page in pages(200) for row in page]
        assert sorted(whole) == sorted(shown)
        for limit in (1, 5, 20):
            loaded.clear()
            got = pages(limit)
            assert [row for page in got for row in page] == whole
            assert all(len(page) == limit for page in got[:-1])
            if not hidden:
                assert max(loaded) <= 2 * limit + 10


def test_word_ranges_hold_exactly_the_words_with_that_prefix():
    low, high = search_words.word_range("time")
    words = ["tim", "time", "timeout", "time9", "timf", "timezzzz", "timea"]
    assert [w for w in words if low <= w <= high] == [
        "time",
        "timeout",
        "time9",
        "timezzzz",
        "timea",
    ]
    parts = search_words.word_parts("Fix Timeout", "a b", "timeout x", "Plain fix", "")
    assert parts["timeout"] == (2, 0)
    assert parts["fix"] == (2, 2)
    assert parts["x"] == (1, 0)


def test_unindexed_candidates_use_the_same_word_range_as_postings(tmp_path):
    with ExitStack() as stack:
        reg = _registry(stack, "sqlite", tmp_path)
        token = "a" * search_words.MAX_WORD
        row = reg._blank("decision", AGENT)
        row.update(title=token, plain_title=token)
        reg._write(row, insert=True)

        def candidates():
            return [
                (candidate["id"], candidate["hits"], candidate["title_words"])
                for candidate in _candidates(reg, [token + "extra"], "1=1", [], 10)
            ]

        expected = [(row["id"], 1, [token])]
        assert candidates() == expected
        reg.db.execute(f"DELETE FROM {search_words.DOCS} WHERE object_id = ?", (row["id"],))
        assert candidates() == expected


# ── budgets on a production-sized corpus ─────────────────────────────


@pytest.fixture(scope="module")
def big(tmp_path_factory):
    path = tmp_path_factory.mktemp("budget") / "registry.db"
    reg = Registry(RegistryDB(path=str(path)))
    with rp.policy():
        ids = corpus.seed(reg, fillers=CORPUS_SIZE)
    yield reg, ids
    reg.db.close()


@pytest.fixture
def big_reg(big):
    reg, ids = big
    set_registry(reg)
    with rp.policy():
        yield reg, ids
    set_registry(None)


def _worst(seconds_of, runs: int = 3) -> float:
    worst = 0.0
    for _ in range(runs):
        started = time.perf_counter()
        seconds_of()
        worst = max(worst, time.perf_counter() - started)
    return worst


def test_a_twelve_word_search_answers_within_its_budget(big_reg):
    reg, ids = big_reg
    assert reg.db.execute("SELECT COUNT(*) FROM registry_decisions")[0][0] >= CORPUS_SIZE
    assert len(LONG_QUERY.split()) >= 12
    assert _worst(lambda: _search(LONG_QUERY, limit=10)) < SEARCH_BUDGET


def test_current_text_is_searchable_with_stale_or_missing_postings_at_corpus_size(big_reg):
    reg, ids = big_reg
    stale, missing = ids["release"], ids["gate"]
    original = {object_id: reg.get(object_id) for object_id in (stale, missing)}
    before = _search("audit image", limit=10)
    assert stale in before
    try:
        reg.db.execute(
            "UPDATE registry_decisions SET plain_title = ?, plain_summary = '', "
            "updated_at = updated_at + 1 WHERE id = ?",
            ("Zebra quokka migration", stale),
        )
        reg.db.execute(
            "UPDATE registry_decisions SET plain_title = ? WHERE id = ?",
            ("Zebra quokka migration", missing),
        )
        reg.db.execute(f"DELETE FROM {search_words.WORDS} WHERE object_id = ?", (missing,))
        reg.db.execute(f"DELETE FROM {search_words.DOCS} WHERE object_id = ?", (missing,))

        def search():
            assert set(_search("zebra quokka migration")) == {stale, missing}

        assert _worst(search) < SEARCH_BUDGET
        assert stale not in _search("audit image", limit=10)
    finally:
        for row in original.values():
            reg._write(row)


def test_a_ticket_filtered_read_answers_within_its_budget(big_reg):
    def read():
        result = asyncio.run(mcp.call_tool("get_live_decisions", {"tickets": ["ENG-1"]}, AGENT))
        assert result["groups"] or result.get("history") is not None

    assert _worst(read) < TICKET_READ_BUDGET


def test_a_read_of_ten_ids_answers_within_its_budget(big_reg):
    _, ids = big_reg
    wanted = list(ids.values())[:10]

    def read():
        result = asyncio.run(mcp.call_tool("get_live_decisions", {"ids": wanted}, AGENT))
        assert result["omitted_count"] == 0

    assert _worst(read) < ID_READ_BUDGET


def test_a_read_by_id_does_not_wait_for_a_write_holding_the_registry_connection(big_reg):
    reg, ids = big_reg
    holding = threading.Event()
    release = threading.Event()

    def writer():
        with reg.db.transaction():
            holding.set()
            release.wait(10)

    thread = threading.Thread(target=writer)
    thread.start()
    try:
        assert holding.wait(5)
        started = time.perf_counter()
        result = asyncio.run(mcp.call_tool("get_live_decisions", {"ids": [ids["release"]]}, AGENT))
        assert time.perf_counter() - started < ID_READ_BUDGET
        assert result["omitted_count"] == 0
    finally:
        release.set()
        thread.join()


def test_decision_reads_never_wait_for_heavy_call_slots(big_reg, monkeypatch):
    _, ids = big_reg
    monkeypatch.setenv(mcp_limits.MAX_HEAVY_CALLS_ENV, "1")
    monkeypatch.setattr(mcp_limits, "heavy_slots", mcp_limits.HeavySlots())
    assert mcp_limits.heavy_slots.try_acquire()
    try:
        for name, args in (
            ("search_decisions", {"query": "audit image"}),
            ("get_live_decisions", {"ids": [ids["release"]]}),
        ):
            message = {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": name, "arguments": args},
            }
            reply = asyncio.run(mcp.handle_message(message, AGENT))
            assert reply["result"]["isError"] is False, reply
    finally:
        mcp_limits.heavy_slots.release()
