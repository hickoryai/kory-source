"""Decision reads are short and ranked by relevance; full records on request (HAI-15537)."""

from __future__ import annotations

import json
import time
from concurrent.futures import wait
from contextlib import ExitStack, closing
from threading import BoundedSemaphore

import jwt
import pytest

from mira.registry import Actor, compact_results, mcp, search_rank, set_registry, side_reads
from mira.registry.db import READER_POOL_SIZE, SEARCH_READER_POOL_SIZE, RegistryDB
from mira.registry.model import LIVE_STATUSES
from mira.registry.service import Registry
from tests import decision_search_corpus as corpus
from tests import registry_policy as rp
from tests.server_db import BACKENDS, fresh_database

SECRET = "test-secret-of-adequate-length-123"
HUMAN = Actor("human", "importer")
DASHBOARD = "https://source.example.com"
SHORT_FIELDS = {"id", "title", "summary", "who", "date", "status", "ticket", "url"}
# About 100 tokens at four bytes a token.
ROW_BYTES = 400


@pytest.fixture
def reg(tmp_path):
    registry = Registry(RegistryDB(path=str(tmp_path / "registry.db")))
    set_registry(registry)
    with rp.policy():
        yield registry
    set_registry(None)


@pytest.fixture
def client(reg, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from mira.registry import install

    monkeypatch.setenv("REGISTRY_JWT_SECRET", SECRET)
    monkeypatch.setenv(compact_results.DASHBOARD_URL_ENV, DASHBOARD + "/")
    app = FastAPI()
    install(app)
    return TestClient(app)


def tool(client, name: str, arguments: dict) -> dict:
    tok = jwt.encode(
        {"kind": "agent", "sub": rp.READER_SUB, "model": "m", "exp": int(time.time() + 600)},
        SECRET,
        algorithm="HS256",
    )
    response = client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        },
        headers={"Authorization": f"Bearer {tok}"},
    )
    assert response.status_code == 200
    return response.json()["result"]


@pytest.mark.parametrize("backend", BACKENDS)
def test_search_reader_interrupts_a_slow_statement(backend, tmp_path, monkeypatch):
    from mira.registry.db import DecisionSearchTimeout

    if backend != "mysql":
        monkeypatch.setattr("mira.registry.db.SEARCH_STATEMENT_MS", 100)
    sql = {
        "sqlite": "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL "
        "SELECT i + 1 FROM n WHERE i < 10000000) SELECT sum(i) FROM n",
        "postgres": "SELECT 1 FROM pg_sleep(2)",
        "mysql": "SELECT 1 WHERE SLEEP(4) = 0",
    }
    with ExitStack() as stack:
        connection = (
            {"path": str(tmp_path / "deadline.db")}
            if backend == "sqlite"
            else {"url": stack.enter_context(fresh_database(backend))}
        )
        db = stack.enter_context(closing(RegistryDB(**connection)))
        with (
            pytest.raises(DecisionSearchTimeout, match="Decision search timed out"),
            db.search_reader(time.monotonic() + (0.1 if backend == "sqlite" else 10)) as reader,
        ):
            reader.execute(sql[backend])
        assert db.execute("SELECT 1") == [(1,)]


@pytest.mark.parametrize("backend", BACKENDS)
def test_work_and_search_reuse_readers_with_their_own_timeout_settings(backend, tmp_path):
    sql, search_timeout = {
        "sqlite": ("PRAGMA busy_timeout", 3000),
        "postgres": ("SHOW statement_timeout", "3s"),
        "mysql": ("SELECT @@SESSION.max_execution_time", 3000),
    }[backend]
    with ExitStack() as stack:
        connection = (
            {"path": str(tmp_path / "readers.db")}
            if backend == "sqlite"
            else {"url": stack.enter_context(fresh_database(backend))}
        )
        db = stack.enter_context(closing(RegistryDB(**connection)))
        with db.search_reader(time.monotonic() + 5) as search:
            assert search.read_only
            assert search.execute(sql) == [(search_timeout,)]
        with db.reader() as work:
            assert work.read_only and work.search_deadline is None
            assert work.execute(sql) == db.execute(sql)
        with db.search_reader(time.monotonic() + 5) as search_again:
            assert search_again is search
        with db.reader() as work_again:
            assert work_again is work


@pytest.mark.parametrize("warm_search", [True, False])
def test_a_burst_of_readers_preserves_idle_connections_in_both_modes(reg, warm_search):
    db = reg.db
    if warm_search:
        warm_mode, burst_mode = lambda: db.search_reader(time.monotonic() + 5), db.reader
    else:
        warm_mode, burst_mode = db.reader, lambda: db.search_reader(time.monotonic() + 5)
    with warm_mode() as warm:
        assert warm.read_only
    with ExitStack() as stack:
        burst = [stack.enter_context(burst_mode()) for _ in range(READER_POOL_SIZE)]
    with warm_mode() as reused:
        assert reused is warm
        with burst_mode() as another:
            assert another in burst


