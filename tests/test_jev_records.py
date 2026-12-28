"""What Kory Source records about each Jev call. No real credentials or network calls."""

from __future__ import annotations

import json
import threading
import time

import httpx
import pytest

from mira.registry import jev, jev_records, jev_report, search_rank, search_words
from mira.registry.db import RegistryDB
from mira.registry.model import Actor
from mira.registry.service import Registry
from tests import decision_search_corpus as corpus
from tests import registry_policy as rp
from tests.test_decision_search_compact import (  # noqa: F401 - fixtures
    _jev_scores,
    client,
    ok,
    reg,
    tool,
)
from tests.test_registry_conflict_recheck import AGENT, FIELDS, NEW, OLD, _registry

QUERY = "merge upstream commit"
PROMOTE = "every audit passes"


@pytest.fixture(autouse=True)
def index_dir(monkeypatch, tmp_path):
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    yield
    jev_records.flush()


def rows(reg, table: str, *columns: str) -> list[tuple]:  # noqa: F811
    jev_records.flush()
    return reg.db.execute(f"SELECT {', '.join(columns)} FROM {table} ORDER BY created_at")


def _failing(failure):
    def post(url, **kwargs):
        if failure == "timeout":
            raise httpx.ReadTimeout("example")
        return httpx.Response(failure, request=httpx.Request("POST", url), json={})

    return post


@pytest.mark.parametrize(
    ("case", "outcome"),
    [("ok", "ok"), ("timeout", "timeout"), (503, "error"), ("busy", "busy"), ("empty", "skipped")],
)
@pytest.mark.parametrize("wait", ["sync", "async"])
async def test_every_outcome_is_measured(monkeypatch, case, outcome, wait):
    public = [] if case == "empty" else [{"id": "d1", "title": "x"}, {"id": "d2", "title": "y"}]
    monkeypatch.setattr(jev, "_post", _jev_scores([], "x") if case == "ok" else _failing(case))
    if case == "busy":
        slots = threading.BoundedSemaphore(1)
        slots.acquire()
        monkeypatch.setattr(jev, "_slots", slots)
    traced = []
    monkeypatch.setattr(
        jev.datadog, "record_wait", lambda name, at, *, tags: traced.append((name, tags))
    )
    call = jev.Call("search")
    args = ("t", "s", jev.SEARCH, public, 1, call)
    found = jev.rank(*args) if wait == "sync" else await jev.rank_async(*args)
    assert found == (["d1"] if case == "ok" else [])
    assert (call.outcome, call.pool_size) == (outcome, len(public))
    assert call.scores == ({"d1": 0.99} if case == "ok" else {})
    assert call.latency_ms >= 0
    assert traced == [("mira.jev.call", {"mira.kind": "search", "mira.outcome": outcome})]


def test_the_call_span_is_exported():
    from mira.tracing import datadog

    assert "mira.jev.call" in datadog.SPAN_NAMES


def test_a_search_records_both_answers_and_returns_the_promoted_ids(
    reg,  # noqa: F811
    client,  # noqa: F811
    monkeypatch,
):
    ids = corpus.seed(reg, fillers=0)
    args = {"query": QUERY, "limit": 1}
    code_only = ok(client, "search_decisions", {**args, "limit": 200})
    monkeypatch.setattr(jev, "_post", _jev_scores([], PROMOTE))
    monkeypatch.setattr(jev, "key", lambda: "example")
    first = ok(client, "search_decisions", args)
    assert first["jev_promoted"] == [ids["release"]]
    # Every page and every shape carries the same list.
    second = ok(client, "search_decisions", {**args, "cursor": first["next_cursor"]})
    assert second["jev_promoted"] == [ids["release"]]
    assert ok(client, "get_live_decisions", args)["jev_promoted"] == [ids["release"]]
    assert ok(client, "search_decisions", {**args, "detail": "full"})["jev_promoted"]

    found = rows(
        reg,
        "registry_jev_calls",
        *("mode", "outcome", "flagged", "promoted", "word_count", "word_ids"),
        *("jev_only_ids", "jev_only_scores", "pool_size", "latency_ms", "search_ms"),
        "after_first_ms",
    )
    assert len(found) == 3  # A later page asks Jev nothing.
    mode, outcome, flagged, promoted, count, words, only, scores, pool = found[0][:9]
    latency, total, after_first = found[0][9:]
    assert (mode, outcome, flagged, promoted) == ("search", "ok", 1, 1)
    assert json.loads(words) == [row["id"] for row in code_only["items"]]
    assert count == len(code_only["items"])
    assert json.loads(only) == [ids["release"]] and json.loads(scores) == [0.99]
    assert pool and 0 <= latency <= after_first <= total


