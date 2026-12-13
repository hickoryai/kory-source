"""Exercise the import entry point, its worker envelope and decision projections."""

from __future__ import annotations

import asyncio
import json
import time
from collections import Counter

import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from mira.llm import kory
from mira.registry import plain_summaries as plain
from mira.registry import wording
from mira.registry.access import AccessDenied
from mira.registry.db import RegistryDB
from mira.registry.import_work import ImportWorkStore
from mira.registry.model import Actor
from mira.registry.service import Registry
from mira.tracing import otlp
from tests import registry_policy as rp
from tests.server_db import BACKENDS, fresh_database

AGENT = Actor("agent", "example-bot")
SOURCE_TEXT = "Increase archival retention for cold storage objects."
TITLE, SUMMARY = "Keep old files longer", "Give people more time to recover their files."


@pytest.fixture(params=BACKENDS)
def reg(request, tmp_path, monkeypatch):
    monkeypatch.setenv("REGISTRY_IMPORT_OPERATOR", rp.OPERATOR)
    monkeypatch.setenv("REGISTRY_PLAIN_SUMMARIES", "1")
    monkeypatch.setenv("REGISTRY_PLAIN_SUMMARY_MODEL", "example-model")
    monkeypatch.delenv("REGISTRY_PLAIN_SUMMARIES_HAND_TYPED", raising=False)
    monkeypatch.delenv("REGISTRY_PLAIN_SUMMARY_MAX_CALLS", raising=False)
    monkeypatch.delenv("REGISTRY_PLAIN_SUMMARY_BUDGET_SECONDS", raising=False)
    with rp.policy():
        if request.param == "sqlite":
            registry = Registry(RegistryDB(path=str(tmp_path / "registry.db")))
            yield registry
            registry.db.close()
        else:
            with fresh_database(request.param) as url:
                registry = Registry(RegistryDB(url=url))
                yield registry
                registry.db.close()


def decision(reg, kind=wording.BOT_STEERING, *, text=SOURCE_TEXT, **fields):
    obj = reg._blank("decision", AGENT)
    obj.update(corpus_id=rp.CORPUS, wording_source=kind, title=text, scope="org", **fields)
    return reg._write(obj, insert=True)["id"]


def job(reg, call=None):
    return plain.PlainSummaries(reg, access=rp.operator(), call=call)


def serialize(items, *, title=TITLE, summary=SUMMARY):
    return json.dumps(
        {"items": [{"id": item.id, "title": title, "summary": summary} for item in items]}
    )


def test_strict_json_and_wording():
    item = plain.Item("reg_example", wording.BOT_STEERING, SOURCE_TEXT, "", "", 0, 0, 0)
    assert plain.validate(serialize([item]), [item]) == {item.id: (TITLE, SUMMARY)}
    bad = {
        "invalid_json": [
            "prefix " + serialize([item]),
            serialize([item]).replace(item.id, "wrong"),
            serialize([item]).replace('"items":', '"items": [], "items":'),
        ],
        "invalid_title": [serialize([item], title="Two\nlines"), serialize([item], title="a" * 71)],
        "invalid_summary": [serialize([item], summary="One. Two. Three. Four.")],
        "forbidden_text": [
            serialize([item], summary=value)
            for value in (
                "See https://example.com.",
                "Ask user@example.com.",
                "It says “Hello”.",
                "Use ghp_0123456789abcdefghijklmnop.",
                "Visit example.org.",
            )
        ],
        "rejected_copy": [
            serialize([item], title="Archival—retention, FOR cold storage"),
            serialize([item], title="Archival retention for", summary="Cold storage needs it."),
        ],
    }
    for reason, replies in bad.items():
        for reply in replies:
            assert plain.validate(reply, [item]) == {item.id: reason}