def test_other_reads_leave_searches_and_their_side_reads_connected(reg, monkeypatch):
    # HAI-16943: one pool of four held both kinds, so a search beside a save opened its
    # side connections again, about 80 ms each on a server, and missed its two seconds.
    db = reg.db
    needed = 2 * (mcp._SEARCH_CONCURRENCY + side_reads._THREADS)

    def searches(stack):
        return [stack.enter_context(db.search_reader(time.monotonic() + 5)) for _ in range(needed)]

    with ExitStack() as stack:
        warm = searches(stack)
    for _ in range(3):
        with ExitStack() as stack:
            for _ in range(READER_POOL_SIZE + 2):
                stack.enter_context(db.reader())
    opened = []
    connect = RegistryDB.__init__

    def init(self, **kwargs):
        opened.append(kwargs)
        connect(self, **kwargs)

    monkeypatch.setattr(RegistryDB, "__init__", init)
    with ExitStack() as stack:
        again = searches(stack)
        ordinary = [stack.enter_context(db.reader()) for _ in range(READER_POOL_SIZE)]
    assert opened == []
    assert {id(r) for r in again} == {id(r) for r in warm}
    assert not {id(r) for r in ordinary} & {id(r) for r in warm}
    # The idle connections stay bounded, each kind by its own limit.
    kinds = [r._search_limited for r, _ in db._readers]
    assert (kinds.count(True), kinds.count(False)) == (SEARCH_READER_POOL_SIZE, READER_POOL_SIZE)


def test_two_running_searches_do_not_hold_up_a_lookup_beside_a_save(reg, client, monkeypatch):
    # HAI-16943: with two slots, a lookup waited behind two others and missed its limit.
    slots = BoundedSemaphore(mcp._SEARCH_CONCURRENCY)
    monkeypatch.setattr(mcp, "_search_slots", slots)
    monkeypatch.setattr(mcp, "_SEARCH_SLOT_WAIT_SECONDS", 0.0)
    corpus.seed(reg, fillers=0)
    assert slots.acquire(blocking=False) and slots.acquire(blocking=False)
    assert ok(client, "search_decisions", {"query": "merge upstream commit"})["items"]


def test_a_burst_of_live_decision_searches_does_not_hold_up_a_lookup_beside_a_save(
    reg, client, monkeypatch
):
    # HAI-16947: ten or more ``get_live_decisions`` searches at once took every slot, and
    # the lookup beside a save waited up to 1.5 seconds for one, twice.
    monkeypatch.setattr(mcp, "_SEARCH_SLOT_WAIT_SECONDS", 0.0)
    corpus.seed(reg, fillers=0)
    args = {"query": "merge upstream commit"}
    kinds = {
        "get_live_decisions": ("_grouped_search_slots", "groups"),
        "search_decisions": ("_search_slots", "items"),
    }
    for full, other in (tuple(kinds), tuple(kinds)[::-1]):
        slots = BoundedSemaphore(mcp._SEARCH_CONCURRENCY)
        with monkeypatch.context() as patched:
            patched.setattr(mcp, kinds[full][0], slots)
            for _ in range(mcp._SEARCH_CONCURRENCY):
                assert slots.acquire(blocking=False)
            assert "busy" in tool(client, full, args)["content"][0]["text"]
            assert ok(client, other, args)[kinds[other][1]]


def test_each_kind_of_search_has_side_reads_of_its_own(reg, client, monkeypatch):
    corpus.seed(reg, fillers=0)
    seen, load = [], mcp._decision_search

    def note(*args, **kwargs):
        seen.append(side_reads.GROUPED.get())
        return load(*args, **kwargs)

    monkeypatch.setattr(mcp, "_decision_search", note)
    for name in ("get_live_decisions", "search_decisions", "get_live_decisions"):
        ok(client, name, {"query": "merge upstream commit"})
    assert seen == [True, False, True]


def test_grouped_searches_leave_the_side_reads_of_a_search_beside_a_save(monkeypatch):
    from contextlib import nullcontext
    from contextvars import copy_context
    from types import SimpleNamespace

    ran = []
    db = SimpleNamespace(
        postgres=True,
        _snapshot="s",
        search_deadline=None,
        share_snapshot=lambda: lambda: nullcontext("beside"),
    )
    monkeypatch.setattr(side_reads, "_grouped_free", BoundedSemaphore(1))
    side_reads._grouped_free.acquire()

    def search(grouped: bool) -> None:
        side_reads.GROUPED.set(grouped)
        with side_reads.SideReads(db) as side:
            result = side.begin(lambda conn: ran.append(conn))
            wait(side._begun)
            result()

    copy_context().run(search, True)
    copy_context().run(search, False)
    assert ran == [db, "beside"]


def ok(client, name: str, arguments: dict) -> dict:
    result = tool(client, name, arguments)
    assert result["isError"] is False, result
    assert json.loads(result["content"][0]["text"]) == result["structuredContent"]
    return result["structuredContent"]


def repeated_texts(value, seen=None, repeats=None) -> list[str]:
    """Strings over 40 characters that appear more than once in ``value``."""
    seen = set() if seen is None else seen
    repeats = [] if repeats is None else repeats
    if isinstance(value, dict):
        for v in value.values():
            repeated_texts(v, seen, repeats)
    elif isinstance(value, list):
        for v in value:
            repeated_texts(v, seen, repeats)
    elif isinstance(value, str) and len(value) > 40:
        if value in seen:
            repeats.append(value)
        seen.add(value)
    return repeats


