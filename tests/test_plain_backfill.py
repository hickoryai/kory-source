"""The one-time plain wording backfill on synthetic records only.

The model is a mocked Vertex transport. Every test checks that the synthetic
original wording, and any model output that echoes it, never reaches stdout,
logs, trace spans, or any stored row other than the decision's own fields.
"""

from __future__ import annotations

import asyncio
import json
import logging

import httpx
import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from mira.registry import Actor, decision_backfill, imports, run_lock
from mira.registry import plain_backfill as pb
from mira.registry.db import RegistryDB
from mira.registry.service import Registry
from mira.tracing import otlp
from tests import registry_policy as rp

ACTOR = Actor("agent", "synthetic-importer")
ORIGINAL = "The violet harbor lantern protocol remains our policy."
SECRET_WORDS = ("violet harbor", "lantern protocol")
PAIR = {"plain_title": "Keep the usual dock light rule", "plain_summary": "We still follow it."}
ECHO = {"plain_title": "Echo", "plain_summary": "The violet harbor lantern protocol stays."}
TARGET = pb.VertexTarget("synthetic-project", "us-east5", "claude-sonnet-5-5")
MEMBER = rp.OPERATOR
TOKEN = "synthetic-token"
NOW = 1_800_000_000.0
LOGGING_OFF = {"loggingConfig": {"enabled": False}}
NOT_FOUND = object()