def test_default_switches_and_batch_separation(reg, monkeypatch):
    private_id = decision(reg, wording.HAND_TYPED)
    public_ids = {decision(reg), decision(reg, wording.PROMPT_ANSWER)}
    batches = []

    def call(items, deadline):
        batches.append((items[0].kind, {item.id for item in items}))
        assert len({item.kind for item in items}) == 1
        return plain.validate(serialize(items), items)

    monkeypatch.setenv("REGISTRY_PLAIN_SUMMARIES", "0")
    monkeypatch.setenv("REGISTRY_PLAIN_SUMMARIES_HAND_TYPED", "1")
    assert job(reg, call).run(apply=True)["status"] == "disabled"
    assert batches == []
    assert not reg.db.execute("SELECT run_id FROM registry_import_runs")
    assert not reg.db.execute("SELECT id FROM registry_import_work")
    monkeypatch.setenv("REGISTRY_PLAIN_SUMMARIES", "1")
    monkeypatch.delenv("REGISTRY_PLAIN_SUMMARIES_HAND_TYPED")
    first = job(reg, call).run(apply=True)
    assert first["coverage"]["skipped_hand_typed"] == 1
    assert {oid for _, ids in batches for oid in ids} == public_ids
    assert job(reg).report()["coverage"] == first["coverage"]
    assert reg.get(private_id)["plain_summary"] == ""
    monkeypatch.setenv("REGISTRY_PLAIN_SUMMARIES_HAND_TYPED", "1")
    assert job(reg, call).run(apply=True)["coverage"]["written"] == 1
    assert batches[-1] == (wording.HAND_TYPED, {private_id})


def test_cap_retry_resume_and_cooldown(reg, monkeypatch):
    oid = decision(reg)
    monkeypatch.setenv("REGISTRY_PLAIN_SUMMARY_MAX_CALLS", "1")
    calls = []

    def call(items, deadline):
        calls.extend(item.prompt_item() for item in items)
        return plain.validate(serialize(items, title="archival retention for cold"), items)

    first = job(reg, call).run(apply=True)
    assert first["status"] == "incomplete"
    assert first["coverage"]["remaining"] == 1
    assert first["coverage"]["picked"] == 1
    assert len(calls) == 1 and "retry_reason" not in calls[0]
    second = job(reg, call).run(apply=True)
    assert second["run_id"] == first["run_id"]
    assert second["coverage"]["rejected_copy"] == 1
    assert calls[1]["retry_reason"] == "rejected_copy"
    assert job(reg, call).run(apply=True)["status"] == "incomplete"
    assert len(calls) == 2
    assert reg.get(oid)["plain_title"] == ""
    assert job(reg).report()["top_error_codes"] == {"rejected_copy": 1}
    reg.db.execute(
        "UPDATE registry_plain_summary_attempts SET last_at = ?", (reg.clock() - plain.COOLDOWN,)
    )
    job(reg, call).run(apply=True)
    assert len(calls) == 3 and "retry_reason" not in calls[2]


def test_recent_edits_precede_oldest_backlog(reg, monkeypatch):
    now = [1000.0]
    reg.clock = lambda: now[0]
    monkeypatch.setenv("REGISTRY_PLAIN_SUMMARY_MAX_CALLS", "1")
    monkeypatch.setattr(plain, "BATCH_SIZE", 2)
    oldest = decision(reg)
    now[0] = 1001.0
    older = decision(reg)
    now[0] = 1002.0
    later = decision(reg)
    pending = decision(reg)
    now[0] = 1010.0
    picked = []

    def call(items, deadline):
        picked.extend(item.id for item in items)
        return plain.validate(serialize(items), items)

    assert job(reg, call).run(apply=True)["status"] == "incomplete"
    assert picked == [oldest, older]
    now[0] = 1020.0
    obj = reg.get(pending)
    obj["title"] += " Revised."
    reg._write(obj)
    monkeypatch.setenv("REGISTRY_PLAIN_SUMMARY_MAX_CALLS", "2")
    assert job(reg, call).run(apply=True)["status"] == "complete"
    assert picked == [oldest, older, pending, later]