# ── ranking ─────────────────────────────────────────────────────────


def test_query_terms_drop_common_words_and_stem():
    assert search_rank.query_terms("Show the titles, linked to IDs!") == [
        "show",
        "title",
        "link",
        "ids",
    ]
    assert search_rank.query_terms("imports never ask") == ["import", "never", "ask"]
    # Only common words: still a search.
    assert search_rank.query_terms("the and") == ["the", "and"]


def test_a_stem_matches_word_starts_not_word_insides():
    rows = [
        search_rank.Candidate("a", "Task queue", "task queue retries", False, 1, 1),
        search_rank.Candidate("b", "Never ask", "agents never ask", False, 1, 1),
    ]
    assert search_rank.rank(rows, ["ask"], total=2) == ["b"]


def test_plural_and_past_forms_match_their_own_text():
    for word, text in (("policies", "retry policies"), ("applied", "limits applied")):
        rows = [search_rank.Candidate("a", text.capitalize(), text, False, 1, 1)]
        assert search_rank.rank(rows, search_rank.query_terms(word), total=1) == ["a"]


def test_stems_do_not_become_broad_prefixes():
    assert search_rank.stem("apply") == "apply"
    assert search_rank.stem("reply") == "reply"
    assert search_rank.stem("supply") == "supply"
    assert search_rank.stem("notes") == "note"
    assert search_rank.stem("files") == "file"
    assert search_rank.stem("caches") == "cach"
    assert search_rank.stem("boxes") == "box"
    assert search_rank.stem("quickly") == "quick"
    assert not "approve".startswith(search_rank.stem("apply"))
    assert not "nothing".startswith(search_rank.stem("notes"))
    assert search_rank.stem("series") == "serie"
    assert search_rank.stem("species") == "specie"
    assert search_rank.stem("movies") == "movie"
    assert search_rank.stem("cookies") == "cookie"
    assert search_rank.stem("policies") == "polic"
    assert search_rank.stem("applied") == "appl"
    for word in ("service", "server", "serial", "serious"):
        assert not word.startswith(search_rank.stem("series"))
    for word in ("specific", "special", "specification"):
        assert not word.startswith(search_rank.stem("species"))
    for word in ("move", "moving"):
        assert not word.startswith(search_rank.stem("movies"))
    rows = [
        search_rank.Candidate("svc", "Service status", "service status", False, 1, 1),
        search_rank.Candidate("rel", "Release series", "release series", False, 1, 1),
    ]
    assert search_rank.rank(rows, search_rank.query_terms("series"), total=2) == ["rel"]


def test_a_word_counts_for_every_stem_it_starts_with():
    """ "important" matches both "import" and "importan", each at its own weight."""
    rows = [
        search_rank.Candidate("both", "important", "", False, 0, 0),
        search_rank.Candidate("body", "", "important", False, 0, 0),
        search_rank.Candidate("one", "imports", "", False, 0, 0),
        search_rank.Candidate("none", "reimport", "unimportant", False, 0, 0),
    ]
    assert search_rank.rank(rows, ["import", "importan"], total=100)[:2] == ["both", "body"]
    assert "none" not in search_rank.rank(rows, ["import", "importan"], total=100)


def test_one_common_word_alone_does_not_qualify():
    common = [search_rank.Candidate(f"c{i}", "Page", "page footer", False, 1, 1) for i in range(60)]
    target = search_rank.Candidate("t", "Page titles link", "page titles link", False, 1, 1)
    ranked = search_rank.rank([*common, target], ["page", "titl", "link"], total=100)
    assert ranked == ["t"]


def test_a_person_ranks_first_at_an_equal_match():
    rows = [
        search_rank.Candidate("agent", "Same words", "same words", False, 0.9, 5),
        search_rank.Candidate("person", "Same words", "same words", True, 0.1, 1),
    ]
    assert search_rank.rank(rows, ["same", "word"], total=2) == ["person", "agent"]


def test_fixed_query_set_puts_each_owner_decision_in_the_top_three(reg, client):
    ids = corpus.seed(reg)
    for query, key in corpus.QUERIES:
        page = ok(client, "search_decisions", {"query": query})
        top = [row["id"] for row in page["items"][:3]]
        assert ids[key] in top, (query, [row["title"] for row in page["items"]])


def test_get_live_decisions_ranks_like_search(reg, client):
    ids = corpus.seed(reg)
    query, key = corpus.QUERIES[1]
    live = ok(client, "get_live_decisions", {"query": query})
    found = ok(client, "search_decisions", {"query": query})
    order = [group["representative"]["id"] for group in live["groups"]]
    assert order == [row["id"] for row in found["items"]]
    assert ids[key] in order[:3]


# ── short rows and detail ───────────────────────────────────────────