def test_a_word_match_that_jev_also_flags_is_not_jev_only(reg, client, monkeypatch):  # noqa: F811
    corpus.seed(reg, fillers=0)
    monkeypatch.setattr(jev, "_post", _jev_scores([], ""))  # Flags every record.
    monkeypatch.setattr(jev, "key", lambda: "example")
    promoted = ok(client, "search_decisions", {"query": QUERY})["jev_promoted"]
    ((words, only),) = rows(reg, "registry_jev_calls", "word_ids", "jev_only_ids")
    assert len(promoted) == jev.MAX_PROMOTED
    assert set(json.loads(only)) == set(promoted) - set(json.loads(words))
    assert set(promoted) & set(json.loads(words))


def _every_page(client, name: str, args: dict) -> list[dict]:  # noqa: F811
    pages = [ok(client, name, args)]
    while pages[-1]["next_cursor"]:
        pages.append(ok(client, name, {**args, "cursor": pages[-1]["next_cursor"]}))
    return pages


@pytest.mark.parametrize("indexed", [True, False])
@pytest.mark.parametrize("promote", [PROMOTE, "", "flags nothing"])
@pytest.mark.parametrize(
    ("name", "extra"),
    [
        ("search_decisions", {}),
        ("search_decisions", {"detail": "full"}),
        ("get_live_decisions", {}),
    ],
)
def test_ranking_once_answers_the_same_as_ranking_again(
    reg,  # noqa: F811
    client,  # noqa: F811
    monkeypatch,
    name,
    extra,
    promote,
    indexed,
):
    corpus.seed(reg, fillers=0)
    assert search_words.ready(reg.db)
    if not indexed:
        monkeypatch.setattr(search_words, "ready", lambda db: False)
    monkeypatch.setattr(jev, "_post", _jev_scores([], promote))
    monkeypatch.setattr(jev, "key", lambda: "example")
    ranked: list[int] = []
    rank = search_rank.rank
    monkeypatch.setattr(search_rank, "rank", lambda *a: ranked.append(1) or rank(*a))
    page = Registry.decision_search_page

    def rank_again(self, *args, **kwargs):
        return page(self, *args, **{**kwargs, "ranked": None})

    args = {"query": QUERY, "limit": 1, **extra}
    with monkeypatch.context() as before:
        before.setattr(Registry, "decision_search_page", rank_again)
        expected = _every_page(client, name, args)
    # Two for the first page and one for each later page.
    assert len(expected) > 1 and len(ranked) == len(expected) + 1
    ranked.clear()
    assert _every_page(client, name, args) == expected
    assert len(ranked) == len(expected)
    assert ("jev_promoted" in expected[0]) == (promote != "flags nothing")


def test_a_row_that_leaves_the_scope_while_jev_scores_is_not_returned(
    reg,  # noqa: F811
    client,  # noqa: F811
    monkeypatch,
):
    ids = corpus.seed(reg, fillers=0)
    score = _jev_scores([], PROMOTE)
    assert ids["merge"] in {
        row["id"] for row in ok(client, "search_decisions", {"query": QUERY})["items"]
    }

    def post(url, **kwargs):
        reg.db.execute(
            "UPDATE registry_decisions SET status = 'superseded' WHERE id = ?", (ids["merge"],)
        )
        return score(url, **kwargs)

    monkeypatch.setattr(jev, "_post", post)
    monkeypatch.setattr(jev, "key", lambda: "example")
    answer = ok(client, "search_decisions", {"query": QUERY})
    assert answer["jev_promoted"] == [ids["release"]]
    assert ids["merge"] not in {row["id"] for row in answer["items"]}


