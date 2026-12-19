"""Scenarios for ``tests/test_datadog_tracing.py``, each run in its own process.

Starting the tracer patches libraries for the life of the process, so nothing
here may run inside the pytest process. Usage::

    python -m tests.datadog_scenarios <scenario> <output.json> [postgres-url]

The scenario runs with tracing on when ``MIRA_DATADOG_TRACING`` is set and off
otherwise, through the same code. It writes one JSON document: what the
application returned, and every span as it would be exported (after the
sanitiser). All values are synthetic.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import os
import sys
import tempfile
import threading
import time
from typing import Any

# Seeded values that must never appear in a span or a SQL comment.
SECRETS = {
    "password": "pw-SECRETPASSWORD-1",
    "query": "SECRETQUERYVALUE2",
    "header": "SECRETHEADERVALUE3",
    "param": "SECRETSQLPARAM4",
    "prompt": "SECRETPROMPTTEXT5",
    "comment": "SECRETCOMMENTBODY6",
    "literal": "SECRETSQLLITERAL7",
    "jwt_key": "SECRETSIGNINGKEY8-0123456789abcdef0123456789",
    "nested_comment": "SECRETNESTEDCOMMENT9",
    "bare_backslash": "SECRETBAREBACKSLASH10",
}

SPANS: list[dict[str, Any]] = []


def start_tracing() -> bool:
    """Start tracing if requested and capture what the sanitiser lets through."""
    from mira.tracing import datadog

    if not datadog.setup("scenario"):
        return False
    from ddtrace.trace import TraceFilter, tracer

    class Capture(TraceFilter):
        def process_trace(self, trace: list[Any]) -> list[Any]:
            for span in trace:
                SPANS.append(
                    {
                        "name": span.name,
                        "resource": span.resource,
                        "type": span.span_type,
                        "service": span.service,
                        "trace_id": f"{span.trace_id:032x}",
                        "span_id": f"{span.span_id:016x}",
                        "parent_id": f"{span.parent_id:016x}" if span.parent_id else "",
                        "error": span.error,
                        "duration": span.duration,
                        "tags": span.get_tags(),
                        "metrics": span.get_metrics(),
                        "links": [f"{link.trace_id:032x}" for link in span._get_links()],
                    }
                )
            return trace

    tracer.configure(trace_processors=[*datadog._processors, Capture()])
    return True


def flush() -> None:
    from mira.tracing import datadog

    datadog.flush()


def _own_statement(execute: Any, comment: str = "") -> str:
    """The statement text PostgreSQL received for this very query."""
    rows = execute(
        f"SELECT {comment}query FROM pg_stat_activity WHERE pid = pg_backend_pid() AND ? = ?",
        ("a", "a"),
    )
    return str(rows[0][0])


def scenario_db(url: str) -> dict[str, Any]:
    """Registry and index statements through their normal classes."""
    import psycopg

    from mira.tracing import datadog

    os.environ["DATABASE_URL"] = url
    os.environ["MIRA_INDEX_DIR"] = tempfile.mkdtemp()
    from mira.dashboard.db import AppDatabase
    from mira.index.store import IndexStore
    from mira.registry.db import RegistryDB

    out: dict[str, Any] = {}
    db = RegistryDB(url=url)
    flush()
    SPANS.clear()

    with datadog.span("mira.cli.command", resource="parameterized"):
        out["parameterized"] = db.execute("SELECT ?::text, ?::int", (SECRETS["param"], 7))
        out["literal"] = db.execute(f"SELECT '{SECRETS['literal']}'::text, 41 + 1")
        out["statement_seen_by_postgres"] = _own_statement(db.execute)
        out["statement_with_nested_comment"] = _own_statement(
            db.execute, f"/* outer /* inner */ {SECRETS['nested_comment']} */ "
        )
        out["bare_backslash"] = db.execute(rf"SELECT '\{SECRETS['bare_backslash']}'::text")
        out["ids"] = datadog.correlation()

    with datadog.span("mira.cli.command", resource="prepared"):
        out["repeated"] = [db.execute("SELECT ?::int * 2", (n,))[0][0] for n in range(8)]
        out["server_prepared"] = db.execute(
            "SELECT count(*) FROM pg_prepared_statements WHERE statement LIKE ?",
            ("%::int * 2%",),
        )[0][0]

    with datadog.span("mira.cli.command", resource="batch"):
        store = IndexStore.open("example-owner", "example-repo")
        out["index_backend"] = type(store).__name__
        review_id = store.record_review(
            pr_number=7,
            pr_title="t",
            pr_url="https://example.invalid/pr/7",
            comments_posted=2,
            blockers=0,
            warnings=0,
            suggestions=2,
            files_reviewed=1,
            lines_changed=1,
            tokens_used=1,
            duration_ms=1,
            categories="",
        ).id
        store.add_review_comments(
            review_id,
            7,
            "https://example.invalid/pr/7",
            [
                {"path": "a.py", "line": n, "title": "t", "body": SECRETS["comment"]}
                for n in (1, 2, 3)
            ],
        )
        store._commit()
        with psycopg.connect(url, autocommit=True) as check:
            out["batch_rows"] = check.execute(
                "SELECT line, body FROM review_comments ORDER BY line"
            ).fetchall()

    with datadog.span("mira.cli.command", resource="transaction"):
        db.execute("CREATE TABLE scenario_rows (n INTEGER PRIMARY KEY, note TEXT NOT NULL)")
        with db.transaction():
            db.execute("SELECT pg_advisory_xact_lock(?)", (424242,))
            db.execute("INSERT INTO scenario_rows VALUES (?, ?)", (1, SECRETS["param"]))
            db.execute("INSERT INTO scenario_rows VALUES (?, ?)", (2, "kept"))
        with contextlib.suppress(RuntimeError), db.transaction():
            db.execute("INSERT INTO scenario_rows VALUES (?, ?)", (3, "rolled back"))
            raise RuntimeError("roll back")
        out["transaction_rows"] = db.execute("SELECT n FROM scenario_rows ORDER BY n")

    def drop_backend() -> None:
        pid = db.execute("SELECT pg_backend_pid()")[0][0]
        with psycopg.connect(url, autocommit=True) as admin:
            admin.execute("SELECT pg_terminate_backend(%s)", (pid,))
        time.sleep(0.2)

    with datadog.span("mira.cli.command", resource="reconnect"):
        drop_backend()
        out["after_reconnect"] = db.execute("SELECT ?::int", (5,))
        out["statement_after_reconnect"] = _own_statement(db.execute)
        drop_backend()
        with db.transaction():
            db.execute("INSERT INTO scenario_rows VALUES (?, ?)", (4, "after reconnect"))
        out["rows_after_reconnect"] = db.execute("SELECT n FROM scenario_rows ORDER BY n")

    with datadog.span("mira.cli.command", resource="waits"):
        holding = threading.Event()

        def hold() -> None:
            with db.transaction():
                holding.set()
                time.sleep(0.3)

        holder = threading.Thread(target=hold)
        holder.start()
        holding.wait(5)
        out["after_lock_wait"] = db.execute("SELECT ?::int", (9,))
        holder.join()

        for _ in range(2):
            with db.search_reader(time.monotonic() + 5) as reader:
                out["reader"] = reader.execute("SELECT ?::int", (11,))

        app_db = AppDatabase(url=url, admin_password=SECRETS["password"])
        busy = threading.Event()

        def sleep_on_shared_connection() -> None:
            with app_db._pg_cursor() as cur:
                busy.set()
                cur.execute("SELECT pg_sleep(0.4)")

        sleeper = threading.Thread(target=sleep_on_shared_connection)
        sleeper.start()
        busy.wait(5)
        time.sleep(0.1)
        with app_db._pg_cursor() as cur:
            cur.execute("SELECT %s::int", (13,))
            out["after_connection_wait"] = cur.fetchall()
        sleeper.join()

    db.close()
    return out


def scenario_app(url: str) -> dict[str, Any]:
    """The production app from ``create_app``, driven over HTTP."""
    os.environ["DATABASE_URL"] = url
    os.environ["MIRA_INDEX_DIR"] = tempfile.mkdtemp()
    os.environ["ADMIN_PASSWORD"] = SECRETS["password"]
    os.environ["REGISTRY_JWT_SECRET"] = SECRETS["jwt_key"]
    os.environ["MIRA_UI_DIST"] = tempfile.mkdtemp()

    from fastapi.testclient import TestClient

    from mira.platforms.server import create_app
    from mira.registry.auth import mint_token

    client = TestClient(create_app())
    flush()
    SPANS.clear()
    stdout, sys.stdout = sys.stdout, io.StringIO()
    calls: list[dict[str, Any]] = []

    def record(label: str, response: Any) -> None:
        try:
            body = response.json()
        except ValueError:
            body = response.text
        calls.append(
            {
                "label": label,
                "status": response.status_code,
                "body": body,
                "trace_header": response.headers.get("x-trace-id", ""),
            }
        )

    try:
        record(
            "refused",
            client.get(
                f"/api/registry/work/TST-9?token={SECRETS['query']}",
                headers={"Authorization": f"Bearer {SECRETS['header']}"},
            ),
        )
        record(
            "login",
            client.post(
                "/api/auth/login", json={"username": "admin", "password": SECRETS["password"]}
            ),
        )
        record("work_list", client.get(f"/api/registry/work?q={SECRETS['query']}"))
        record("work_missing", client.get("/api/registry/work/TST-404"))
        record("decisions", client.get("/api/registry/decisions"))
        record("health", client.get("/health"))
        token = mint_token("human", "scenario-user", ttl=600, key=SECRETS["jwt_key"])
        record(
            "mcp",
            client.post(
                "/mcp",
                headers={"Authorization": f"Bearer {token}"},
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {
                        "name": "search_decisions",
                        "arguments": {"query": SECRETS["prompt"]},
                    },
                },
            ),
        )
        record(
            "propagated",
            client.get(
                "/api/auth/config",
                headers={"traceparent": "00-0123456789abcdef0123456789abcdef-0123456789abcdef-01"},
            ),
        )
    finally:
        printed, sys.stdout = sys.stdout.getvalue(), stdout
    timing = []
    for line in printed.splitlines():
        with contextlib.suppress(ValueError):
            parsed = json.loads(line)
            if isinstance(parsed, dict) and parsed.get("event") == "route_timing":
                timing.append(parsed)
    return {"calls": calls, "route_timing": timing}


def scenario_queue(url: str) -> dict[str, Any]:
    """A review job: queued under one trace, run by the executor under another."""
    from mira.tracing import datadog

    os.environ["MIRA_INDEX_DIR"] = tempfile.mkdtemp()
    from mira.dashboard.db import AppDatabase
    from mira.review_api.executor import ReviewExecutor
    from mira.review_api.runner import JobOutcome
    from mira.review_api.settings import ReviewApiSettings
    from mira.review_api.store import ReviewJobStore

    db = AppDatabase(url=url, admin_password=SECRETS["password"])
    db.register_repo("example-owner", "example-repo", installation_id=1)
    store = ReviewJobStore(db)
    ran: list[str] = []

    async def runner(job: Any, reader_factory: Any, set_stage: Any) -> JobOutcome:
        set_stage("reviewing")
        ran.append(job.id)
        return JobOutcome("succeeded", result={"findings": []})

    settings = ReviewApiSettings(
        enabled=True,
        max_running=2,
        max_queued=10,
        deadline_seconds=60,
        lease_seconds=30,
        poll_seconds=0.05,
        public_url="",
    )

    async def main() -> dict[str, Any]:
        flush()
        SPANS.clear()
        with datadog.span("mira.cli.command", resource="submit"):
            submit_ids = datadog.correlation()
            job = store.create(
                principal="scenario",
                owner="example-owner",
                repo="example-repo",
                pr_number=7,
                head_sha="a" * 40,
                base_sha="b" * 40,
                max_queued=10,
            )
        assert job is not None
        await asyncio.sleep(0.3)
        executor = ReviewExecutor(store, settings, lambda *_: None, runner=runner)
        await executor.start()
        deadline = time.time() + 20
        state = ""
        while time.time() < deadline and state != "succeeded":
            await asyncio.sleep(0.05)
            state = store.get(job.id).state  # type: ignore[union-attr]
        await executor.stop()
        return {"state": state, "ran": ran == [job.id], "submit_ids": submit_ids}

    return asyncio.run(main())


def scenario_worker(_url: str) -> dict[str, Any]:
    """The seat worker loop taking one call and answering it."""
    from httpx import AsyncClient, MockTransport, Request, Response

    os.environ["KORY_SOURCE_AUTO_REVIEW"] = "1"
    os.environ["KORY_SOURCE_URL"] = "http://source.invalid"
    os.environ["KORY_SOURCE_AUTO_REVIEW_TOKEN"] = SECRETS["header"]
    os.environ["MIRA_KORY_URL"] = "http://127.0.0.1:8790"
    from mira.auto_review.worker import run_worker

    answered = asyncio.Event()
    given = False
    answers: list[dict[str, Any]] = []

    async def handle(request: Request) -> Response:
        nonlocal given
        if request.url.path == "/api/auto-review/work":
            if given:
                return Response(204)
            given = True
            return Response(
                200,
                json={
                    "work_id": "work-1",
                    "request_id": "request-1",
                    "queue_wait_seconds": 1.5,
                    "body": {"prompt": SECRETS["prompt"]},
                    "timeout_seconds": 30,
                },
            )
        if request.url.path == "/api/agent/llm-complete":
            return Response(200, json={"text": SECRETS["comment"], "actual_model": "example"})
        answers.append(json.loads(request.content))
        answered.set()
        return Response(200, json={})

    async def main() -> dict[str, Any]:
        async with AsyncClient(transport=MockTransport(handle)) as client:
            worker = asyncio.create_task(run_worker(client=client))
            try:
                await asyncio.wait_for(answered.wait(), 10)
                await asyncio.sleep(0.1)
            finally:
                worker.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await worker
        return {"answers": answers}

    return asyncio.run(main())


def scenario_otlp(_url: str) -> dict[str, Any]:
    """The LLM trace export and Datadog tracing in one process."""
    from opentelemetry import trace
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    from mira.tracing import datadog, otlp

    exporter = InMemorySpanExporter()
    import opentelemetry.exporter.otlp.proto.http.trace_exporter as http_exporter

    http_exporter.OTLPSpanExporter = lambda **_: exporter  # type: ignore[assignment,misc]
    otlp.setup_otlp_tracing(
        endpoint="https://collector.invalid/v1/traces", service_name="example-service"
    )

    async def complete() -> dict[str, Any]:
        return {"model": "example-model", "text": "answer", "usage": {"input_tokens": 3}}

    async def main() -> Any:
        with datadog.span("mira.cli.command", resource="llm"):
            return await otlp.traced_llm_call(
                complete, name="example.complete", prompt=SECRETS["prompt"], provider="example"
            )

    result = asyncio.run(main())
    assert otlp._provider is not None
    otlp._provider.force_flush()
    spans = exporter.get_finished_spans()
    return {
        "result": result,
        "otlp_spans": [
            {"name": span.name, "attributes": dict(span.attributes or {})} for span in spans
        ],
        "global_provider": type(trace.get_tracer_provider()).__module__,
    }


SCENARIOS = {
    "db": scenario_db,
    "app": scenario_app,
    "queue": scenario_queue,
    "worker": scenario_worker,
    "otlp": scenario_otlp,
}


def main(argv: list[str]) -> int:
    name, output = argv[0], argv[1]
    url = argv[2] if len(argv) > 2 else ""
    traced = start_tracing()
    result = SCENARIOS[name](url)
    flush()
    document = {
        "traced": traced,
        "ddtrace_imported": "ddtrace" in sys.modules,
        "result": result,
        "spans": SPANS,
    }
    with open(output, "w") as handle:
        json.dump(document, handle, default=str)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