def test_search_rows_are_short_with_a_page_link_and_no_repeated_text(reg, client):
    ids = corpus.seed(reg, fillers=40)
    page = ok(client, "search_decisions", {"query": "merge upstream commit", "limit": 10})
    assert 0 < len(page["items"]) <= 10
    for row in page["items"]:
        assert set(row) == SHORT_FIELDS
        assert row["url"] == f"{DASHBOARD}/decisions/{row['id']}"
        assert len(json.dumps(row, separators=(",", ":"))) <= ROW_BYTES
    owner = next(row for row in page["items"] if row["id"] == ids["merge"])
    assert owner["who"] == {"kind": "person", "name": "Example Owner"}
    assert owner["ticket"] == "ENG-1"
    assert owner["title"].startswith("Merge upstream with a merge commit")
    assert repeated_texts(page) == []


def test_without_a_dashboard_rows_have_no_link(reg, client, monkeypatch):
    corpus.seed(reg, fillers=0)
    monkeypatch.delenv(compact_results.DASHBOARD_URL_ENV)
    page = ok(client, "search_decisions", {"query": "docs placeholder"})
    assert page["items"] and all("url" not in row for row in page["items"])


def test_full_detail_returns_whole_records_without_repeats(reg, client):
    ids = corpus.seed(reg, fillers=0)
    page = ok(client, "search_decisions", {"query": "sales board", "detail": "full"})
    row = page["items"][0]
    assert "body" in row and "confidence" in row
    assert "plain_title" not in row  # equal to the title, so dropped
    by_ids = ok(client, "get_live_decisions", {"ids": [ids["gate"]]})
    assert "body" in by_ids["groups"][0]["representative"]


def test_live_groups_are_a_short_representative_and_member_ids(reg, client):
    corpus.seed(reg, fillers=0)
    live = ok(client, "get_live_decisions", {"query": "sales board owner"})
    group = live["groups"][0]
    assert set(group) == {"count", "representative", "members"}
    assert set(group["representative"]) == SHORT_FIELDS
    assert set(group["members"][0]) == {"id", "status", "url"}


def test_an_unknown_detail_is_refused(reg, client):
    corpus.seed(reg, fillers=0)
    result = tool(client, "search_decisions", {"query": "merge", "detail": "everything"})
    assert result["isError"] is True and "detail must be" in result["content"][0]["text"]


# ── ticket and session filters ──────────────────────────────────────


def test_tickets_and_session_filter_decisions(reg, client):
    ids = corpus.seed(reg, fillers=5)
    owner = ok(client, "search_decisions", {"tickets": ["eng-1"], "limit": 50})
    assert {row["id"] for row in owner["items"]} == set(ids.values())
    both = ok(client, "search_decisions", {"tickets": ["ENG-1", "ENG-2"], "limit": 200})
    assert len(both["items"]) == len(ids) + len(corpus.DISTRACTORS) + len(corpus.ADVERSARIAL) + 5
    reg.db.execute("UPDATE registry_decisions SET session = 's-1' WHERE id = ?", (ids["gate"],))
    session = ok(client, "search_decisions", {"session": "s-1", "query": "review gate"})
    assert [row["id"] for row in session["items"]] == [ids["gate"]]
    live = ok(client, "get_live_decisions", {"session": "s-1"})
    assert [g["representative"]["id"] for g in live["groups"]] == [ids["gate"]]


def test_a_ticket_filter_includes_records_its_work_item_records(reg, client):
    ids = corpus.seed(reg, fillers=0)
    reg.import_items(
        "linear",
        [
            {
                "source_id": "lin-ENG-9",
                "source_version": 1,
                "kind": "work",
                "ticket": "ENG-9",
                "title": "Epic",
                "source_url": "https://tracker.example.com/ENG-9",
            }
        ],
        HUMAN,
        corpus=rp.CORPUS_TAG,
    )
    reg._add_rel("eng-9", ids["release"], "records", HUMAN)
    page = ok(client, "search_decisions", {"tickets": ["ENG-9"]})
    assert [row["id"] for row in page["items"]] == [ids["release"]]


def test_ticket_filters_refuse_work_searches(reg, client):
    result = tool(client, "search_decisions", {"work": True, "tickets": ["ENG-1"]})
    assert result["isError"] is True


# ── get_context and ask_source_question ─────────────────────────────


def _epic(reg, children: int, comments: int) -> None:
    items = [
        {
            "source_id": f"lin-ENG-{i}",
            "source_version": 1,
            "kind": "work",
            "ticket": f"ENG-{i}",
            "title": f"Ticket {i}",
            "body": "A long ticket description. " * 80,
            "source_url": f"https://tracker.example.com/ENG-{i}",
        }
        for i in range(100, 101 + children)
    ]
    reg.import_items("linear", items, HUMAN, corpus=rp.CORPUS_TAG)
    for i in range(101, 101 + children):
        reg._add_rel("eng-100", f"eng-{i}", "parent_of", HUMAN)
    reg.import_comments(
        "linear",
        [
            {
                "source_id": f"c-{i}",
                "parent_source_id": "lin-ENG-100",
                "source_version": 1,
                "author": "Example Person",
                "body": f"Comment {i}. " + "Long discussion text. " * 60,
                "source_created_at": 1_000 + i,
            }
            for i in range(comments)
        ],
        corpus_id=rp.CORPUS_TAG[0],
    )