def _attestation(age=3600.0, **changes):
    from datetime import UTC, datetime

    entry = {
        "value": True,
        "receipt": "https://tracker.example.com/approvals/synthetic-1",
        "attested_by": "owner@example.com",
        "attested_at": datetime.fromtimestamp(NOW - age, UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    return entry | changes


def _evidence(**changes):
    evidence = {
        "project": TARGET.project,
        "location": TARGET.location,
        "model": TARGET.model,
        "import_identity": MEMBER,
        "attestations": {kind: _attestation() for kind in pb.ATTESTATIONS},
    }
    return evidence | changes


@pytest.fixture
def registry(tmp_path):
    with rp.policy():
        reg = Registry(RegistryDB(path=str(tmp_path / "registry.db")))
        yield reg
        reg.db.close()


@pytest.fixture
def spans(monkeypatch):
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(otlp, "_provider", provider)
    return exporter


HUMAN = {"kind": "human", "identity": "person@example.com"}


def _decisions(registry, count=1, author=HUMAN):
    ids = []
    for n in range(count):
        item = {"kind": "decision", "source_id": f"synthetic-{n}", "title": ORIGINAL}
        if author:
            item["source_author"] = author
        [result] = registry.import_items("github", [item], ACTOR, corpus=rp.CORPUS_TAG)
        ids.append(result["object_id"])
    return ids


def _reply(pair=PAIR, stop="end_turn", text=None):
    return {
        "type": "message",
        "role": "assistant",
        "content": [{"type": "text", "text": text if text is not None else json.dumps(pair)}],
        "stop_reason": stop,
        "usage": {"input_tokens": 50, "output_tokens": 20},
    }


def _vertex(predict, *, logging_config=LOGGING_OFF, audit=None, seen=None):
    """A mocked Vertex and Resource Manager. ``predict`` maps a request to a response."""

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == f"Bearer {TOKEN}"
        url = str(request.url)
        if url == TARGET.logging_config_url:
            if logging_config is NOT_FOUND:
                return httpx.Response(404, json={"error": {"status": "NOT_FOUND"}})
            if isinstance(logging_config, str):
                return httpx.Response(200, text=logging_config)
            return httpx.Response(200, json=logging_config)
        if url == TARGET.iam_policy_url:
            return httpx.Response(200, json=audit or {"bindings": []})
        assert url == TARGET.predict_url
        body = json.loads(request.content)
        if seen is not None:
            seen.append(body)
        return predict(body)

    return httpx.Client(transport=httpx.MockTransport(handler))


def _tables(registry) -> dict[str, list]:
    conn = registry.db._conn
    names = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
    return {name: conn.execute(f'SELECT * FROM "{name}"').fetchall() for name in names}


def _mentions(value) -> bool:
    text = json.dumps(value, default=str).lower()
    return any(words in text for words in SECRET_WORDS)


def _assert_private(registry, before, spans, caplog, capsys=None):
    for span in spans.get_finished_spans():
        assert not _mentions(dict(span.attributes or {}))
        assert not span.events
        assert span.name == "kory_source.plain_backfill.complete"
    assert not _mentions([r.getMessage() for r in caplog.records])
    if capsys is not None:
        captured = capsys.readouterr()
        assert not _mentions(captured.out + captured.err)
    after = _tables(registry)
    for name, rows in after.items():
        if name != "registry_decisions":
            # Only the decision row itself may carry its original wording.
            assert [r for r in rows if _mentions(r)] == [
                r for r in before.get(name, []) if _mentions(r)
            ], name


def _apply(registry, client, **kw):
    return asyncio.run(
        pb.apply(
            registry,
            rp.operator(),
            client,
            TARGET,
            kw.pop("token_source", lambda: TOKEN),
            MEMBER,
            kw.pop("evidence", _evidence()),
            max_records=kw.pop("max_records", 10),
            from_start=kw.pop("from_start", False),
            tracer=otlp.traced_llm_call,
            now=NOW,
        )
    )


def test_success_writes_pair_once_and_replays_idempotently(registry, spans, caplog):
    caplog.set_level(logging.DEBUG)
    [oid] = _decisions(registry)
    before = _tables(registry)
    seen: list = []
    client = _vertex(lambda body: httpx.Response(200, json=_reply()), seen=seen)

    report = _apply(registry, client)

    assert report["checks"] == dict.fromkeys(
        (
            "model_allowlist",
            "regional_endpoint",
            "evidence_inherited_audit_logs",
            "evidence_cvp",
            "request_response_logging",
            "data_access_audit_logs",
            "metadata_tracing",
        ),
        "pass",
    )
    assert report["outcomes"] == {"written": 1}
    row = registry.get(oid)
    assert {k: row[k] for k in PAIR} == PAIR
    assert row["title"] == ORIGINAL  # Original wording is preserved.
    [body] = seen
    assert body["anthropic_version"] == pb.ANTHROPIC_VERSION
    assert "cache_control" not in json.dumps(body)
    assert "tools" not in body and not body.get("stream")
    [span] = spans.get_finished_spans()
    assert json.loads(span.attributes["mira.metadata"])["mode"] == "one_time_backfill"
    assert span.attributes["gen_ai.usage.output_tokens"] == 20
    assert "mira.prompt_text" not in span.attributes
    assert "mira.response_text" not in span.attributes
    _assert_private(registry, before, spans, caplog)

    # A second run finds nothing to do and calls no model.
    seen.clear()
    assert _apply(registry, client)["outcomes"] == {}
    assert seen == []


@pytest.mark.parametrize(
    ("respond", "outcome"),
    [
        (lambda b: httpx.Response(200, json=_reply(stop="refusal", text="")), "refused"),
        (lambda b: httpx.Response(200, json=_reply(stop="max_tokens")), "incomplete"),
        (lambda b: httpx.Response(200, json=_reply(text=ORIGINAL)), "bad_response"),
        (lambda b: httpx.Response(200, json=_reply(ECHO)), "rejected"),
        (lambda b: httpx.Response(400, json={"error": {"message": ORIGINAL}}), "http_400"),
        (lambda b: httpx.Response(500, text=f"upstream echoed: {ORIGINAL}"), "http_500"),
        (lambda b: (_ for _ in ()).throw(httpx.ReadTimeout(ORIGINAL)), "timeout"),
        (lambda b: (_ for _ in ()).throw(httpx.ConnectError(ORIGINAL)), "transport_error"),
        (lambda b: (_ for _ in ()).throw(ValueError(ORIGINAL)), "client_error"),
    ],
)
def test_refusals_and_errors_write_nothing_and_leak_nothing(
    registry, spans, caplog, respond, outcome
):
    caplog.set_level(logging.DEBUG)
    [oid] = _decisions(registry)
    before = _tables(registry)

    report = _apply(registry, _vertex(respond))

    assert report["outcomes"] == {outcome: 1}
    assert registry.get(oid)["plain_summary"] == ""
    [span] = spans.get_finished_spans()
    assert span.attributes["kory_source.backfill.outcome"] in {outcome, "ok"}
    _assert_private(registry, before, spans, caplog)


@pytest.mark.parametrize("author", [HUMAN, None])
def test_echo_of_any_original_wording_is_rejected(registry, spans, caplog, author):
    caplog.set_level(logging.DEBUG)
    [oid] = _decisions(registry, author=author)
    before = _tables(registry)
    report = _apply(registry, _vertex(lambda b: httpx.Response(200, json=_reply(ECHO))))
    assert report["outcomes"] == {"rejected": 1}
    assert registry.get(oid)["plain_summary"] == ""
    _assert_private(registry, before, spans, caplog)


@pytest.mark.parametrize(
    ("logging_config", "audit", "check", "result"),
    [
        (
            {"loggingConfig": {"enabled": True, "samplingRate": 1}},
            None,
            "request_response_logging",
            "logging_not_disabled",
        ),
        (
            {"loggingConfig": {"samplingRate": 0.1}},
            None,
            "request_response_logging",
            "logging_not_disabled",
        ),
        (
            {"loggingConfig": {"enabled": False, "enableOtelLogging": True}},
            None,
            "request_response_logging",
            "logging_not_disabled",
        ),
        (
            {"loggingConfig": {"enabled": False}, "dataSharingEnabledProvider": "ANTHROPIC"},
            None,
            "request_response_logging",
            "partner_sharing_enabled",
        ),
        # A 404 is ambiguous (wrong path, hidden resource), so it is not proof.
        (NOT_FOUND, None, "request_response_logging", "not_configured_unverified"),
        ({}, None, "request_response_logging", "unrecognized_config"),
        ({"loggingConfig": None}, None, "request_response_logging", "unrecognized_config"),
        (
            {"loggingConfig": {"enabled": False, "futureField": 1}},
            None,
            "request_response_logging",
            "unrecognized_config",
        ),
        (
            {"loggingConfig": {"enabled": False}, "other": {}},
            None,
            "request_response_logging",
            "unrecognized_config",
        ),
        (
            {"loggingConfig": {"enabled": "false"}},
            None,
            "request_response_logging",
            "logging_not_disabled",
        ),
        ("not json", None, "request_response_logging", "unparsed"),
        (
            LOGGING_OFF,
            {
                "auditConfigs": [
                    {"service": "allServices", "auditLogConfigs": [{"logType": "DATA_READ"}]}
                ]
            },
            "data_access_audit_logs",
            "data_access_audit_enabled",
        ),
    ],
)
def test_preflight_fails_closed_before_any_model_call(
    registry, spans, logging_config, audit, check, result
):
    _decisions(registry)
    seen: list = []
    client = _vertex(
        lambda b: httpx.Response(200, json=_reply()),
        logging_config=logging_config,
        audit=audit,
        seen=seen,
    )
    report = _apply(registry, client)
    assert report["checks"][check] == result
    assert report["refused"] == "preflight_failed"
    assert seen == [] and not spans.get_finished_spans()


def _variant(kind, **changes):
    evidence = _evidence()
    evidence["attestations"] = dict(evidence["attestations"])
    if changes.pop("drop", False):
        del evidence["attestations"][kind]
    else:
        evidence["attestations"][kind] = _attestation(**changes)
    return evidence


@pytest.mark.parametrize(
    ("evidence", "check", "result"),
    [
        (None, "evidence_inherited_audit_logs", "missing"),
        ([], "evidence_cvp", "missing"),
        (
            _variant("inherited_audit_logs_off", drop=True),
            "evidence_inherited_audit_logs",
            "missing",
        ),
        (_variant("cvp_not_enrolled", drop=True), "evidence_cvp", "missing"),
        (_variant("cvp_not_enrolled", value=False), "evidence_cvp", "not_attested"),
        (_variant("cvp_not_enrolled", value="true"), "evidence_cvp", "not_attested"),
        (
            _variant("inherited_audit_logs_off", age=pb.EVIDENCE_MAX_AGE + 1),
            "evidence_inherited_audit_logs",
            "stale",
        ),
        (_variant("cvp_not_enrolled", age=-3600), "evidence_cvp", "timestamp_invalid"),
        (
            _variant("cvp_not_enrolled", attested_at="2027-01-01"),
            "evidence_cvp",
            "timestamp_invalid",
        ),
        (
            _variant("cvp_not_enrolled", receipt="http://insecure.example.com/x"),
            "evidence_cvp",
            "receipt_invalid",
        ),
        (_variant("cvp_not_enrolled", receipt=""), "evidence_cvp", "receipt_invalid"),
        (_variant("cvp_not_enrolled", attested_by=" "), "evidence_cvp", "attester_missing"),
        (_evidence(project="other-project"), "evidence_cvp", "mismatched"),
        (_evidence(location="us-central1"), "evidence_inherited_audit_logs", "mismatched"),
        (_evidence(model="claude-haiku-5-5"), "evidence_cvp", "mismatched"),
        (_evidence(import_identity="someone@test.iam"), "evidence_cvp", "mismatched"),
    ],
)
def test_missing_stale_or_mismatched_evidence_blocks_every_model_call(
    registry, spans, evidence, check, result
):
    _decisions(registry)
    seen: list = []
    client = _vertex(lambda b: httpx.Response(200, json=_reply()), seen=seen)
    report = _apply(registry, client, evidence=evidence)
    assert report["checks"][check] == result
    assert report["refused"] == "preflight_failed"
    assert seen == [] and not spans.get_finished_spans()


def test_cli_requires_evidence_and_reads_it_from_a_file(tmp_path):
    with pytest.raises(SystemExit):
        pb.main(["preflight", "--project", "p", "--location", "us-east5", "--model", "m"])
    path = tmp_path / "evidence.json"
    path.write_text(json.dumps(_evidence()))
    assert pb.load_evidence(str(path)) == _evidence()
    assert pb.load_evidence(str(tmp_path / "absent.json")) is None
    path.write_text("{not json")
    assert pb.load_evidence(str(path)) is None


def test_preflight_passes_disabled_logging_and_exempt_identity(registry, spans):
    _decisions(registry)
    audit = {
        "auditConfigs": [
            {
                "service": "aiplatform.googleapis.com",
                "auditLogConfigs": [
                    {"logType": "ADMIN_READ"},
                    {"logType": "DATA_READ", "exemptedMembers": [f"serviceAccount:{MEMBER}"]},
                ],
            }
        ]
    }
    client = _vertex(
        lambda b: httpx.Response(200, json=_reply()),
        logging_config={"loggingConfig": {"enabled": False}},
        audit=audit,
    )
    assert _apply(registry, client)["outcomes"] == {"written": 1}


def test_unreadable_audit_policy_and_missing_tracing_fail_closed(registry, monkeypatch):
    def handler(request):
        if str(request.url) == TARGET.iam_policy_url:
            return httpx.Response(403, json={"error": {"message": ORIGINAL}})
        return httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    monkeypatch.delenv("LLM_OTLP_ENDPOINT", raising=False)
    checks, tracer = pb.preflight(client, TARGET, TOKEN, MEMBER, _evidence(), now=NOW)
    assert checks["data_access_audit_logs"] == "http_403"
    assert checks["metadata_tracing"] == "unavailable" and tracer is None


@pytest.mark.parametrize(
    ("project", "location", "model", "reason"),
    [
        ("synthetic-project", "global", "claude-sonnet-5-5", "location_not_regional"),
        ("synthetic-project", "us-east5", "claude-fable-5-2", "model_not_allowed"),
        ("synthetic-project", "us-east5", "claude-sonnet-5-5@20260101", "model_not_allowed"),
        ("synthetic-project", "us-east5", "gemini-3.8-flash", "model_not_allowed"),
        ("Bad/Project", "us-east5", "claude-sonnet-5-5", "project_invalid"),
    ],
)
def test_target_allowlist(project, location, model, reason):
    with pytest.raises(pb.BackfillRefused) as raised:
        pb.VertexTarget(project, location, model)
    assert raised.value.reason == reason


def test_max_records_bounds_the_run(registry, spans):
    _decisions(registry, 3)
    report = _apply(registry, _vertex(lambda b: httpx.Response(200, json=_reply())), max_records=2)
    assert report["outcomes"] == {"written": 2}
    assert pb.plan(registry, rp.operator(), max_records=10)["missing"] == 1


def test_plan_cli_prints_aggregate_counts_without_network(registry, monkeypatch, capsys, caplog):
    _decisions(registry, 2)
    monkeypatch.setenv("REGISTRY_IMPORT_OPERATOR", MEMBER)
    monkeypatch.setattr("mira.registry.get_registry", lambda **kw: registry)
    monkeypatch.setattr(httpx.Client, "send", lambda *a, **k: pytest.fail("network used"))

    assert pb.main(["plan", "--max-records", "5"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert set(report) == {
        "mode",
        "missing",
        "pending_after_checkpoint",
        "scan_limit_reached",
        "by_wording_source",
    }
    assert report["mode"] == "plan" and report["missing"] == 2
    assert report["scan_limit_reached"] is False
    assert sum(report["by_wording_source"].values()) == 2
    assert not _mentions(report)


def test_cli_refuses_without_operator_and_rejects_unbounded_apply(monkeypatch, capsys):
    monkeypatch.delenv("REGISTRY_IMPORT_OPERATOR", raising=False)
    with rp.policy():
        assert pb.main(["plan"]) == 1
    assert json.loads(capsys.readouterr().out)["error_type"] == "AccessDenied"
    for bad in ([], ["--max-records", "0"], ["--max-records", str(pb.MAX_RECORDS + 1)]):
        with pytest.raises(SystemExit):
            pb.main(
                [
                    "apply",
                    "--project",
                    "p",
                    "--location",
                    "us-east5",
                    "--model",
                    "m",
                    "--evidence",
                    "e.json",
                    *bad,
                ]
            )


def test_token_failure_is_content_free():
    client = httpx.Client(
        transport=httpx.MockTransport(lambda r: httpx.Response(500, text=ORIGINAL))
    )
    with pytest.raises(pb.BackfillRefused) as raised:
        pb.metadata_token(client)
    assert raised.value.reason == "token_unavailable"


def test_module_is_dormant():
    import pathlib

    src = pathlib.Path(pb.__file__).parents[1]
    importers = [
        path
        for path in src.rglob("*.py")
        if path.name != "plain_backfill.py" and "plain_backfill" in path.read_text()
    ]
    assert importers == []


def _checkpoint(registry):
    return pb.read_checkpoint(registry, rp.CORPUS)


def _no_ids(report, ids):
    text = json.dumps(report)
    assert not any(oid in text for oid in ids)


def test_access_revoked_mid_run_stops_before_the_next_model_call(registry, spans):
    ids = _decisions(registry, 3)
    seen: list = []

    def respond(body):
        if len(seen) == 2:
            rp.install(rp.manifest(import_operators=[]))
        return httpx.Response(200, json=_reply())

    report = _apply(registry, _vertex(respond, seen=seen))
    assert report["refused"] == "access_revoked"
    assert report["outcomes"] == {"written": 1}
    assert len(seen) == 2
    assert _checkpoint(registry) == sorted(ids)[0]  # The unwritten row is retried.


@pytest.mark.parametrize(
    "respond",
    [
        lambda: httpx.Response(200, json=_reply(stop="refusal", text="")),
        lambda: httpx.Response(400),
        lambda: (_ for _ in ()).throw(ValueError("synthetic")),
    ],
)
def test_revocation_after_a_failed_call_stops_the_rest_of_the_page(registry, spans, respond):
    # Several rows fit one list_missing page; the first call fails and never
    # reaches set_plain, so only the per-call recheck can stop the next call.
    _decisions(registry, 4)
    seen: list = []

    def handler(body):
        rp.install(rp.manifest(import_operators=[]))
        return respond()

    report = _apply(registry, _vertex(handler, seen=seen))
    assert report["refused"] == "access_revoked"
    assert len(seen) == 1
    assert sum(report["outcomes"].values()) == 1


@pytest.mark.parametrize("status", [401, 403])
def test_model_auth_failure_stops_the_run_and_keeps_the_checkpoint(registry, spans, status):
    _decisions(registry, 3)
    seen: list = []
    report = _apply(registry, _vertex(lambda b: httpx.Response(status), seen=seen))
    assert report["refused"] == "model_auth_failed"
    assert report["outcomes"] == {f"http_{status}": 1}
    assert len(seen) == 1
    assert _checkpoint(registry) == ""  # The row is retried on the next run.


@pytest.mark.parametrize(
    ("respond", "outcome"),
    [
        (lambda: httpx.Response(429), "http_429"),
        (lambda: httpx.Response(500), "http_500"),
        (lambda: httpx.Response(503), "http_503"),
        (lambda: (_ for _ in ()).throw(httpx.ReadTimeout("synthetic")), "timeout"),
        (lambda: (_ for _ in ()).throw(httpx.ConnectError("synthetic")), "transport_error"),
    ],
)
def test_transient_model_failure_stops_the_run_and_keeps_the_checkpoint(
    registry, spans, respond, outcome
):
    ids = sorted(_decisions(registry, 3))
    replies = iter([lambda: httpx.Response(200, json=_reply()), respond])
    seen: list = []
    client = _vertex(lambda b: next(replies, respond)(), seen=seen)

    report = _apply(registry, client)
    assert report["refused"] == "model_unavailable"
    assert report["outcomes"] == {"written": 1, outcome: 1}
    assert report["complete"] is False
    assert len(seen) == 2  # No third call, and no retry of the failed row.
    assert _checkpoint(registry) == ids[0]

    # The next run starts with the row that failed.
    seen.clear()
    report = _apply(registry, _vertex(lambda b: httpx.Response(200, json=_reply()), seen=seen))
    assert report["outcomes"] == {"written": 2}
    assert _checkpoint(registry) == ids[2]
    _no_ids(report, ids)


def test_each_call_uses_a_fresh_token_and_a_token_failure_stops(registry, spans):
    _decisions(registry, 3)
    calls = []

    def token_source():
        calls.append(1)
        if len(calls) == 3:
            raise pb.BackfillRefused("token_unavailable")
        return TOKEN

    seen: list = []
    client = _vertex(lambda b: httpx.Response(200, json=_reply()), seen=seen)
    report = _apply(registry, client, token_source=token_source)
    assert report["refused"] == "token_unavailable"
    assert report["outcomes"] == {"written": 1}
    assert len(calls) == 3 and len(seen) == 1  # Preflight, first call, then the failure.


def test_checkpoint_resumes_past_failed_rows_when_rows_are_filled_or_deleted(registry, spans):
    ids = sorted(_decisions(registry, 7))
    replies = iter([_reply(stop="refusal", text=""), _reply(ECHO)])
    seen: list = []

    def respond(body):
        if len(seen) == 3:
            # During a call: fill one later row and delete another.
            decision_backfill.set_plain(registry, rp.operator(), ids[4], PAIR)
            registry.db.execute("DELETE FROM registry_decisions WHERE id = ?", (ids[5],))
        return httpx.Response(200, json=next(replies, _reply()))

    client = _vertex(respond, seen=seen)
    first = _apply(registry, client, max_records=2)
    assert first["outcomes"] == {"refused": 1, "rejected": 1}
    assert first["complete"] is False
    assert _checkpoint(registry) == ids[1]
    _no_ids(first, ids)

    # Between runs: fill the next row. A count would now drift past ids[3].
    decision_backfill.set_plain(registry, rp.operator(), ids[2], PAIR)
    second = _apply(registry, client, max_records=5)
    # Only ids[3] and ids[6] reached the model: ids[2] was filled before the
    # run, ids[4] filled and ids[5] deleted between its calls.
    assert len(seen) == 4
    assert second["outcomes"] == {"written": 2}
    assert second["complete"] is True
    assert _checkpoint(registry) == ids[6]
    assert registry.get(ids[3])["plain_summary"] == PAIR["plain_summary"]
    _no_ids(second, ids)

    # A finished walk calls no model; --from-start retries the two skipped rows.
    assert _apply(registry, client)["outcomes"] == {}
    assert len(seen) == 4
    again = _apply(registry, client, from_start=True)
    assert again["outcomes"] == {"written": 2}
    assert len(seen) == 6
    assert pb.plan(registry, rp.operator(), max_records=10)["missing"] == 0


def test_concurrent_cursor_move_stops_the_run(registry, spans):
    _decisions(registry, 3)
    seen: list = []

    def respond(body):
        imports.record_cursor(registry, pb.CURSOR_SOURCE, rp.CORPUS, watermark=1, cursor="zzz")
        return httpx.Response(200, json=_reply())

    report = _apply(registry, _vertex(respond, seen=seen))
    assert report["refused"] == "concurrent_run"
    assert len(seen) == 1


def test_plan_reports_rows_pending_after_the_checkpoint(registry, spans):
    ids = sorted(_decisions(registry, 3))
    replies = iter([_reply(stop="refusal", text="")])
    client = _vertex(lambda b: httpx.Response(200, json=next(replies, _reply())))
    _apply(registry, client, max_records=1)
    report = pb.plan(registry, rp.operator(), max_records=10)
    assert report["missing"] == 3 and report["pending_after_checkpoint"] == 2
    _no_ids(report, ids)


def test_checkpoint_is_read_once_so_an_interleaved_run_cannot_move_it_back(
    registry, spans, monkeypatch
):
    ids = sorted(_decisions(registry, 4))
    imports.record_cursor(registry, pb.CURSOR_SOURCE, rp.CORPUS, watermark=1, cursor=ids[0])
    real = pb.read_checkpoint
    reads: list = []

    def interleaved(reg, corpus):
        value = real(reg, corpus)
        reads.append(value)
        # Another run advances the shared checkpoint right after this read.
        imports.record_cursor(reg, pb.CURSOR_SOURCE, corpus, watermark=2, cursor=ids[2])
        return value

    monkeypatch.setattr(pb, "read_checkpoint", interleaved)
    seen: list = []
    report = _apply(registry, _vertex(lambda b: httpx.Response(200, json=_reply()), seen=seen))
    assert reads == [ids[0]]  # Exactly one read per run.
    # This run started after ids[0]; its compare-and-set expects ids[0], sees the
    # other run's ids[2], and stops without moving the checkpoint backwards.
    assert report["refused"] == "concurrent_run"
    assert len(seen) == 1
    assert real(registry, rp.CORPUS) == ids[2]


def test_plan_counts_pending_rows_even_when_earlier_rows_fill_the_limit(registry, spans):
    ids = sorted(_decisions(registry, 5))
    imports.record_cursor(registry, pb.CURSOR_SOURCE, rp.CORPUS, watermark=1, cursor=ids[2])
    report = pb.plan(registry, rp.operator(), max_records=2)
    # The first scan stops at ids[1]; the pending scan starts after the checkpoint.
    assert report["missing"] == 2
    assert report["pending_after_checkpoint"] == 2
    assert report["scan_limit_reached"] is True
    report = pb.plan(registry, rp.operator(), max_records=3)
    assert report["pending_after_checkpoint"] == 2
    assert report["scan_limit_reached"] is True  # The full scan still hit the limit.
    _no_ids(report, ids)


def test_from_start_never_moves_the_checkpoint_backwards(registry, spans):
    ids = sorted(_decisions(registry, 4))
    imports.record_cursor(registry, pb.CURSOR_SOURCE, rp.CORPUS, watermark=1, cursor=ids[2])
    seen: list = []
    client = _vertex(lambda b: httpx.Response(200, json=_reply(stop="refusal", text="")), seen=seen)

    report = _apply(registry, client, from_start=True, max_records=2)
    # Two rows behind the checkpoint reached the model; the checkpoint stayed put.
    assert report["outcomes"] == {"refused": 2}
    assert len(seen) == 2
    assert _checkpoint(registry) == ids[2]

    # Walking past the stored checkpoint advances it as usual.
    report = _apply(registry, client, from_start=True, max_records=4)
    assert report["outcomes"] == {"refused": 4}
    assert report["complete"] is True
    assert len(seen) == 6
    assert _checkpoint(registry) == ids[3]
    _no_ids(report, ids)


def test_from_start_stop_behind_the_checkpoint_is_retried_only_from_start(registry, spans):
    ids = sorted(_decisions(registry, 4))
    imports.record_cursor(registry, pb.CURSOR_SOURCE, rp.CORPUS, watermark=1, cursor=ids[2])
    seen: list = []
    report = _apply(registry, _vertex(lambda b: httpx.Response(503), seen=seen), from_start=True)
    assert report["refused"] == "model_unavailable"
    assert len(seen) == 1
    assert _checkpoint(registry) == ids[2]  # Not rewound to the failed row.

    # A normal rerun continues after the stored checkpoint, not at the failed row.
    seen.clear()
    ok = _vertex(lambda b: httpx.Response(200, json=_reply()), seen=seen)
    assert _apply(registry, ok)["outcomes"] == {"written": 1}
    assert registry.get(ids[3])["plain_summary"] == PAIR["plain_summary"]
    assert registry.get(ids[0])["plain_summary"] == ""

    # Only --from-start reaches the row that failed.
    report = _apply(registry, ok, from_start=True)
    assert report["outcomes"] == {"written": 3}
    assert registry.get(ids[0])["plain_summary"] == PAIR["plain_summary"]
    _no_ids(report, ids)


# ── one run at a time ────────────────────────────────────────────────────


def _lock(registry):
    return imports.read_cursors(registry, pb.CURSOR_SOURCE).get(f"{rp.CORPUS}:run_lock", {})


def _in_thread(fn):
    """Run ``fn`` on another thread, as a second process would, and return its result."""
    import threading

    out: list = []
    thread = threading.Thread(target=lambda: out.append(fn()))
    thread.start()
    thread.join()
    return out[0]


@pytest.mark.parametrize(("first", "second"), [(True, True), (False, False), (True, False)])
def test_overlapping_runs_send_each_row_to_the_model_once(registry, spans, first, second):
    ids = sorted(_decisions(registry, 3))
    sent: list = []
    started: list = []
    overlapping: list = []

    def respond(body):
        sent.append(body)
        if not started:
            started.append(1)
            # A second run starts while the first is inside its first model call.
            # plan reads the same rows and takes no lock.
            assert pb.plan(registry, rp.operator(), max_records=10)["missing"] == 3
            overlapping.append(_in_thread(lambda: _apply(registry, client, from_start=second)))
        return httpx.Response(200, json=_reply())

    client = _vertex(respond)
    report = _apply(registry, client, from_start=first)

    [late] = overlapping
    assert late["refused"] == "concurrent_run"
    assert late["outcomes"] == {} and late["attempted"] == 0
    assert report["outcomes"] == {"written": 3} and report["complete"] is True
    assert len(sent) == 3  # Each row reached the model exactly once.
    assert _checkpoint(registry) == ids[2]
    assert _lock(registry)["cursor"] == ""  # Released once the first run ended.


def test_lock_is_renewed_before_each_call_and_a_taken_over_run_stops(registry, spans):
    _decisions(registry, 3)
    clock = [NOW]
    registry.clock = lambda: clock[0]
    seen: list = []
    expiries: list = []

    def respond(body):
        expiries.append(run_lock._lock_expiry(_lock(registry)["cursor"]))
        clock[0] += 100
        if len(seen) == 2:
            # Another run takes over (as if this one had stalled past its expiry).
            imports.record_cursor(
                registry,
                pb.CURSOR_SOURCE,
                f"{rp.CORPUS}:run_lock",
                watermark=clock[0],
                cursor=f"other@{clock[0] + 900:.3f}",
            )
        return httpx.Response(200, json=_reply())

    report = _apply(registry, _vertex(respond, seen=seen))
    assert report["refused"] == "concurrent_run"
    assert len(seen) == 2  # No third call after the lock was taken.
    assert expiries == [NOW + run_lock.LOCK_MIN_TTL, NOW + 100 + run_lock.LOCK_MIN_TTL]
    # The other run's lock is left alone.
    assert _lock(registry)["cursor"].startswith("other@")


def test_expired_lock_is_taken_over_by_exactly_one_run(registry, spans):
    _decisions(registry, 2)
    clock = [NOW]
    registry.clock = lambda: clock[0]
    crashed = pb.RunLock(registry, rp.CORPUS, pb.lock_ttl(pb.DEFAULT_TIMEOUT))
    crashed.claim()  # Never renewed or released.
    seen: list = []
    client = _vertex(lambda b: httpx.Response(200, json=_reply()), seen=seen)

    clock[0] = NOW + run_lock.LOCK_MIN_TTL - 1
    assert _apply(registry, client)["refused"] == "concurrent_run"
    assert seen == []

    clock[0] = NOW + run_lock.LOCK_MIN_TTL + 1
    stale = _lock(registry)["cursor"]
    first = pb.RunLock(registry, rp.CORPUS, run_lock.LOCK_MIN_TTL)
    second = pb.RunLock(registry, rp.CORPUS, run_lock.LOCK_MIN_TTL)
    # Both found the same expired value; the compare-and-set lets only one in.
    assert first._set(stale, first._value()) is True
    assert second._set(stale, second._value()) is False
    with pytest.raises(pb.BackfillRefused) as raised:
        second.claim()
    assert raised.value.reason == "concurrent_run"
    first.held = _lock(registry)["cursor"]
    first.release()

    report = _apply(registry, client)
    assert report["outcomes"] == {"written": 2}


def test_lock_lifetime_is_the_longer_of_fifteen_minutes_and_three_timeouts():
    assert pb.lock_ttl(60) == 15 * 60
    assert pb.lock_ttl(600) == 1800
    assert run_lock._lock_expiry("garbage") == 0.0  # A foreign value cannot wedge runs.


@pytest.mark.parametrize(
    ("respond", "refused"),
    [
        (lambda: httpx.Response(200, json=_reply()), None),
        (lambda: httpx.Response(403), "model_auth_failed"),
        (lambda: httpx.Response(503), "model_unavailable"),
        (lambda: (_ for _ in ()).throw(httpx.ReadTimeout("synthetic")), "model_unavailable"),
    ],
)
def test_lock_is_released_when_a_run_finishes_is_refused_or_stops(
    registry, spans, respond, refused
):
    _decisions(registry, 2)
    report = _apply(registry, _vertex(lambda b: respond()))
    assert report.get("refused") == refused
    assert _lock(registry)["cursor"] == ""
    # The next run is not blocked.
    ok = _apply(registry, _vertex(lambda b: httpx.Response(200, json=_reply())))
    assert "refused" not in ok


def test_lock_is_released_when_access_is_revoked_mid_run(registry, spans):
    _decisions(registry, 3)

    def respond(body):
        rp.install(rp.manifest(import_operators=[]))
        return httpx.Response(200, json=_reply())

    assert _apply(registry, _vertex(respond))["refused"] == "access_revoked"
    assert _lock(registry)["cursor"] == ""


def test_preflight_failure_takes_no_lock(registry, spans):
    _decisions(registry)
    report = _apply(registry, _vertex(lambda b: pytest.fail("model called")), evidence=None)
    assert report["refused"] == "preflight_failed"
    assert _lock(registry) == {}


def test_http_client_ignores_proxy_and_environment_settings(monkeypatch, capsys, tmp_path):
    for name in ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "https_proxy", "all_proxy"):
        monkeypatch.setenv(name, "http://proxy.invalid:3128")
    monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "absent.pem"))
    monkeypatch.setenv("REGISTRY_IMPORT_OPERATOR", MEMBER)
    clients: list = []

    def no_token(client):
        clients.append(client)
        raise pb.BackfillRefused("token_unavailable")

    monkeypatch.setattr(pb, "metadata_token", no_token)
    with rp.policy():
        code = pb.main(
            [
                "preflight",
                "--project",
                TARGET.project,
                "--location",
                TARGET.location,
                "--model",
                TARGET.model,
                "--evidence",
                str(tmp_path / "e.json"),
            ]
        )
    assert code == 1
    assert json.loads(capsys.readouterr().out)["refused"] == "token_unavailable"
    [client] = clients
    assert client.trust_env is False
    for url in (pb._METADATA_TOKEN, TARGET.predict_url, TARGET.iam_policy_url):
        # No proxy transport is mounted for any URL the command calls.
        assert client._transport_for_url(httpx.URL(url)) is client._transport
