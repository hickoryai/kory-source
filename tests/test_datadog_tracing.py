"""Opt-in Datadog APM tracing and DBM propagation (``mira.tracing.datadog``).

The tracer patches libraries for the life of a process, so every test that
turns tracing on runs a scenario from ``tests/datadog_scenarios.py`` in a
child process and reads back what would have been exported. The Agent address
always names a closed port: every traced scenario also proves the application
works while trace intake is unavailable.

Scenarios that reach PostgreSQL need ``REGISTRY_TEST_POSTGRES_URL`` and skip
without it, like the other server-database tests.
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from mira.dashboard.route_timing import ROUTE_TIMING_FIELDS
from mira.tracing import datadog
from tests.datadog_scenarios import SECRETS
from tests.server_db import fresh_database, server_url

ROOT = Path(__file__).resolve().parents[1]
NEEDS_POSTGRES = {"db", "app", "queue"}
_runs: dict[tuple[str, bool], dict[str, Any]] = {}


def _child_env(traced: bool) -> dict[str, str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("DD_", "MIRA_", "KORY_", "REGISTRY_", "OTEL_"))
        and key not in {"DATABASE_URL", "ADMIN_PASSWORD"}
    }
    env.update(
        {
            # Nothing listens here: trace intake is unavailable throughout.
            "DD_TRACE_AGENT_URL": "http://127.0.0.1:9",
            "DD_SERVICE": "example-service",
            "DD_ENV": "test",
            "DD_VERSION": "1.2.3",
            "MIRA_KORY_ALLOW_UNTRACED": "1",
        }
    )
    if traced:
        env[datadog.ENV_FLAG] = "1"
    return env


def _run(name: str, traced: bool, tmp: Path) -> dict[str, Any]:
    output = tmp / f"{name}-{'on' if traced else 'off'}.json"

    def launch(url: str) -> None:
        done = subprocess.run(
            [sys.executable, "-m", "tests.datadog_scenarios", name, str(output), url],
            cwd=ROOT,
            env=_child_env(traced),
            capture_output=True,
            text=True,
            timeout=180,
        )
        assert done.returncode == 0, done.stderr[-4000:]

    if name in NEEDS_POSTGRES:
        with fresh_database("postgres") as url:
            launch(url)
    else:
        launch("")
    return json.loads(output.read_text())


@pytest.fixture
def scenario(tmp_path_factory: pytest.TempPathFactory):
    """Run a scenario once per (name, traced) for the whole module."""

    def get(name: str, traced: bool) -> dict[str, Any]:
        if name in NEEDS_POSTGRES and not server_url("postgres"):
            pytest.skip("REGISTRY_TEST_POSTGRES_URL not set")
        key = (name, traced)
        if key not in _runs:
            _runs[key] = _run(name, traced, tmp_path_factory.mktemp("datadog"))
        return _runs[key]

    return get


def _named(doc: dict[str, Any], name: str) -> list[dict[str, Any]]:
    return [span for span in doc["spans"] if span["name"] == name]


def _assert_clean(doc: dict[str, Any]) -> None:
    """No seeded secret, and no field outside the allow-list, in any span."""
    exported = json.dumps(doc["spans"])
    for label, secret in SECRETS.items():
        assert secret not in exported, f"the {label} secret reached a span"
    for span in doc["spans"]:
        for key in span["tags"]:
            assert key in datadog.ALLOWED_TAGS or key.startswith("_"), (span["name"], key)
        for key in span["metrics"]:
            assert key in datadog.ALLOWED_METRICS or key.startswith("_"), (span["name"], key)
        assert "error.message" not in span["tags"]
        assert "error.stack" not in span["tags"]
        if span["type"] == "web":
            assert "http.url" not in span["tags"]
        elif "http.url" in span["tags"]:
            assert re.fullmatch(r"https?://[A-Za-z0-9.\-]+(:\d+)?", span["tags"]["http.url"])


# --- off by default -------------------------------------------------------


def test_off_by_default_and_helpers_do_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(datadog.ENV_FLAG, raising=False)
    assert not datadog.requested()
    assert datadog.setup("test") is False
    assert not datadog.enabled()
    with datadog.span("mira.db.connect", tags={"mira.backend": "postgres"}) as span:
        assert span is None
    assert datadog.span("mira.db.connect") is datadog.span("mira.db.lock_wait")
    assert datadog.capture() is None
    assert datadog.correlation() == {}
    assert datadog.active_span() is None
    assert datadog.record_wait("mira.review.queue_wait", time.time() - 1) is None
    datadog.remember_origin("job")
    assert datadog.take_origin("job") is None
    datadog.set_route(None, "GET", "/x")
    datadog.tag_current({"mira.stage": "x"})
    datadog.connection_wait(object())
    datadog.flush()

    async def work() -> int:
        return 3

    coroutine = work()
    assert datadog.detached("mira.background", coroutine) is coroutine
    coroutine.close()

    @datadog.command("example")
    def command(value: int) -> int:
        return value + 1

    assert command(1) == 2


@pytest.mark.parametrize("value", ["", "0", "false", "off", "no", "maybe"])
def test_only_a_true_value_requests_tracing(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv(datadog.ENV_FLAG, value)
    assert not datadog.requested()


def test_entry_points_do_not_import_the_tracer_when_off(tmp_path: Path) -> None:
    code = (
        "import sys\n"
        "import mira.cli, mira.auto_review.worker, mira.registry.linear\n"
        "from mira.platforms.server import create_app\n"
        "create_app()\n"
        "print('ddtrace' in sys.modules)\n"
    )
    env = _child_env(traced=False)
    env["MIRA_INDEX_DIR"] = str(tmp_path)
    done = subprocess.run(
        [sys.executable, "-c", code],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert done.returncode == 0, done.stderr[-2000:]
    assert done.stdout.strip().splitlines()[-1] == "False"


def test_a_tracer_that_cannot_start_leaves_the_process_untraced(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def broken() -> Any:
        raise ImportError("No module named 'ddtrace'")

    monkeypatch.setenv(datadog.ENV_FLAG, "1")
    monkeypatch.setattr(datadog, "_configure", broken)
    monkeypatch.setattr(datadog, "_setup_failed", False)
    with caplog.at_level(logging.WARNING, logger="mira.tracing.datadog"):
        assert datadog.setup("test") is False
        assert datadog.setup("test") is False
    assert not datadog.enabled()
    assert [record.levelname for record in caplog.records] == ["WARNING"]
    assert "continuing untraced" in caplog.text


# --- the sanitiser --------------------------------------------------------


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        ("SELECT a FROM t WHERE b = %s AND c = $1", "SELECT a FROM t WHERE b = %s AND c = $1"),
        ("SELECT 'it''s', 42, -1.5e3, t1.c2", "SELECT ?, ?, ?, t1.c2"),
        ("SET statement_timeout = 3000", "SET statement_timeout = ?"),
        ("SELECT 1 -- it's a note\nWHERE x = 'secret'", "SELECT ?  \nWHERE x = ?"),
        ("SELECT /* don't */ 'secret'", "SELECT   ?"),
        ("SELECT /* outer /* inner */ secret */ 1", "SELECT   ?"),
        ("SELECT '/* secret */', \"/*identifier*/\"", 'SELECT ?, "/*identifier*/"'),
        # PostgreSQL ends a comment at CR or LF. A string starting after
        # a bare CR can span the next LF and must be redacted in full.
        ("SELECT 1 -- note\r, 'first\nsecret'", "SELECT ?  \r, ?"),
        ("SELECT 1 -- secret\r\nFROM t", "SELECT ?  \r\nFROM t"),
        ("SELECT 1 -- secret\rFROM t", "SELECT ?  \rFROM t"),
        ("SELECT \"it's\" FROM t WHERE x = 'secret'", 'SELECT "it\'s" FROM t WHERE x = ?'),
        ("SELECT $tag$ se'cret $tag$, $$secret$$", "SELECT ?, ?"),
        ("SELECT $t42$secret$t42$, $é1$secret$é1$, $1, col$1", "SELECT ?, ?, $1, col$1"),
        (r"SELECT E'escaped\'secret', U&'d\0061ta', N'secret'", "SELECT ?, ?, ?"),
        (r"""SELECT U&"id\0065nt" UESCAPE '!', B'101', x'ff'""", "SELECT ? UESCAPE ?, ?, ?"),
        ("SELECT 0xFE, 0o77, 0b101, 1_000, .25, 3., 2.4e-10", "SELECT ?, ?, ?, ?, ?, ?, ?"),
        ("SELECT 0x_FE, 0o_77, 0b_101", "SELECT ?, ?, ?"),
        ("SELECT 1 WHERE x = 'secret without an end", ""),
        ("SELECT /* open /* closed */ secret", ""),
        ("SELECT $tag1$secret", ""),
        ('SELECT "unterminated identifier', ""),
        (r"SELECT 'maybe\'secret'", ""),
        (r"SELECT E'first' -- continuation" "\n" r"'maybe\'secret'", ""),
        ("SELECT 0xsecret", ""),
        ("SELECT 1\n\\copy t from 'secret'", ""),
    ],
)
def test_sql_text_keeps_no_literal(sql: str, expected: str) -> None:
    assert datadog.scrub_sql(sql) == expected


class FakeSpan:
    def __init__(self, name: str, span_type: str, resource: str, tags: dict[str, str]) -> None:
        self.name, self.span_type, self.resource = name, span_type, resource
        self.tags = dict(tags)
        self.metrics: dict[str, float] = {"db.row_count": 1, "http.response.size": 9, "_dd.x": 1}

    def get_tags(self) -> dict[str, str]:
        return dict(self.tags)

    def set_tag(self, key: str, value: str) -> None:
        self.tags[key] = value

    def remove_tag(self, key: str) -> None:
        self.tags.pop(key, None)

    def get_metrics(self) -> dict[str, float]:
        return dict(self.metrics)

    def remove_metric(self, key: str) -> None:
        self.metrics.pop(key, None)

    def _has_events(self) -> bool:
        return False

    def _has_meta_structs(self) -> bool:
        return False


def test_request_span_is_reduced_to_its_route_template() -> None:
    span = FakeSpan(
        "fastapi.request",
        "web",
        "GET /api/registry/work/TST-9",
        {
            "span.kind": "server",
            "http.method": "get",
            "http.route": "/{full_path:path}",
            "mira.route": "/api/registry/work/{work_id}",
            "http.url": "https://example.invalid/api/registry/work/TST-9?token=secret",
            "http.useragent": "agent",
            "http.request.headers.authorization": "Bearer secret",
            "http.query.string": "token=secret",
            "network.client.ip": "192.0.2.1",
            "error.type": "ValueError",
            "error.message": "secret text",
            "error.stack": "Traceback secret",
            "_dd.p.dm": "-1",
            "_dd.appsec.json": "{}",
        },
    )
    datadog.sanitize_span(span)
    assert span.resource == "GET /api/registry/work/{work_id}"
    assert span.tags == {
        "span.kind": "server",
        "http.method": "get",
        "http.route": "/api/registry/work/{work_id}",
        "mira.route": "/api/registry/work/{work_id}",
        "error.type": "ValueError",
        "_dd.p.dm": "-1",
    }
    assert span.metrics == {"db.row_count": 1, "_dd.x": 1}


def test_request_without_a_safe_template_is_unmatched() -> None:
    span = FakeSpan("fastapi.request", "web", "GET /a b?c", {"http.method": "TRACE"})
    datadog.sanitize_span(span)
    assert span.resource == "OTHER unmatched"


def test_outbound_request_keeps_only_its_origin() -> None:
    span = FakeSpan(
        "http.request",
        "http",
        "GET /repos/example/example/pulls/7",
        {
            "span.kind": "client",
            "http.url": "https://user:pw@api.example.invalid:8443/repos/a/b?token=secret",
            "out.host": "api.example.invalid",
        },
    )
    datadog.sanitize_span(span)
    assert span.resource == "http.request"
    assert span.tags["http.url"] == "https://api.example.invalid:8443"


def test_database_span_drops_the_user_and_scrubs_the_statement() -> None:
    span = FakeSpan(
        "postgres.query",
        "sql",
        "SELECT * FROM users WHERE email = 'person@example.invalid'",
        {"db.user": "writer", "db.name": "app", "db.application": "x", "out.host": "db"},
    )
    datadog.sanitize_span(span)
    assert span.resource == "SELECT * FROM users WHERE email = ?"
    assert span.tags == {"db.name": "app", "out.host": "db"}


def test_custom_span_rejects_free_text() -> None:
    span = FakeSpan(
        "mira.registry.job_stage",
        "",
        "free text resource",
        {"mira.stage": "a secret sentence", "mira.kind": "review_call", "mira.unknown": "x"},
    )
    datadog.sanitize_span(span)
    assert span.resource == "mira.registry.job_stage"
    assert span.tags == {"mira.kind": "review_call"}


def test_every_span_name_and_tag_in_the_source_is_registered() -> None:
    """Names and tag keys are a fixed set: a new one must be added to the allow-list."""
    names: set[str] = set()
    tags: set[str] = set()
    for path in (ROOT / "src" / "mira").rglob("*.py"):
        text = path.read_text()
        if "datadog" not in text:
            continue
        names.update(re.findall(r'datadog\.(?:span|record_wait|detached)\(\s*"([^"]+)"', text))
        if path.name != "datadog.py":
            tags.update(re.findall(r'"(mira\.[a-z_]+)":', text))
    assert names and names <= datadog.SPAN_NAMES, names - datadog.SPAN_NAMES
    assert tags and tags <= datadog.CUSTOM_TAGS, tags - datadog.CUSTOM_TAGS


# --- PostgreSQL through the registry, index and app stores ------------------


def _comment(statement: str) -> dict[str, str]:
    match = re.match(r"/\*(.*?)\*/ ", statement)
    assert match, statement
    return dict(re.findall(r"(\w+)='([^']*)'", match.group(1)))


def test_statements_return_the_same_results_with_tracing_on_and_off(scenario) -> None:
    on, off = scenario("db", True)["result"], scenario("db", False)["result"]
    changed = {
        "statement_seen_by_postgres",
        "statement_with_nested_comment",
        "statement_after_reconnect",
        "ids",
        "server_prepared",
    }
    assert {k: v for k, v in on.items() if k not in changed} == {
        k: v for k, v in off.items() if k not in changed
    }
    assert on["parameterized"] == [[SECRETS["param"], 7]]
    assert on["literal"] == [[SECRETS["literal"], 42]]
    assert on["repeated"] == [0, 2, 4, 6, 8, 10, 12, 14]
    assert on["batch_rows"] == [[n, SECRETS["comment"]] for n in (1, 2, 3)]
    assert on["transaction_rows"] == [[1], [2]]
    assert on["after_reconnect"] == [[5]]
    assert on["rows_after_reconnect"] == [[1], [2], [4]]
    assert on["index_backend"] == "PgIndexStore"
    assert not scenario("db", False)["ddtrace_imported"]
    assert scenario("db", False)["spans"] == []
    assert off["statement_seen_by_postgres"].startswith("SELECT query FROM pg_stat_activity")


def test_postgres_receives_the_full_dbm_comment_for_its_span(scenario) -> None:
    doc = scenario("db", True)
    for key in ("statement_seen_by_postgres", "statement_after_reconnect"):
        statement = doc["result"][key]
        comment = _comment(statement)
        assert comment["ddps"] == "example-service"
        assert comment["dde"] == "test"
        assert comment["ddpv"] == "1.2.3"
        assert comment["dddbs"] == "postgres"
        assert comment["dddb"]
        version, trace_id, span_id, flags = comment["traceparent"].split("-")
        assert (version, flags) == ("00", "01")
        (span,) = [s for s in doc["spans"] if s["span_id"] == span_id]
        assert span["name"] == "postgres.query"
        assert span["trace_id"] == trace_id
        assert span["tags"]["_dd.dbm_trace_injected"] == "true"
        assert span["resource"].startswith("SELECT query FROM pg_stat_activity")
        # Only tracer metadata is added: the statement itself is unchanged.
        assert statement.split("*/ ", 1)[1].startswith("SELECT query FROM pg_stat_activity")
    first = _comment(doc["result"]["statement_seen_by_postgres"])["traceparent"].split("-")[1]
    assert first == doc["result"]["ids"]["dd.trace_id"]


def test_nested_sql_comments_are_absent_from_exported_spans_and_dbm_metadata(scenario) -> None:
    doc = scenario("db", True)
    statement = doc["result"]["statement_with_nested_comment"]
    assert SECRETS["nested_comment"] in statement.split("*/ ", 1)[1]
    comment = _comment(statement)
    assert SECRETS["nested_comment"] not in repr(comment)
    _, trace_id, span_id, _ = comment["traceparent"].split("-")
    (span,) = [s for s in doc["spans"] if s["span_id"] == span_id]
    assert span["trace_id"] == trace_id
    assert span["tags"]["_dd.dbm_trace_injected"] == "true"
    assert " ".join(span["resource"].split()) == (
        "SELECT query FROM pg_stat_activity WHERE pid = pg_backend_pid() AND %s = %s"
    )
    _assert_clean(doc)


def test_ambiguous_sql_keeps_only_the_generic_query_resource(scenario) -> None:
    doc = scenario("db", True)
    assert doc["result"]["bare_backslash"] == [[f"\\{SECRETS['bare_backslash']}"]]
    (span,) = [s for s in _named(doc, "postgres.query") if s["resource"] == "postgres.query"]
    assert span["tags"]["_dd.dbm_trace_injected"] == "true"
    _assert_clean(doc)


def test_full_propagation_stops_automatic_server_side_prepare(scenario) -> None:
    """Known cost of ``full`` mode, pinned so a change in either library shows.

    Each statement carries a different trace id in its comment, so psycopg
    never sees the same text five times and does not prepare it.
    """
    assert scenario("db", False)["result"]["server_prepared"] == 1
    assert scenario("db", True)["result"]["server_prepared"] == 0


def test_batches_transactions_and_reconnects_are_traced(scenario) -> None:
    doc = scenario("db", True)
    queries = _named(doc, "postgres.query")
    batch = [s for s in queries if s["tags"].get("sql.executemany") == "true"]
    assert [s["resource"].split(" (")[0] for s in batch] == ["INSERT INTO review_comments"]
    assert batch[0]["metrics"]["db.row_count"] == 3
    inserts = [s for s in queries if s["resource"].startswith("INSERT INTO scenario_rows")]
    assert len(inserts) == 4
    assert all(s["resource"] == "INSERT INTO scenario_rows VALUES (%s, %s)" for s in inserts)
    reconnects = _named(doc, "mira.db.reconnect")
    assert len(reconnects) == 2
    for reconnect in reconnects:
        children = [s for s in doc["spans"] if s["parent_id"] == reconnect["span_id"]]
        assert [s["name"] for s in children] == ["mira.db.connect"]
        assert children[0]["tags"]["mira.backend"] == "postgres"
    _assert_clean(doc)


def test_application_side_waits_have_their_own_spans(scenario) -> None:
    doc = scenario("db", True)
    (lock_wait,) = _named(doc, "mira.db.lock_wait")
    assert lock_wait["duration"] >= 0.2
    (connection_wait,) = _named(doc, "mira.db.connection_wait")
    assert connection_wait["duration"] >= 0.2
    first, second = _named(doc, "mira.db.reader_checkout")
    assert (first["tags"]["mira.reused"], second["tags"]["mira.reused"]) == ("false", "true")
    assert first["tags"]["mira.pooled"] == "true"
    (advisory,) = _named(doc, "mira.db.advisory_lock")
    (statement,) = [s for s in doc["spans"] if s["parent_id"] == advisory["span_id"]]
    assert statement["resource"] == "SELECT pg_advisory_xact_lock(%s)"


# --- the HTTP application ---------------------------------------------------


def test_responses_are_identical_with_tracing_on_and_off(scenario) -> None:
    on, off = scenario("app", True)["result"], scenario("app", False)["result"]
    assert [(c["label"], c["status"], c["body"]) for c in on["calls"]] == [
        (c["label"], c["status"], c["body"]) for c in off["calls"]
    ]
    assert {c["label"]: c["status"] for c in on["calls"]} == {
        "refused": 401,
        "login": 200,
        "work_list": 200,
        "work_missing": 404,
        "decisions": 404,
        "health": 200,
        "mcp": 200,
        "propagated": 200,
    }


def test_tracing_off_leaves_the_timing_line_and_headers_unchanged(scenario) -> None:
    doc = scenario("app", False)
    assert not doc["traced"] and not doc["ddtrace_imported"] and doc["spans"] == []
    assert all(call["trace_header"] == "" for call in doc["result"]["calls"])
    assert doc["result"]["route_timing"]
    for line in doc["result"]["route_timing"]:
        assert tuple(line) == ROUTE_TIMING_FIELDS


def test_request_trace_matches_its_timing_line_and_response_header(scenario) -> None:
    doc = scenario("app", True)
    calls = {call["label"]: call for call in doc["result"]["calls"]}
    timing = doc["result"]["route_timing"]
    requests = {span["trace_id"]: span for span in _named(doc, "fastapi.request")}
    assert [line["route"] for line in timing] == [
        "/api/registry/work/{work_id}",
        "/api/auth/login",
        "/api/registry/work",
        "/api/registry/work/{work_id}",
        "spa_shell",
        "/mcp",
        "/api/auth/config",
    ]
    labels = [label for label in calls if label != "health"]
    for label, line in zip(labels, timing, strict=True):
        # The six contract fields come first and keep their meaning.
        assert tuple(line)[: len(ROUTE_TIMING_FIELDS)] == ROUTE_TIMING_FIELDS
        assert set(line) == {*ROUTE_TIMING_FIELDS, "dd.trace_id", "dd.span_id"}
        assert calls[label]["trace_header"] == line["dd.trace_id"]
        span = requests[line["dd.trace_id"]]
        assert span["resource"] == f"{line['method']} {line['route']}"
        assert span["tags"]["http.route"] == line["route"]
        assert int(span["span_id"], 16) == int(line["dd.span_id"])
    # The health check is traced but not timed, as before.
    assert calls["health"]["trace_header"] == ""
    assert "GET /health" in {span["resource"] for span in requests.values()}


def test_request_joins_the_trace_its_caller_sent(scenario) -> None:
    doc = scenario("app", True)
    (call,) = [c for c in doc["result"]["calls"] if c["label"] == "propagated"]
    assert call["trace_header"] == "0123456789abcdef0123456789abcdef"
    (span,) = [s for s in _named(doc, "fastapi.request") if s["trace_id"] == call["trace_header"]]
    assert span["parent_id"] == "0123456789abcdef"
    # The request span is this process's root: it is named before it closes.
    assert span["resource"] == "GET /api/auth/config"


def test_request_trace_contains_its_sql_and_tool_spans(scenario) -> None:
    doc = scenario("app", True)
    calls = {call["label"]: call for call in doc["result"]["calls"]}
    by_trace: dict[str, list[dict[str, Any]]] = {}
    for span in doc["spans"]:
        by_trace.setdefault(span["trace_id"], []).append(span)
    work = by_trace[calls["work_list"]["trace_header"]]
    assert any(span["name"] == "postgres.query" for span in work)
    mcp = by_trace[calls["mcp"]["trace_header"]]
    (tool,) = [span for span in mcp if span["name"] == "mira.mcp.tool"]
    assert tool["resource"] == "search_decisions"
    ids = {span["span_id"]: span for span in mcp}

    def under_tool(span: dict[str, Any]) -> bool:
        while span["parent_id"] in ids:
            span = ids[span["parent_id"]]
            if span is tool:
                return True
        return False

    # The search runs on a worker thread and stays in the tool's span.
    assert any(span["name"] == "postgres.query" and under_tool(span) for span in mcp)
    assert {
        "mira.mcp.admission_wait",
        "mira.mcp.executor_wait",
        "mira.db.reader_checkout",
        "mira.mcp.serialize",
    } <= {span["name"] for span in mcp if under_tool(span)}


def test_no_request_content_reaches_a_span(scenario) -> None:
    doc = scenario("app", True)
    _assert_clean(doc)
    exported = json.dumps(doc["spans"])
    for raw in ("TST-9", "TST-404", "scenario-user"):
        assert raw not in exported


# --- queued work, the seat worker and the LLM trace export ------------------


def test_queued_review_runs_in_its_own_trace_linked_to_the_request(scenario) -> None:
    doc = scenario("queue", True)
    assert doc["result"]["state"] == "succeeded" and doc["result"]["ran"]
    assert scenario("queue", False)["result"]["state"] == "succeeded"
    submit_trace = doc["result"]["submit_ids"]["dd.trace_id"]
    (job,) = _named(doc, "mira.review_api.job")
    assert job["trace_id"] != submit_trace
    assert job["parent_id"] == ""
    assert job["links"] == [submit_trace]
    assert job["tags"]["mira.outcome"] == "succeeded"
    assert job["tags"]["mira.role"] == "opinion"
    (wait,) = _named(doc, "mira.review_api.queue_wait")
    assert wait["parent_id"] == job["span_id"]
    assert wait["duration"] >= 0.25
    assert job["metrics"]["mira.queue_wait_ms"] >= 250
    assert any(
        span["name"] == "postgres.query" and span["trace_id"] == job["trace_id"]
        for span in doc["spans"]
    )
    _assert_clean(doc)


def test_seat_worker_traces_each_call_without_its_text(scenario) -> None:
    doc = scenario("worker", True)
    assert doc["result"] == scenario("worker", False)["result"]
    assert doc["result"]["answers"][0]["text"] == SECRETS["comment"]
    (work,) = _named(doc, "mira.seat.work")
    assert work["parent_id"] == ""
    assert work["tags"]["mira.kind"] == "review_call"
    assert work["tags"]["mira.outcome"] == "ok"
    assert work["metrics"]["mira.queue_wait_ms"] == 1500.0
    calls = [span for span in doc["spans"] if span["parent_id"] == work["span_id"]]
    assert [span["tags"]["http.url"] for span in calls] == [
        "http://127.0.0.1:8790",
        "http://source.invalid",
    ]
    assert all(span["resource"] == "http.request" for span in calls)
    _assert_clean(doc)


def test_llm_trace_export_is_unchanged_beside_datadog(scenario) -> None:
    on, off = scenario("otlp", True), scenario("otlp", False)
    assert on["traced"] and not off["traced"]
    assert on["result"] == off["result"]
    (exported,) = on["result"]["otlp_spans"]
    assert exported["name"] == "example.complete"
    assert exported["attributes"]["mira.prompt_text"] == SECRETS["prompt"]
    assert exported["attributes"]["gen_ai.usage.input_tokens"] == 3
    # The tracer did not replace the OpenTelemetry provider.
    assert on["result"]["global_provider"].startswith("opentelemetry.")
    assert [span["resource"] for span in _named(on, "mira.cli.command")] == ["llm"]
    # The prompt stays in the LLM export and never enters a Datadog span.
    _assert_clean(on)


# --- commands with the Agent unreachable ------------------------------------


def _command(args: list[str], tmp_path: Path, **extra: str) -> subprocess.CompletedProcess[str]:
    env = _child_env(traced=True)
    env["MIRA_INDEX_DIR"] = str(tmp_path / "idx")
    env.update(extra)
    started = time.monotonic()
    done = subprocess.run(
        [sys.executable, *args], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=120
    )
    assert time.monotonic() - started < 60
    return done


def test_index_command_runs_and_exits_with_the_agent_unreachable(tmp_path: Path) -> None:
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / "example.py").write_text("def example():\n    return 1\n")
    git = ["git", "-c", "user.name=Example", "-c", "user.email=example@example.invalid"]
    for step in (["init", "-q"], ["add", "."], ["commit", "-q", "-m", "example"]):
        subprocess.run([*git, *step], cwd=checkout, check=True, capture_output=True)
    done = _command(
        [
            "-c",
            "from mira.cli import main; main()",
            "index-repos",
            "--repo",
            f"example/example={checkout}",
        ],
        tmp_path,
    )
    assert done.returncode == 0, done.stderr[-2000:]
    assert "example/example: 1 symbols" in done.stdout
    # The command's trace was offered to the unreachable Agent and dropped.
    assert "127.0.0.1:9" in done.stderr


def test_worker_entry_point_exits_cleanly_with_the_agent_unreachable(tmp_path: Path) -> None:
    done = _command(["-m", "mira.auto_review.worker"], tmp_path)
    assert done.returncode == 0, done.stderr[-2000:]
    assert "seat worker staying stopped" in done.stderr
    assert "Datadog tracing enabled for auto-review-worker" in done.stderr