def test_get_context_for_a_large_epic_stays_small(reg, client):
    _epic(reg, children=300, comments=500)
    result = tool(client, "get_context", {"ticket": "ENG-100"})
    assert result["isError"] is False, result
    context = result["structuredContent"]
    assert len(json.dumps(result)) < 64 * 1024 * 2  # both copies of the answer
    assert len(json.dumps(context)) < 64 * 1024
    assert len(context["children"]) == 300
    assert set(context["children"][0]) == {"id", "title", "status"}
    assert len(context["comments"]) == compact_results.CONTEXT_COMMENTS
    assert context["comments_total"] == 500 and context["comments_has_more"] is True
    assert context["comments"][-1]["body"].startswith("Comment 499.")
    assert all(len(c["body"]) <= compact_results.COMMENT_CHARS for c in context["comments"])
    # The whole epic is still there on request; at this size the answer limit refuses it.
    full = tool(client, "get_context", {"ticket": "ENG-100", "detail": "full"})
    assert full["isError"] is True and "Narrow the query" in full["content"][0]["text"]


def test_get_context_full_detail_returns_every_comment(reg, client):
    _epic(reg, children=2, comments=30)
    full = ok(client, "get_context", {"ticket": "ENG-100", "detail": "full"})
    assert len(full["comments"]) == 30 and "body" in full["children"][0]


@pytest.mark.parametrize("detail", ["short", "full"])
def test_repository_context_walks_every_visible_match_within_the_wire_budget(
    reg, client, monkeypatch, detail
):
    from mira.registry import mcp_limits

    repo = "example/widgets"
    path = "src/widgets.py"
    body = "Detailed widget policy with accented text é. " * 160
    ids = []
    for number in range(103):
        row = reg._blank("decision", HUMAN)
        row.update(
            title=f"Widget policy {number}", body=body, repo=repo, wording_source="bot_steering"
        )
        reg._write(row, insert=True)
        reg.link_anchor(row["id"], {"path": path}, HUMAN)
        ids.append(row["id"])
    reg.db.execute("UPDATE registry_decisions SET confidence = 0.9, created_at = 1000")
    ids.sort()
    # Tied records arrive from different context groups and must interleave by ID.
    reg.db.execute("DELETE FROM registry_anchors WHERE object_id = ?", (ids[1],))
    reg.db.execute("UPDATE registry_decisions SET scope = 'org' WHERE id = ?", (ids[1],))
    oversized = ids[57]
    reg.db.execute("UPDATE registry_decisions SET body = ? WHERE id = ?", (body * 15, oversized))
    reg._add_rel(ids[0], ids[1], "conflicts_with", HUMAN)
    expected = reg.context_for_paths(repo, [path])
    assert len(expected) == len(ids)
    first = next(row for row in expected if row["id"] == ids[0])
    assert first["unresolved"] == [f"conflicts_with {ids[1]}"]

    # A full page is too large at this budget, so its continuation must use
    # the number of rows actually sent, including after the first page.
    budget = 100_000
    monkeypatch.setenv(mcp_limits.MAX_RESPONSE_BYTES_ENV, str(budget))
    args = {"repo": repo, "paths": [path], "detail": detail}
    seen = []
    for _ in range(len(expected)):
        result = tool(client, "get_context", args)
        assert result["isError"] is False, result
        assert mcp._reply_size(1, result["structuredContent"]) <= budget
        page = result["structuredContent"]
        assert page["items"]
        seen.extend(page["items"])
        if "next_offset" not in page:
            break
        assert page["next_offset"] == len(seen)
        args["offset"] = page["next_offset"]
    assert [row["id"] for row in seen] == ids
    for row, original in zip(seen, expected, strict=True):
        assert row["anchors"] == original["anchors"]
        assert row["unresolved"] == original["unresolved"]
        if detail == "full" and row["id"] != oversized:
            assert row["body"] == body
            assert "shortened" not in row
        else:
            assert "body" not in row
            assert row.get("shortened", False) is (detail == "full")


@pytest.mark.parametrize("detail", ["short", "full"])
def test_repository_context_continues_past_oversized_metadata(reg, client, monkeypatch, detail):
    from mira.registry import mcp_limits

    repo = "example/widgets"
    path = "src/widgets.py"
    ids = []
    for number in range(2):
        row = reg._blank("decision", HUMAN)
        row.update(title=f"Widget policy {number}", repo=repo, wording_source="bot_steering")
        reg._write(row, insert=True)
        reg.link_anchor(row["id"], {"path": path}, HUMAN)
        ids.append(row["id"])
    reg.db.execute("UPDATE registry_decisions SET confidence = 0.9 WHERE id = ?", (ids[0],))
    for number in range(40):
        reg.link_anchor(ids[0], {"path": f"src/{number}/" + "widget/" * 35 + "part.py"}, HUMAN)

    monkeypatch.setenv(mcp_limits.MAX_RESPONSE_BYTES_ENV, "10000")
    args = {"repo": repo, "paths": [path], "detail": detail}
    first = ok(client, "get_context", args)
    assert first["items"] == [{"id": ids[0], "shortened": True}]
    assert first["next_offset"] == 1
    second = ok(client, "get_context", {**args, "offset": first["next_offset"]})
    assert [row["id"] for row in second["items"]] == ids[1:]
    assert "next_offset" not in second