def test_a_trimmed_page_keeps_the_promoted_ids(reg, client, monkeypatch):  # noqa: F811
    from mira.registry import mcp

    corpus.seed(reg, fillers=0)
    monkeypatch.setattr(jev, "_post", _jev_scores([], PROMOTE))
    monkeypatch.setattr(jev, "key", lambda: "example")
    args = {"query": QUERY, "detail": "full", "limit": 50}
    whole = ok(client, "search_decisions", args)
    size = len(json.dumps(whole)) * 2
    monkeypatch.setattr(mcp.mcp_limits, "max_response_bytes", lambda: size * 3 // 4)
    trimmed = ok(client, "search_decisions", args)
    assert 0 < len(trimmed["items"]) < len(whole["items"])
    assert trimmed["jev_promoted"] == whole["jev_promoted"]


@pytest.mark.parametrize("state", ["off", 503, "timeout", "busy"])
def test_answers_are_unchanged_with_jev_off_or_unreachable(
    reg,  # noqa: F811
    client,  # noqa: F811
    monkeypatch,
    state,
):
    ids = corpus.seed(reg, fillers=0)
    calls = [
        ("search_decisions", {"query": QUERY}),
        ("search_decisions", {"query": QUERY, "detail": "full"}),
        ("search_decisions", {"query": QUERY, "limit": 1}),
        ("search_decisions", {"query": "Can I flatten vendor changes?"}),
        ("get_live_decisions", {"query": QUERY}),
        ("get_live_decisions", {"ids": [ids["merge"]]}),
        ("get_decision_chain", {"id": ids["merge"]}),
        ("get_context", {"repo": "example/widget", "paths": ["a.py"]}),
        ("ask_source_question", {"question": "Who may merge upstream commits?"}),
        ("list_missing_plain_summaries", {}),
        ("session_conflicts", {"session": "example"}),
        ("conflict_prompt_counts", {}),
        ("check_text_decisions", {"text": "Merge upstream commits.", "session": "example"}),
        ("explain_pr_decisions", {"repo": "example/widget", "pr_number": 1}),
    ]
    # The recorder is absent: this is the answer without this feature.
    with monkeypatch.context() as bare:
        for name in ("search", "read", "conflict", "judged"):
            bare.setattr(jev_records, name, lambda *a: None)
        before = [tool(client, name, args) for name, args in calls]
    if state != "off":
        monkeypatch.setattr(jev, "_post", _failing(state))
        monkeypatch.setattr(jev, "key", lambda: "example")
    if state == "busy":
        slots = threading.BoundedSemaphore(1)
        slots.acquire()
        monkeypatch.setattr(jev, "_slots", slots)
    after = [tool(client, name, args) for name, args in calls]
    assert after == before
    assert "jev_promoted" not in json.dumps(after)
    outcomes = {row[0] for row in rows(reg, "registry_jev_calls", "outcome")}
    assert outcomes == {"off": set(), 503: {"error"}}.get(state, {state})
    assert bool(rows(reg, "registry_jev_reads", "id")) == (state != "off")


async def test_a_write_answers_the_same_with_the_recorder_or_jev_failing(monkeypatch, tmp_path):
    async def write(name: str) -> dict:
        db = RegistryDB(path=str(tmp_path / name))
        reg, _, old_id = await _registry(db)  # noqa: F811
        result = await reg.put_object({**FIELDS, "title": NEW}, AGENT)
        jev_records.flush()
        db.close()
        assert result["judgments"][0]["existing_id"] == old_id
        # Ids and times differ between two databases. Compare the rest.
        judgments = [{**j, "existing_id": ""} for j in result["judgments"]]
        fields = sorted(result["object"])
        return {**result, "object": fields, "judgments": judgments, "conflicts": len(judgments)}

    recorded = await write("a.db")

    def broken(*args):
        raise RuntimeError("example")

    with monkeypatch.context() as failing:
        failing.setattr(jev_records, "_insert", broken)
        assert await write("b.db") == recorded

    # With Jev on, a write queues a later recheck. Its own verdicts stay the same.
    monkeypatch.setattr(jev, "_post", _failing("timeout"))
    monkeypatch.setattr(jev, "key", lambda: "example")
    queued = await write("c.db")
    assert queued.pop("conflict_check_reason") == "queued"
    assert queued == {**recorded, "conflict_check": "pending"}
    assert "found_by" not in json.dumps(recorded)


def test_a_slow_or_full_recorder_never_delays_a_search(reg, client, monkeypatch):  # noqa: F811
    corpus.seed(reg, fillers=0)
    monkeypatch.setattr(jev, "_post", _jev_scores([], PROMOTE))
    monkeypatch.setattr(jev, "key", lambda: "example")
    release = threading.Event()
    monkeypatch.setattr(jev_records, "_insert", lambda *a: release.wait(30))
    monkeypatch.setattr(jev_records, "_pending", threading.BoundedSemaphore(1))
    try:
        started = time.monotonic()
        for _ in range(3):
            assert ok(client, "search_decisions", {"query": QUERY})["jev_promoted"]
        assert time.monotonic() - started < 10
    finally:
        release.set()


def test_records_hold_no_wording_query_intent_or_caller(reg, client, monkeypatch):  # noqa: F811
    ids = corpus.seed(reg, fillers=0)
    calls: list = []
    monkeypatch.setattr(jev, "_post", _jev_scores(calls, PROMOTE))
    monkeypatch.setattr(jev, "key", lambda: "example")
    intent = "I am about to squash vendor changes to keep the log short."
    ok(client, "search_decisions", {"query": QUERY})
    for name in ("search_decisions", "get_live_decisions"):
        ok(client, name, {"query": QUERY, "intent": intent})
    assert [call["state"] for call in calls] == [QUERY, intent, intent]
    actor = Actor("agent", rp.READER_SUB, session="example-session")
    jev_records.read(reg, actor, [ids["merge"], "free text typed as an id"])
    jev_records.flush()
    stored = json.dumps(
        [
            reg.db.execute(f"SELECT * FROM {table}")
            for table in ("registry_jev_calls", "registry_jev_reads")
        ]
    )
    assert ids["merge"] in stored
    assert len(rows(reg, "registry_jev_calls", "id")) == len(calls)
    for text in (
        QUERY,
        intent,
        "squash vendor",
        "free text",
        rp.READER_SUB,
        "example-session",
        "Merge upstream",
    ):
        assert text not in stored


def _found_by(reg, obj) -> dict[str, str]:  # noqa: F811
    return {c["id"]: c["found_by"] for c in reg.conflict_candidates(obj, rp.reader())[0]}


async def test_each_candidate_names_the_step_that_found_it(reg, monkeypatch):  # noqa: F811
    person = Actor("human", rp.READER_SUB)
    made = {}
    for name, extra in {
        "anchor": {"anchors": [{"repo": "example/widget", "path": "a.py"}]},
        "concept": {"concepts": ["shelving"]},
        "word": {"title": "Zebra crates stay sealed."},
        "jev": {
            "title": "Lanterns burn overnight.",
            "plain_title": "Night lanterns",
            "plain_summary": "Lanterns are left on until morning.",
        },
    }.items():
        fields = {**FIELDS, "title": f"Example {name} rule.", **extra}
        made[name] = (await reg.put_object(fields, person))["object"]["id"]
    new = await reg.put_object(
        {
            **FIELDS,
            "title": "Zebra crates may be opened.",
            "anchors": [{"repo": "example/widget", "path": "a.py"}],
            "concepts": ["shelving"],
        },
        AGENT,
    )
    obj = reg.get(new["object"]["id"])
    code_only = {made[k]: k for k in ("anchor", "concept", "word")}
    assert _found_by(reg, obj) == code_only

    monkeypatch.setattr(jev, "_post", _jev_scores([], "Lanterns"))
    monkeypatch.setattr(jev, "key", lambda: "example")
    assert _found_by(reg, obj) == {**code_only, made["jev"]: "jev"}
    columns = ("mode", "outcome", "object_id", "promoted", "jev_only_ids", "word_ids")
    assert rows(reg, "registry_jev_calls", *columns) == [
        ("conflict", "ok", obj["id"], 1, json.dumps([made["jev"]]), "[]")
    ]


async def test_judge_turns_are_recorded_with_their_source(tmp_path):
    db = RegistryDB(path=str(tmp_path / "registry.db"))
    reg, _, old_id = await _registry(db)  # noqa: F811
    assert reg.get(old_id)["title"] == OLD
    result = await reg.put_object({**FIELDS, "title": NEW}, AGENT)
    relation = result["conflicts"][0]["relation"]
    assert rows(
        reg, "registry_conflict_judgments", "object_id", "candidate_id", "source", "relation"
    ) == [(result["object"]["id"], old_id, "word", relation)]
    db.close()


def _call(**fields) -> dict:
    base = {"mode": "search", "outcome": "ok", "reader": "r1", "created_at": 1000.0}
    return {**base, **fields}


def test_the_report_joins_reads_and_rulings(tmp_path):
    db = RegistryDB(path=str(tmp_path / "registry.db"))
    reg = Registry(db)  # noqa: F811

    def add(table, **row):
        jev_records._insert(reg, f"registry_{table}", row)

    both = {"word_ids": '["a", "b"]', "jev_only_ids": '["j"]'}
    add("jev_calls", **_call(**both, search_ms=900, latency_ms=300, after_first_ms=400))
    add("jev_calls", **_call(outcome="timeout", reader="r2", search_ms=6400, latency_ms=1500))
    # 5.1 s in all, 4.8 s without Jev: inside the deadline.
    add("jev_calls", **_call(reader="r3", search_ms=5100, latency_ms=300, after_first_ms=2000))
    add("jev_calls", **_call(mode="conflict", outcome="busy"))
    add("jev_calls", **_call(created_at=10.0, outcome="error"))  # Before the window.
    for reader, ids, at in (
        ("r1", ["j"], 1010.0),
        ("r1", ["a"], 1020.0),
        ("r1", ["z"], 1030.0),  # Names no row of the search.
        ("r2", ["j"], 1010.0),  # Another caller.
        ("r1", ["j"], 9999.0),  # Too late.
        ("r1", ["j"], 990.0),  # Before the search.
    ):
        add("jev_reads", reader=reader, decision_ids=json.dumps(ids), created_at=at)
    for new, old, source, relation in (
        ("n1", "o1", "word", "reverses"),
        ("n1", "o2", "anchor", "none"),
        ("n2", "o3", "jev", "narrows"),
        ("n2", "o3", "jev", "narrows"),  # Judged again: one contradiction.
        ("n3", "o4", "jev", "widens"),  # Not ruled on yet.
        ("n3", "o5", "jev", "none"),
    ):
        add(
            "conflict_judgments",
            object_id=new,
            candidate_id=old,
            source=source,
            relation=relation,
            created_at=1000.0,
        )
    for i, (new, old, status) in enumerate(
        (
            ("n1", "o1", "kept_existing"),
            ("o3", "n2", "superseded_existing"),
            ("n3", "o4", "active"),
        )
    ):
        db.execute(
            "INSERT INTO registry_relationships (id, source_id, target_id, type, status) "
            "VALUES (?, ?, ?, 'conflicts_with', ?)",
            (f"rel_{i}", new, old, status),
        )

    out = jev_report.report(db, since=500.0, follow_up_seconds=1800)
    assert out["follow_ups"] == {"reads": 2, "jev_only_reads": 1, "jev_only_share": 0.5}
    assert out["calls"]["search"]["outcomes"] == {"ok": 2, "timeout": 1}
    search = out["calls"]["search"]
    # The row with no after_first_ms is left out, not counted as zero.
    assert (search["after_first_ms_p50"], search["after_first_ms_p95"]) == (400, 2000)
    assert search["at_deadline"] == 0
    conflict = out["calls"]["conflict"]
    # Each kind of call on its own. The combined rate below stays.
    assert (search["timeout_plus_busy_rate"], conflict["timeout_plus_busy_rate"]) == (0.3333, 1.0)
    assert conflict["outcomes"] == {"busy": 1}
    assert (search["latency_ms_p95"], conflict["latency_ms_p95"]) == (1500, 0)
    add("jev_calls", **_call(reader="r4", search_ms=5300, latency_ms=300))
    again = jev_report.report(db, since=500.0, follow_up_seconds=1800)
    assert again["calls"]["search"]["at_deadline"] == 1
    assert out["conflicts"]["by_source"]["word"]["confirmed"] == 1
    assert out["conflicts"]["jev_only"] == {
        "judge_turns": 4,
        "compatible": 1,
        "compatible_rate": 0.25,
        "contradictions": 2,
        "confirmed": 1,
    }
    assert {k: v["value"] for k, v in out["measures"].items()} == {
        "follow_up_reads_naming_a_jev_only_row": 0.5,
        "confirmed_contradictions_jev_only_over_code_only": 1.0,
        "compatible_judge_turn_rate_jev_only_over_code_only": 0.5,
        "search_p95_seconds": 6.4,
        "timeout_plus_busy_rate": 0.5,
    }
    empty = jev_report.report(db, since=1e12, follow_up_seconds=1800)
    assert all(m["value"] is None for m in empty["measures"].values())
    db.close()


def test_the_report_command_prints_json(reg, capsys):  # noqa: F811
    assert jev_report.main(["--days", "1"]) == 0
    assert json.loads(capsys.readouterr().out)["calls"]["search"]["calls"] == 0