def test_time_budget_revision_guard_and_live_put(reg, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(plain, "time", type("Clock", (), {"monotonic": lambda: clock[0]}))
    monkeypatch.setenv("REGISTRY_PLAIN_SUMMARY_BUDGET_SECONDS", "1")
    live = asyncio.run(
        reg.put_object(
            {
                "title": SOURCE_TEXT,
                "session": "synthetic",
                "branch": "test",
                "repo": "example/project",
            },
            AGENT,
        )
    )["object"]
    assert live["plain_title"] == ""
    other = decision(reg, wording.PROMPT_ANSWER)
    calls = []

    def call(items, deadline):
        calls.extend(item.id for item in items)
        assert deadline == 101
        clock[0] = 102
        for item in items:
            obj = reg.get(item.id)
            obj["title"] += " Revised."
            reg._write(obj)
        return plain.validate(serialize(items), items)

    first = job(reg, call).run(apply=True)
    assert first["status"] == "incomplete"
    assert first["coverage"]["remaining"] == 2
    assert len(calls) == 1
    assert reg.get(calls[0])["plain_summary"] == ""
    second = job(reg, lambda items, end: plain.validate(serialize(items), items)).run(apply=True)
    assert second["run_id"] == first["run_id"]
    assert second["coverage"]["written"] == 2
    assert reg.get(other)["plain_summary"] == SUMMARY
    assert reg.get(live["id"])["plain_title"] == TITLE
    obj = reg.get(live["id"])
    obj["summary"] = "Updated live wording."
    reg._write(obj)
    assert reg.get(live["id"])["plain_title"] == reg.get(live["id"])["plain_summary"] == ""


@pytest.mark.parametrize("field", ["title", "summary", "body"])
def test_import_edit_clears_summary_in_same_write(reg, field):
    item = {"kind": "decision", "source_id": "synthetic", "title": SOURCE_TEXT, "source_version": 1}
    created = reg.import_items("github", [item], AGENT, corpus=rp.CORPUS_TAG)[0]
    oid = created["object_id"]
    assert (
        job(reg, lambda items, end: plain.validate(serialize(items), items)).run(apply=True)[
            "coverage"
        ]["written"]
        == 1
    )
    # A source version that leaves the wording alone preserves the generated text.
    reg.import_items("github", [item | {"source_version": 2}], AGENT, corpus=rp.CORPUS_TAG)
    assert reg.get(oid)["plain_summary"] == SUMMARY
    reg.import_items(
        "github",
        [item | {"source_version": 3, field: "Source revised this."}],
        AGENT,
        corpus=rp.CORPUS_TAG,
    )
    assert reg.get(oid)["plain_title"] == reg.get(oid)["plain_summary"] == ""


def test_trace_and_transport_success_and_failure(reg, monkeypatch, caplog):
    monkeypatch.setenv("REGISTRY_PLAIN_SUMMARIES_HAND_TYPED", "1")
    private = "Sensitive synthetic original for a private row."
    raw_failure = "UNUSABLE SYNTHETIC RAW RESPONSE"
    oid = decision(reg, wording.HAND_TYPED, text=private)
    decision(reg, wording.PROMPT_ANSWER)
    decision(reg, body=f'The bot quoted this: "{private}"')
    store = ImportWorkStore(reg)
    exporter = InMemorySpanExporter()
    tracer_provider = TracerProvider()
    tracer_provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(otlp, "_provider", tracer_provider)
    monkeypatch.setattr(kory.KoryProvider, "_resolve_tracer", lambda _: otlp.traced_llm_call)
    attempts = Counter()

    async def answer(_):
        item = store.claim()
        assert item["plain_summary"] is True
        body = item["body"]
        work_id = item["work_id"].split(":")[0]
        assert store.admitted(store.get(work_id))
        if private in body["prompt"]:
            attempts["private"] += 1
            if attempts["private"] == 1:
                payload = {"error": "timeout", "detail": raw_failure}
            else:
                assert "retry_reason" in body["prompt"]
                payload = {"text": raw_failure}
        else:
            attempts["public"] += 1
            # Use the id from the prompt produced by the pass.
            from re import search

            match = search(r'"id": "([^"]+)"', body["prompt"])
            assert match is not None
            payload = {
                "text": json.dumps(
                    {"items": [{"id": match[1], "title": TITLE, "summary": SUMMARY}]}
                )
            }
        assert store.answer(
            item["work_id"],
            payload | {"actual_model": body["model"], "usage": {"input_tokens": 12}},
        )
        assert store.get(work_id)
        assert store.claim() is None

    monkeypatch.setattr("mira.registry.import_work.asyncio.sleep", answer)
    with caplog.at_level("INFO"):
        result = job(reg).run(apply=True)
    assert result["coverage"]["invalid"] == 1
    assert result["coverage"]["written"] == 2
    assert attempts == {"private": 2, "public": 2}
    assert job(reg).report()["top_error_codes"] == {"invalid_json": 1}
    assert not reg.db.execute("SELECT id FROM registry_import_work")
    assert private not in caplog.text and raw_failure not in caplog.text
    assert SUMMARY not in caplog.text
    spans = exporter.get_finished_spans()
    assert len(spans) == 4
    for span in spans:
        attrs = span.attributes
        assert "mira.response_text" not in attrs
        assert raw_failure not in str(attrs) and raw_failure not in str(span.events)
        meta = json.loads(attrs["mira.metadata"])
        assert meta["system_prompt"] == plain.SYSTEM_PROMPT
        assert meta["requested_model"] == "example-model"
        assert len(meta["items"][0]["sha256"]) == 64
        assert meta["items"][0]["chars"] > 0
        assert meta["outcomes"]
        if meta["items"][0]["id"] == oid:
            assert "mira.prompt_text" not in attrs
            assert private not in str(attrs) and private not in str(span.events)
        else:
            assert SOURCE_TEXT in attrs["mira.prompt_text"]
            assert private not in attrs["mira.prompt_text"]
            assert attrs["gen_ai.usage.input_tokens"] == 12
    tracer_provider.shutdown()


def test_admission_and_sweep(reg, monkeypatch):
    oid = decision(reg)
    store = ImportWorkStore(reg)
    run_ids = []

    def call(items, deadline):
        [(run_id, stream)] = reg.db.execute("SELECT run_id, stream FROM registry_import_runs")
        run_ids.append(run_id)
        assert stream == plain.plain_summary_stream(rp.CORPUS)
        body = {"prompt": "synthetic", "model": "example-model", "timeout_seconds": 10}
        failed = store.enqueue(run_id, rp.CORPUS, body, time.time() + 60)
        item = store.claim()
        assert store.answer(item["work_id"], {"error": "timeout"})
        assert store.get(failed)["state"] == "failed"
        expired = store.enqueue(run_id, rp.CORPUS, body, time.time() - 1)
        reg.db.execute(
            "UPDATE registry_import_runs SET stream = 'unadmitted' WHERE run_id = ?", (run_id,)
        )
        assert not store.admitted(store.get(expired))
        with pytest.raises(AccessDenied):
            store.enqueue(run_id, rp.CORPUS, body, time.time() + 60)
        reg.db.execute(
            "UPDATE registry_import_runs SET stream = ? WHERE run_id = ?", (stream, run_id)
        )
        return dict.fromkeys((oid,), "failed")

    monkeypatch.setenv("REGISTRY_PLAIN_SUMMARY_MAX_CALLS", "1")
    assert job(reg, call).run(apply=True)["status"] == "incomplete"
    assert len(reg.db.execute("SELECT id FROM registry_import_work")) == 2

    def next_call(items, deadline):
        assert not reg.db.execute("SELECT id FROM registry_import_work")
        return plain.validate(serialize(items), items)

    completed = job(reg, next_call).run(apply=True)
    assert completed["status"] == "complete"
    assert completed["run_id"] == run_ids[0]