def test_a_free_text_question_gets_short_matches(reg, client):
    ids = corpus.seed(reg, fillers=20)
    answer = ok(client, "ask_source_question", {"question": "history imports never expire"})
    assert answer["kind"] == "needs_context"
    assert ids["expiry"] in [row["id"] for row in answer["matches"][:3]]
    assert all(set(row) == SHORT_FIELDS | {"repo"} for row in answer["matches"])
    assert answer["detail"] == "short"


def test_a_question_with_no_words_gets_no_arbitrary_matches(reg, client):
    corpus.seed(reg, fillers=5)
    answer = ok(client, "ask_source_question", {"question": "???"})
    assert answer["kind"] == "needs_context"
    assert (answer["judgment_status"], answer["matches"]) == ("no_match", [])


def test_a_failed_match_lookup_still_answers_needs_context(reg, client, monkeypatch):
    from mira.registry import mcp
    from mira.registry.model import RegistryError

    corpus.seed(reg, fillers=5)

    def broken(*_args, **_kwargs):
        raise RegistryError("search unavailable")

    monkeypatch.setattr(mcp, "_decision_search", broken)
    answer = ok(client, "ask_source_question", {"question": "history imports never expire"})
    assert answer["kind"] == "needs_context"
    assert answer["judgment_status"] == "search_failed" and "matches" not in answer


def test_a_cited_answer_is_short_and_full_on_request():
    full = {
        "kind": "pr_decisions",
        "repo": "example/repo",
        "pr": {"number": 7, "url": "u", "title": "t", "head_sha": "h", "changed_files": [1] * 50},
        "verdict": "conflict",
        "findings": [
            {
                "decision": {"id": "dec_000000000001", "title": "Keep the cycle"},
                "verdict": "conflict",
                "reasons": ["a", "b", "c"],
                "anchors": ["x"] * 30,
                "via": [],
                "receipts": [],
            }
        ],
        "graph": {"nodes": {"dec_000000000001": {}}, "history_order": []},
        "citations": {
            "dec_000000000001": {
                "quotes": [{"evidence_id": "e", "quote": "Keep the release cycle."}],
                "revisions": [{"source_url": "https://tracker.example.com/1"}],
            }
        },
        "narrative": [{"text": "Verdict for PR #7: conflict.", "evidence": [], "receipts": []}],
        "limits": [],
        "read_only": True,
    }
    short = compact_results.answer(full)
    assert "graph" not in short and "citations" not in short
    assert short["answer"] == ["Verdict for PR #7: conflict."]
    finding = short["findings"][0]
    assert finding["decision"]["id"] == "dec_000000000001"
    assert finding["decision"]["quote"] == "Keep the release cycle."
    assert finding["decision"]["source_url"] == "https://tracker.example.com/1"
    assert finding["reasons"] == ["a", "b"]
    assert short["findings_total"] == 1


def test_jev_promotes_public_paraphrase_and_restores_original_page(
    reg, client, monkeypatch, tmp_path
):
    import httpx

    from mira.registry import jev

    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    ids = corpus.seed(reg, fillers=0)
    hidden = reg.get(ids["imports"])
    hidden.update(corpus_id="unreadable", plain_title="Restricted example")
    reg._write(hidden)
    calls = []

    def post(url, *, headers, json, timeout):
        calls.append(json)
        answers = {}
        for name, question in json["questions"].items():
            text = question["instructions"]["decision"]
            answers[name] = {
                "type": "noul",
                "noul": 0.99 if "Merge upstream with" in text else 0.01,
            }
        return httpx.Response(200, request=httpx.Request("POST", url), json={"answers": answers})

    monkeypatch.setattr(jev, "_post", post)
    # Use a question with no literal overlap with the owner's decision.
    args = {"query": "Can I flatten vendor changes?", "limit": 1}
    original = ok(client, "search_decisions", args)
    assert not calls and not original["items"]
    monkeypatch.setattr(jev, "key", lambda: "example")
    found = ok(client, "search_decisions", args)
    assert found["items"][0]["id"] == ids["merge"]
    assert found["items"][0]["url"] == f"{DASHBOARD}/decisions/{ids['merge']}"
    assert "Restricted example" not in str(calls)
    assert "Upstream merges use a merge commit" not in str(calls)
    assert calls[0]["state"] == args["query"]
    assert len(calls[0]["questions"]) <= jev.POOL_SIZE
    monkeypatch.setattr(jev, "key", lambda: "")
    assert ok(client, "search_decisions", args) == original
    assert len(calls) == 1


