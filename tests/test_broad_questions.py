"""A broad decision-history question answers as before and does not stop the server (HAI-16656)."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from decimal import Decimal

import pytest
from fastapi.responses import JSONResponse

from mira.registry import Actor, compact_results, mcp, questions, set_registry
from mira.registry.answer_copy import SharedRow, json_copy, json_sizes
from mira.registry.db import RegistryDB
from mira.registry.provenance import ProvenanceStore
from mira.registry.questions import _REVISION_VIEW, QuestionService, _attr_view
from mira.registry.service import Registry, new_id
from mira.registry.wording import HIDDEN, WORDING_FIELDS, present, viewer_for_actor
from tests import registry_policy as rp
from tests.gc_pause import no_gc_pause
from tests.test_history_question_reads import PATH, READERS, TYPIST, reg, world  # noqa: F401
from tests.test_source_questions import REPO, _decision, _max_lag, snapshot

ODD = {
    "text": 'He said "no" \\ then\nléft \u2028 😀 \x00',
    "é": {"nested": ["ü", {"a": 1.5, "b": None, "c": True}], "empty": {}, "none": []},
    "pair": (1, ("x", {})),
    "money": Decimal("1.20"),
    7: {True: "flag", None: [Decimal("3")]},
}


def _compact(value) -> str:
    return json.dumps(value, default=str, separators=(",", ":"))


def test_a_copy_in_pieces_is_the_json_copy():
    assert json_copy(ODD) == json.loads(json.dumps(ODD, default=str))
    row = SharedRow({"evidence_id": "e", "at": Decimal("1")})
    copied = json_copy({"a": [row], "b": [row]})
    assert copied == {
        "a": [{"evidence_id": "e", "at": "1"}],
        "b": [{"evidence_id": "e", "at": "1"}],
    }
    assert copied["a"][0] is copied["b"][0] and copied["a"][0] is not row


@pytest.mark.parametrize("value", [ODD, {}, [], {"a": 1}, "ü", [SharedRow({"q": '"'})] * 3])
def test_sizes_in_pieces_are_the_sizes_of_the_json(value):
    text = _compact(value)
    body = json.dumps(value, default=str, separators=(",", ":"), ensure_ascii=False)
    assert json_sizes(value) == (len(body.encode()), len(json.dumps(text)) - 2)


LONG = [
    ["a", "é", 1] * 300,
    {f"k{n}": n for n in range(700)},
    SharedRow({f'"{n}': "ü" for n in range(700)}),
    [*range(600), {"x": [1]}, *range(600)],
    {**dict.fromkeys(range(600), "v"), "nested": {"y": ["z"] * 600}},
]


@pytest.mark.parametrize("value", LONG)
def test_a_long_container_is_measured_exactly_and_stops_part_way(value):
    body = json.dumps(value, separators=(",", ":"), ensure_ascii=False)
    assert json_sizes(value) == (len(body.encode()), len(json.dumps(_compact(value))) - 2)
    calls = []

    def second_call_stops():
        calls.append(1)
        if len(calls) == 2:
            raise TimeoutError

    with pytest.raises(TimeoutError):
        json_sizes(value, second_call_stops)


def test_the_measured_size_is_the_size_of_the_reply():
    payload = json_copy(ODD)
    size = len(JSONResponse(mcp._tool_success("id-1", payload)).body)
    assert mcp._reply_size("id-1", payload) == size


@pytest.mark.parametrize("kind", ["short", "full", "judge", "matches", "judged", "judged full"])
async def test_every_answer_is_refused_at_the_byte_where_it_no_longer_fits(
    reg,  # noqa: F811
    world,  # noqa: F811
    monkeypatch,
    kind,
):
    """Also refused before the reply is made, and not on the event loop."""
    monkeypatch.setattr(mcp, "context_for_actor", lambda actor: rp.reader())
    history = {"question": "why sessions last days", "repo": REPO, "paths": [PATH]}
    arguments = {
        "short": history,
        "full": {**history, "detail": "full"},
        "judge": {**history, "detail": "full", "judge": True},
        "matches": {"question": "sessions last days"},
        "judged": {"question": "why?", "judgment_token": "t"},
        "judged full": {"question": "why?", "judgment_token": "t", "detail": "full"},
    }[kind]

    async def judged(*args):
        return {"kind": "judged", "answer": ["é" * 500], "read_only": True}

    async def found(*args, **kwargs):
        return {"judgment_status": "unjudged", "matches": [{"id": "dec_1", "title": "é" * 50}]}

    monkeypatch.setattr(mcp, "_judged_question", judged)
    monkeypatch.setattr(mcp, "_question_matches", found)
    reply = await _call("ask_source_question", arguments, READERS[0])
    assert not reply["isError"]
    size = len(JSONResponse({"jsonrpc": "2.0", "id": 1, "result": reply}).body)
    monkeypatch.setattr(mcp.mcp_limits, "max_response_bytes", lambda: size)
    assert await _call("ask_source_question", arguments, READERS[0]) == reply

    made, measured = [], []
    success, reply_size = mcp._tool_success, mcp._reply_size

    def make(msg_id, payload):
        made.append(payload)
        return success(msg_id, payload)

    def measure(*args):
        measured.append(threading.current_thread() is threading.main_thread())
        return reply_size(*args)

    monkeypatch.setattr(mcp, "_tool_success", make)
    monkeypatch.setattr(mcp, "_reply_size", measure)
    monkeypatch.setattr(mcp.mcp_limits, "max_response_bytes", lambda: size - 1)
    refused = await _call("ask_source_question", arguments, READERS[0])
    assert refused["isError"] and f"answer is {size} bytes" in refused["content"][0]["text"]
    assert not any(made) and measured and not any(measured)


def test_a_shared_row_has_no_field_that_hiding_words_reads():
    read = {
        *WORDING_FIELDS,
        *("id", "existing_id", "object_id", "approved_id", "source_id", "target_id"),
        *("first_id", "second_id", "source_object_id", "target_object_id", "typed_by"),
        *("quote", "original_text", "claim_text", "existing_title", "object"),
        *("new_clause", "existing_clause", "source_clause", "target_clause"),
    }
    assert read.isdisjoint(_attr_view({})) and read.isdisjoint(_REVISION_VIEW)


async def _answers(registry) -> list[dict]:
    service = QuestionService(registry, snapshot=snapshot())
    return [
        service.decision_history(REPO, [PATH], [], rp.reader()),
        await service.explain_pr_decisions(REPO, 7, rp.reader()),
    ]


@pytest.mark.parametrize("shown", [1, 3, 20])
async def test_both_details_read_as_they_did_from_a_whole_copy(reg, world, shown, monkeypatch):  # noqa: F811
    monkeypatch.setattr(compact_results, "ANSWER_FINDINGS", shown)
    hidden = 0
    for answer in await _answers(reg):
        for actor in READERS:
            whole = json.loads(json.dumps(answer, default=str))
            whole = mcp._with_agent_names(
                reg, present(reg.db, whole, viewer_for_actor(actor)), actor
            )
            assert _compact(mcp._present_for(reg, answer, actor)) == _compact(whole)
            short = mcp._present_for(reg, compact_results.answer_parts(answer), actor)
            reply = compact_results.answer(short)
            assert _compact(reply) == _compact(compact_results.answer(whole))
            hidden += HIDDEN in _compact(reply)
    assert hidden or shown == 1


async def test_hidden_wording_stays_hidden_in_both_replies(reg, world, monkeypatch):  # noqa: F811
    monkeypatch.setattr(mcp, "context_for_actor", lambda actor: rp.reader())
    private = "sessions of kind 2 "
    for detail in ("short", "full"):
        for who, may_read in ((TYPIST, True), ("sam@example.com", False)):
            result = await _ask(Actor("human", who), detail)
            assert not result["isError"]
            assert (private in json.dumps(result)) is may_read, (detail, who)


async def _ask(actor: Actor, detail: str) -> dict:
    arguments = {"question": "why?", "repo": REPO, "paths": [PATH], "detail": detail}
    return await _call("ask_source_question", arguments, actor)


async def _call(name: str, arguments: dict, actor: Actor) -> dict:
    params = {"name": name, "arguments": arguments}
    message = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}
    return (await mcp.handle_message(message, actor))["result"]


async def test_a_question_does_not_wait_for_the_threads_other_calls_hold(
    reg,  # noqa: F811
    world,  # noqa: F811
    monkeypatch,
):
    monkeypatch.setattr(mcp, "context_for_actor", lambda actor: rp.reader())
    monkeypatch.setattr(questions, "default_snapshot", snapshot())
    loop = asyncio.get_running_loop()
    release = threading.Event()
    loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
    # Every shared thread and both threads that make decision replies.
    pools = [None, mcp._reply_executor, mcp._reply_executor]
    held = [threading.Event() for _ in pools]
    blocked = [
        loop.run_in_executor(pool, lambda on=on: (on.set(), release.wait(30)))
        for pool, on in zip(pools, held, strict=True)
    ]
    try:
        assert all(on.wait(5) for on in held)
        history = await asyncio.wait_for(_ask(READERS[0], "full"), 10)
        explained = await asyncio.wait_for(
            _call("explain_pr_decisions", {"repo": REPO, "pr_number": 7}, READERS[0]), 10
        )
    finally:
        release.set()
        await asyncio.gather(*blocked)
    assert history["structuredContent"]["kind"] == "decision_history"
    assert explained["structuredContent"]["kind"] == "pr_decisions"


async def _workers_exit() -> None:
    """Wait for the workers of timed-out questions, which run on after the reply."""
    taken = []
    try:
        for _ in range(questions._QUESTION_CONCURRENCY):
            taken.append(await asyncio.to_thread(questions._question_slots.acquire, timeout=10))
    finally:
        if any(taken):
            questions._question_slots.release(sum(taken))
    assert all(taken)


@pytest.mark.parametrize("module", [questions, mcp])
async def test_measuring_an_answer_stops_with_the_question_and_holds_its_slot(
    reg,  # noqa: F811
    world,  # noqa: F811
    monkeypatch,
    module,
):
    """``questions`` measures the answer for the log, ``mcp`` measures the reply."""
    monkeypatch.setattr(mcp, "context_for_actor", lambda actor: rp.reader())
    monkeypatch.setattr(questions, "QUESTION_SECONDS", 1.5)
    release, ended, presented = threading.Event(), [], []
    present_for = mcp._present_for

    def slow(value, check):
        assert release.wait(10)
        try:
            return json_sizes(value, check)
        except Exception as exc:
            ended.append(type(exc).__name__)
            raise

    def seen(*args):
        presented.append(1)
        return present_for(*args)

    monkeypatch.setattr(module, "json_sizes", slow)
    monkeypatch.setattr(mcp, "_present_for", seen)
    try:
        result = await asyncio.wait_for(_ask(READERS[0], "full"), 8)
        assert "at presentation; narrow it" in json.dumps(result)
        free = [questions._question_slots.acquire(blocking=False) for _ in range(2)]
        questions._question_slots.release(sum(free))
        assert sum(free) == questions._QUESTION_CONCURRENCY - 1
    finally:
        release.set()
        await _workers_exit()
    assert ended == ["QuestionTimeout" if module is questions else "DecisionSearchTimeout"]
    assert len(presented) == (0 if module is questions else 1)


# ── a question as broad as production's ─────────────────────────────────

DECISIONS, ANCHORS, SHARED = 200, 33, 1000


@pytest.fixture(scope="module")
def broad(tmp_path_factory):
    """200 decisions on one file, 6,600 code locations, one source with 1,000 attributions."""
    registry = Registry(RegistryDB(path=str(tmp_path_factory.mktemp("broad") / "r.db")))
    set_registry(registry)
    store = ProvenanceStore(registry)
    source = ""
    with ExitStack() as stack:
        stack.enter_context(rp.policy())
        for n in range(DECISIONS):
            text = f"We decided that sessions of kind {n} last {n + 1} full days for everyone."
            oid, eid = _decision(registry, store, f"{REPO}#{1000 + n}", text)
            source = source or eid
            for k in range(ANCHORS):
                store.add_anchor_evidence(
                    oid,
                    corpus_id=rp.CORPUS,
                    repository=REPO,
                    observed_commit=f"c{k}",
                    path=PATH,
                    qualified_name=f"fn{k}",
                    resolution_status="exact",
                    evidence_id=eid,
                )
            store.add_decision_evidence(
                oid, source, role="support", quote="We", start=0, end=2, corpus_id=rp.CORPUS
            )
        for _ in range(SHARED):
            registry.db.execute(
                "INSERT INTO registry_attributions (attribution_id, evidence_id, object_id, role, "
                "actor_kind, original_identity, normalization_version, field_states, corpus_id, "
                "created_at) VALUES (?, ?, '', 'importer', 'agent', 'x', '1', '{}', ?, 1)",
                (new_id("att_"), source, rp.CORPUS),
            )
        yield registry
    set_registry(None)
    registry.db.close()


@pytest.mark.parametrize("detail", ["short", "full"])
async def test_a_broad_question_ends_in_time_and_leaves_the_loop_free(broad, detail):
    started = time.monotonic()
    with no_gc_pause():
        task = asyncio.ensure_future(_ask(Actor("human", rp.READER_SUB), detail))
        lag = await _max_lag(task)
        result = await task
    assert time.monotonic() - started < questions.QUESTION_SECONDS
    assert lag < 1.0
    if detail == "full":  # Far over the reply limit, as before.
        assert result["isError"] and "over the 1000000-byte limit" in result["content"][0]["text"]
        return
    answer = result["structuredContent"]
    assert answer["kind"] == "decision_history" and answer["verdict"] == "history"
    assert answer["decisions_total"] == DECISIONS and len(answer["decisions"]) == 20
    assert all(d["quote"] and d["source_url"] for d in answer["decisions"])


async def test_the_timeout_log_names_every_stage_and_the_answer_size(broad, monkeypatch, caplog):
    budgets = []
    init = questions._Budget.__init__

    def record(self, *args, **kwargs):
        init(self, *args, **kwargs)
        budgets.append(self)

    def stuck(reader, payload, actor):
        time.sleep(budgets[0].remaining() + 0.5)
        return payload

    monkeypatch.setattr(questions._Budget, "__init__", record)
    monkeypatch.setattr(questions, "QUESTION_SECONDS", 6.0)
    monkeypatch.setattr(mcp, "_present_for", stuck)
    caplog.set_level(logging.WARNING, logger="mira.registry.questions")
    try:
        result = await _ask(Actor("human", rp.READER_SUB), "short")
    finally:
        await _workers_exit()  # Before the database closes.
    assert "within its 6s budget at presentation; narrow it" in json.dumps(result)
    [line] = [m for m in caplog.messages if m.startswith("Source question timed out:")]
    for stage in ("worker admission", "database connection", "anchored", "graph", "citations"):
        assert f"{stage} " in line
    unfinished = re.search(r"presentation (\d+\.\d\d)s unfinished; answer (\d+) bytes\)", line)
    assert unfinished and float(unfinished[1]) > 0
    assert int(unfinished[2]) > 100_000_000
    assert line.endswith(" at presentation")