@pytest.mark.parametrize("failure", [401, 503, "timeout", "missing", "malformed"])
def test_jev_failure_retains_search_and_review(reg, client, monkeypatch, tmp_path, failure):
    import httpx

    from mira.registry import jev

    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    ids = corpus.seed(reg, fillers=0)
    args = {"query": "merge upstream commit"}
    original = ok(client, "search_decisions", args)
    assert original["items"]
    obj = reg.get(ids["merge"])
    baseline = reg.conflict_candidates(obj, None)
    calls = []

    def post(url, **kwargs):
        calls.append(url)
        if failure == "timeout":
            raise httpx.ReadTimeout("example")
        status = failure if isinstance(failure, int) else 200
        bad = {"d0": {"type": "noul", "noul": True}} if failure == "malformed" else {}
        return httpx.Response(status, request=httpx.Request("POST", url), json={"answers": bad})

    monkeypatch.setattr(jev, "_post", post)
    monkeypatch.setattr(jev, "key", lambda: "example")
    assert ok(client, "search_decisions", args) == original
    assert reg.conflict_candidates(obj, None) == baseline
    assert len(calls) == 2


def _jev_scores(calls, promote: str):
    import httpx

    def post(url, *, headers, json, timeout):
        calls.append(json)
        answers = {
            name: {
                "type": "noul",
                "noul": 0.99 if promote in question["instructions"]["decision"] else 0.01,
            }
            for name, question in json["questions"].items()
        }
        return httpx.Response(200, request=httpx.Request("POST", url), json={"answers": answers})

    return post


INTENT = "I am about to squash vendor changes, not merge them, to keep the log short."


@pytest.mark.parametrize("name", ["search_decisions", "get_live_decisions"])
@pytest.mark.parametrize("state", ["off", "unreachable"])
@pytest.mark.parametrize("intent", [INTENT, "every audit passes", "x" * 5000, "", None, 7])
def test_intent_changes_nothing_without_jev(reg, client, monkeypatch, name, state, intent):
    import httpx

    from mira.registry import jev

    ids = corpus.seed(reg, fillers=0)
    searches: list[dict] = [
        {"query": "merge upstream commit", "limit": 1},
        {"query": "Can I flatten vendor changes?"},
        {"limit": 2},
        {"query": "merge", "work": True},
    ]
    if name == "get_live_decisions":
        searches.append({"ids": [ids["merge"]]})
    today = [ok(client, name, args) for args in searches]
    cursor = today[0]["next_cursor"]
    assert cursor
    later = ok(client, name, {**searches[0], "cursor": cursor})
    calls = []

    def down(url, **kwargs):
        calls.append(url)
        raise httpx.ConnectError("example")

    monkeypatch.setattr(jev, "_post", down)
    if state == "unreachable":
        monkeypatch.setattr(jev, "key", lambda: "example")
    # The same answers, cursors included, with and without the intent.
    assert [ok(client, name, args) for args in searches] == today
    assert [ok(client, name, {**args, "intent": intent}) for args in searches] == today
    assert ok(client, name, {**searches[0], "cursor": cursor, "intent": intent}) == later
    assert bool(calls) == (state == "unreachable")


@pytest.mark.parametrize("name", ["search_decisions", "get_live_decisions"])
def test_jev_scores_the_intent_and_word_search_never_reads_it(reg, client, monkeypatch, name):
    from mira.registry import jev

    corpus.seed(reg, fillers=0)
    calls: list = []
    monkeypatch.setattr(jev, "_post", _jev_scores(calls, "every audit passes"))
    read: list[str] = []
    terms = search_rank.query_terms
    monkeypatch.setattr(search_rank, "query_terms", lambda q: read.append(q) or terms(q))
    monkeypatch.setattr(jev, "key", lambda: "example")
    args = {"query": "merge upstream commit", "limit": 1}

    plain = ok(client, name, args)
    assert calls[-1]["state"] == args["query"]
    first = ok(client, name, {**args, "intent": f"  {INTENT} "})
    assert calls[-1]["state"] == INTENT
    # Same scores, so the same page and cursor: the intent is in neither hash.
    assert first == plain and first["next_cursor"]
    assert calls[-1]["questions"] == calls[0]["questions"]

    ok(client, name, {**args, "intent": "y" * 5000})
    assert calls[-1]["state"] == "y" * jev.MAX_STATE
    for unusable in ("", "   ", None, 7, [INTENT]):
        ok(client, name, {**args, "intent": unusable})
        assert calls[-1]["state"] == args["query"]

    # A later page is never rescored, with or without the intent.
    scored = len(calls)
    paged = {**args, "cursor": first["next_cursor"]}
    assert ok(client, name, paged) == ok(client, name, {**paged, "intent": INTENT})
    # An intent alone is not a word query.
    ok(client, name, {"intent": INTENT})
    assert len(calls) == scored
    assert read and not any("squash" in q or "yyy" in q for q in read)


def test_a_search_without_intent_keeps_its_filters_hash(reg):
    import hashlib

    from mira.registry import mcp
    from mira.registry.wording import viewer_for_actor

    corpus.seed(reg, fillers=0)
    actor = Actor(kind="human", sub="reader@example.com")
    # The hash as it was before intent existed. A cursor already handed out must still match.
    filters = {
        **dict.fromkeys(("concept", "repo", "path", "symbol", "tickets", "session")),
        "query": "commit merge upstream",
        "statuses": sorted(LIVE_STATUSES),
    }
    parts = [False, actor.kind, actor.sub, sorted(viewer_for_actor(actor).identities), filters]
    before = hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()
    args = {"query": "merge upstream commit"}
    for sent in (args, {**args, "intent": INTENT}):
        with reg.decision_search_reader(time.monotonic() + 30) as reader:
            page = mcp._decision_search(reader, sent, actor, None, grouped=False, picks=[])
        assert page.filters_hash == before


def test_both_search_tools_declare_intent():
    from mira.registry import jev, mcp

    tools = {t["name"]: t["inputSchema"] for t in mcp.TOOLS}
    for name in ("search_decisions", "get_live_decisions"):
        assert tools[name]["properties"]["intent"]["maxLength"] == jev.MAX_STATE == 2000
        assert "intent" not in tools[name]["required"]


@pytest.mark.usefixtures("jev_wrapping_secret")
def test_jev_keeps_the_best_word_match_first_and_pages_without_rescoring(reg, client, monkeypatch):
    import base64
    from threading import BoundedSemaphore

    import httpx

    from mira.registry import jev, jev_settings, mcp

    ids = corpus.seed(reg, fillers=0)
    args = {"query": "merge upstream commit", "limit": 1}
    lexical = ok(client, "search_decisions", args)
    calls: list = []
    slots = BoundedSemaphore(1)
    monkeypatch.setattr(mcp, "_search_slots", slots)

    def score(url, **kwargs):
        assert slots.acquire(blocking=False)
        slots.release()
        return _jev_scores(calls, "every audit passes")(url, **kwargs)

    monkeypatch.setattr(jev, "_post", score)
    settings = jev_settings.Settings()
    settings.save(reg.db, "example", None)
    monkeypatch.setattr(jev_settings, "settings", settings)
    run = RegistryDB._run

    def no_settings_queries(db, sql, params):
        assert "registry_jev_settings" not in sql
        return run(db, sql, params)

    monkeypatch.setattr(RegistryDB, "_run", no_settings_queries)
    first = ok(client, "search_decisions", args)
    # A promoted record cannot push the best word match off the first page.
    assert first["items"][0]["id"] == lexical["items"][0]["id"]
    assert first["next_cursor"]
    second = ok(client, "search_decisions", {**args, "cursor": first["next_cursor"]})
    assert second["items"][0]["id"] == ids["release"]

    payload = json.loads(base64.urlsafe_b64decode(first["next_cursor"]))
    payload["promoted"] = [first["items"][0]["id"]]
    forged = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode()
    rejected = tool(client, "search_decisions", {**args, "cursor": forged})
    assert "invalid decision search cursor" in rejected["content"][0]["text"]

    # A later page reuses the first page's promotions, even when Jev now fails.
    def broken(url, **kwargs):
        calls.append(url)
        raise httpx.ReadTimeout("example")

    monkeypatch.setattr(jev, "_post", broken)
    assert ok(client, "search_decisions", {**args, "cursor": first["next_cursor"]}) == second
    assert len(calls) == 1


def test_a_cursor_cannot_promote_a_record_outside_the_pool(reg, client, monkeypatch, tmp_path):
    import base64

    from mira.registry import jev

    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    corpus.seed(reg, fillers=0)
    calls: list = []
    monkeypatch.setattr(jev, "_post", _jev_scores(calls, "every audit passes"))
    monkeypatch.setattr(jev, "key", lambda: "example")
    args = {"query": "merge upstream commit", "limit": 1}
    first = ok(client, "search_decisions", args)
    payload = json.loads(base64.urlsafe_b64decode(first["next_cursor"]))
    payload["promoted"] = ["dec_notreal"]
    forged = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode()
    result = tool(client, "search_decisions", {**args, "cursor": forged})
    assert result["isError"] is True


def test_a_cursor_with_promotions_but_no_query_words_is_rejected(reg, client):
    import base64

    corpus.seed(reg, fillers=0)
    first = ok(client, "search_decisions", {"limit": 1})
    payload = json.loads(base64.urlsafe_b64decode(first["next_cursor"]))
    payload["promoted"] = ["dec_notreal"]
    forged = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode()
    result = tool(client, "search_decisions", {"limit": 1, "cursor": forged})
    assert result["isError"] is True
    assert "restart without a cursor" in result["content"][0]["text"]


def test_a_promoted_cursor_survives_unrelated_writes(reg, client, monkeypatch, tmp_path):
    from mira.registry import Actor, jev

    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    ids = corpus.seed(reg, fillers=0)
    calls: list = []
    monkeypatch.setattr(jev, "_post", _jev_scores(calls, "every audit passes"))
    monkeypatch.setattr(jev, "key", lambda: "example")
    args = {"query": "merge upstream commit", "limit": 1}
    first = ok(client, "search_decisions", args)
    # Push the promoted record out of the top of the scored pool.
    with reg.db.transaction():
        for i in range(jev.POOL_SIZE + 2):
            row = reg._blank("decision", Actor("agent", "example-agent", model="example-model"))
            row.update(title=f"Unrelated example {i}", summary="Nothing shared.", confidence=1.0)
            reg._write(row, insert=True)
    second = ok(client, "search_decisions", {**args, "cursor": first["next_cursor"]})
    assert second["items"][0]["id"] == ids["release"]
    assert len(calls) == 1
