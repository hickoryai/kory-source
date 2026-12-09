"""Server execution for the review API (HAI-15191).

A job submitted with ``execution_mode: "server"`` runs its model calls inside
Kory Source: router-acp roles on the service's in-process seat (stubbed here),
any other configured provider through ``create_llm`` (stubbed here). Server
jobs have no queue or running limit; requester jobs keep theirs. The
fixtures come from ``tests/test_review_api.py``.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from typing import Any

import pytest
from fastapi.testclient import TestClient

import mira.config
import mira.llm
from mira.dashboard.db import AppDatabase
from mira.llm.provider import LLMProvider
from mira.llm.router_acp import RouterTransportError
from mira.review_api import service as review_service
from mira.review_api.executor import ReviewExecutor
from mira.review_api.runner import JobOutcome
from mira.review_api.store import ReviewJobStore
from tests.test_review_api import (  # noqa: F401  (env is a fixture)
    BASE,
    HEAD,
    NEW_HEAD,
    OWNER,
    REPO,
    _auth,
    _client,
    _settings,
    _submit,
    _wait,
    env,
)

DIFF = (
    "diff --git a/app/handler.py b/app/handler.py\n"
    "--- a/app/handler.py\n+++ b/app/handler.py\n"
    "@@ -1,2 +1,3 @@\n def handle(x):\n-    return x\n+    y = x / 0\n+    return y\n"
)
HIT = {
    "relation": "narrows",
    "approved_id": "reg_aaaaaaaaaaaa",
    "existing_clause": "handlers stay sync",
    "new_clause": "divide before returning",
    "proposal_id": "",
    "path": "app/handler.py",
    "line": 2,
}


class StubLocalSeat:
    """Stands in for ``LocalSeat``: the relay's ``(status, payload)`` shapes."""

    def __init__(self, seat: Any) -> None:
        self.seat = seat
        self.bodies: list[dict[str, Any]] = []
        self.closed = False

    async def complete(self, body: dict[str, Any], timeout: float) -> tuple[int, dict[str, Any]]:
        self.bodies.append(body)
        try:
            answer = self.seat.respond(body["prompt"])
        except RouterTransportError as exc:
            status = {"seat_exhausted": 429, "workstation_outage": 503}.get(exc.kind, 502)
            return status, {"state": exc.kind, "error": str(exc), "actual_model": "unknown"}
        return 200, {"state": "ok", **answer, "requested_model": body["model"]}

    async def close_all(self) -> None:
        self.closed = True


@pytest.fixture
def server(env, monkeypatch):  # noqa: F811
    monkeypatch.setenv("MIRA_REVIEW_API_SERVER_EXECUTION", "1")
    stub = StubLocalSeat(env["seat"])
    monkeypatch.setattr(review_service, "_default_seat_factory", lambda: stub)
    return {**env, "local_seat": stub}


def _local(client: TestClient, head: str = HEAD, **extra: Any):
    body = {
        "repo": f"{OWNER}/{REPO}",
        "base_sha": BASE,
        "head_sha": head,
        "diff": DIFF,
        "role": "gate",
        "execution_mode": "server",
        **extra,
    }
    return client.post("/api/reviews", json=body, headers=_auth())


def _poll(client: TestClient, job_id: str) -> dict[str, Any]:
    """Poll without answering anything: the server owns every call."""
    deadline = time.time() + 20
    while time.time() < deadline:
        body = client.get(f"/api/reviews/{job_id}", headers=_auth()).json()
        assert body["pending_work"] == []
        if body["state"] in {"succeeded", "failed", "interrupted"}:
            return body
        time.sleep(0.02)
    raise AssertionError(f"job {job_id} did not finish")


def _with_contradiction(ctx: dict[str, Any], monkeypatch: pytest.MonkeyPatch):  # type: ignore[no-untyped-def]
    from mira.registry.db import RegistryDB
    from mira.registry.service import Registry

    registry = Registry(RegistryDB(path=str(ctx["tmp"] / "registry.db")))

    async def contradiction(**_kwargs: Any) -> dict[str, Any]:
        return {"status": "ran", "hits": [dict(HIT)]}

    monkeypatch.setattr(registry, "decision_check", contradiction)
    return registry


# ── done case ─────────────────────────────────────────────────────


def test_server_job_runs_on_the_service_seat_with_a_contradiction_note(server, monkeypatch):
    from mira.registry import set_registry

    set_registry(_with_contradiction(server, monkeypatch))
    try:
        with _client() as client:
            resp = _local(client)
            assert resp.status_code == 202, resp.text
            created = resp.json()
            assert created["execution_mode"] == "server"
            assert created["pending_work"] == []
            done = _poll(client, created["id"])
            report = client.get(f"/api/reviews/{created['id']}/report", headers=_auth())
    finally:
        set_registry(None)

    assert done["state"] == "succeeded", (done["error"], done["model_calls"])
    assert [f["severity"] for f in done["findings"]] == ["blocker"]
    assert done["findings"][0]["title"] == "Division by zero"
    # The contradiction is a note with exactly the documented fields.
    assert done["decision_check"] == {
        "status": "ran",
        "hits": [{k: v for k, v in HIT.items() if k != "proposal_id"}],
    }
    assert all(c["state"] == "ok" for c in done["model_calls"])
    assert done["models"]["actual"] == ["grok/grok-4.6"]
    assert server["local_seat"].bodies, "the service seat answered no call"
    # The router directive the job's role sets rides on every server call.
    assert {b["prompt"].splitlines()[0] for b in server["local_seat"].bodies} == {
        "[router: skill=review-pr]"
    }
    assert server["relay_calls"] == []
    assert server["github"].requests == []
    # Every call is on record and settled by the service.
    rows = (
        server["db"]
        ._sqlite_conn.execute(
            "SELECT state FROM review_api_work WHERE job_id = ?", (created["id"],)
        )
        .fetchall()
    )
    assert rows and {r[0] for r in rows} == {"answered"}
    assert report.status_code == 200
    assert "reg_aaaaaaaaaaaa" in report.text and "Notes, not findings" in report.text
    # The service closes its seat on shutdown.
    assert server["local_seat"].closed


def test_server_job_reports_a_seat_failure(server):
    server["seat"].fail_main = ["seat_exhausted", "seat_exhausted"]
    with _client() as client:
        done = _poll(client, _local(client).json()["id"])
    assert done["state"] == "failed"
    assert done["error"]["code"] == "seat_exhausted"


def test_server_job_without_a_usable_seat_fails_closed(server, monkeypatch):
    monkeypatch.setattr(review_service, "_default_seat_factory", lambda: None)
    with _client() as client:
        done = _poll(client, _local(client).json()["id"])
    assert done["state"] == "failed"
    assert done["error"]["code"] == "seat_provider_unconfigured"


def test_outside_answers_to_server_work_are_refused(server):
    store = ReviewJobStore(server["db"])
    job = store.create(
        principal="zane-laptop",
        owner=OWNER,
        repo=REPO,
        pr_number=0,
        head_sha=HEAD,
        base_sha=BASE,
        max_queued=10,
        snapshot_diff=DIFF,
        execution_mode="server",
    )
    assert job is not None
    store.claim_next(
        "w", lease_seconds=30, deadline_seconds=60, max_running=1, execution_mode="server"
    )
    work_id = store.create_work(job.id, "prompt", "auto", 60)
    with _client() as client:
        view = client.get(f"/api/reviews/{job.id}", headers=_auth()).json()
        assert view["pending_work"] == []
        resp = client.post(
            f"/api/reviews/{job.id}/work/{work_id}",
            json={"text": "x", "actual_model": "m"},
            headers=_auth(),
        )
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "work_not_pending"


# ── standard provider ─────────────────────────────────────────────


class StubStandardProvider(LLMProvider):
    """A configured non-router provider. Answers like the fake seat does."""

    def __init__(self, config: Any, seat: Any, roles: list[str]) -> None:
        super().__init__(config)
        self._seat = seat
        roles.append(config.model)

    def _prompt(self, messages: list[dict[str, str]], tools: list[dict] | None = None) -> str:
        text = "\n".join(str(m.get("content") or "") for m in messages)
        for tool in tools or []:
            text += f"\n`{tool['function']['name']}`"
        return text

    async def complete(self, messages, json_mode=True, temperature=None, max_tokens=None):  # type: ignore[no-untyped-def,override]
        return self._seat.respond(self._prompt(messages))["text"]

    async def complete_with_tools(self, messages, tools, temperature=None):  # type: ignore[no-untyped-def,override]
        return self._seat.respond(self._prompt(messages, tools))["text"]


def test_server_job_uses_the_configured_standard_provider(server, monkeypatch):
    monkeypatch.setattr(
        mira.config,
        "_global_defaults",
        {
            "llm": {
                "provider": "openai",
                "model": "vendor/review-model",
                "base_url": "https://llm.example.com/v1",
                "api_key": "test-key",
            },
            "review": {"self_critique": False},
        },
    )
    built: list[str] = []
    monkeypatch.setattr(
        mira.llm,
        "create_llm",
        lambda config: StubStandardProvider(config, server["seat"], built),
    )
    monkeypatch.setattr(
        review_service,
        "_default_seat_factory",
        lambda: pytest.fail("a standard provider must not start a router seat"),
    )
    with _client() as client:
        done = _poll(client, _local(client).json()["id"])
    assert done["state"] == "succeeded", done["error"]
    assert [f["severity"] for f in done["findings"]] == ["blocker"]
    assert len(built) >= 3  # review, indexing, security
    assert server["relay_calls"] == []


def _standard(server: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> list[str]:
    monkeypatch.setattr(
        mira.config,
        "_global_defaults",
        {
            "llm": {
                "provider": "openai",
                "model": "vendor/review-model",
                "base_url": "https://llm.example.com/v1",
                "api_key": "test-key",
            },
            "review": {"self_critique": False},
        },
    )
    built: list[str] = []
    monkeypatch.setattr(
        mira.llm, "create_llm", lambda config: StubStandardProvider(config, server["seat"], built)
    )
    return built


def test_standard_provider_calls_are_recorded(server, monkeypatch):
    _standard(server, monkeypatch)
    with _client() as client:
        done = _poll(client, _local(client).json()["id"])
    assert done["state"] == "succeeded", done["error"]
    assert done["model_calls"] and all(c["state"] == "ok" for c in done["model_calls"])
    assert done["models"]["actual"] == ["vendor/review-model"]


def test_a_configured_fallback_is_never_reported_as_the_primary(server, monkeypatch):
    _standard(server, monkeypatch)
    llm = mira.config._global_defaults["llm"]
    monkeypatch.setitem(llm, "fallback_model", "vendor/fallback-model")
    with _client() as client:
        done = _poll(client, _local(client).json()["id"])
    assert done["state"] == "succeeded", done["error"]
    assert done["model_calls"] and all(c["actual_model"] == "unknown" for c in done["model_calls"])
    assert done["models"] == {"requested": ["vendor/review-model"], "actual": []}


def test_a_failed_standard_provider_call_fails_the_job(server, monkeypatch):
    # The security pass is optional: the engine absorbs its error. The job
    # must still fail, so a gate never passes on a review that did not run.
    _standard(server, monkeypatch)
    server["seat"].fail_security = "router_failed"
    with _client() as client:
        done = _poll(client, _local(client).json()["id"])
    assert done["state"] == "failed"
    assert done["error"]["code"] == "model_call_failed"
    assert any(c["state"] == "provider_error" for c in done["model_calls"])


def test_requester_job_still_refuses_a_standard_provider(env, monkeypatch):  # noqa: F811
    monkeypatch.setattr(
        mira.config, "_global_defaults", {"llm": {"provider": "openai", "model": "m"}}
    )
    with _client() as client:
        done = _wait(client, _submit(client).json()["id"])
    assert done["error"]["code"] == "seat_provider_unconfigured"


# ── submission rules ──────────────────────────────────────────────


def test_server_mode_with_the_flag_off_returns_503_before_github(env):  # noqa: F811
    with _client() as client:
        local = _local(client)
        pr = _submit(client, execution_mode="server")
    for resp in (local, pr):
        assert resp.status_code == 503
        assert resp.json()["error"]["code"] == "server_execution_unavailable"
    assert env["github"].requests == []


def test_default_execution_mode_is_requester(server):
    with _client() as client:
        created = _submit(client).json()
        assert created["execution_mode"] == "requester"
        done = _wait(client, created["id"])
    assert done["state"] == "succeeded"
    assert server["local_seat"].bodies == []


def test_unknown_execution_mode_is_rejected(server):
    with _client() as client:
        resp = _local(client, execution_mode="cloud")
    assert resp.status_code == 422


def test_server_pr_review_reads_github_and_runs_on_the_server(server):
    with _client() as client:
        resp = _submit(client, execution_mode="server", role="gate")
        assert resp.status_code == 202, resp.text
        done = _poll(client, resp.json()["id"])
    assert done["state"] == "succeeded", done["error"]
    assert done["reviewed_head_sha"] == HEAD
    assert server["local_seat"].bodies
    assert server["github"].writes == []


def test_server_and_requester_jobs_do_not_deduplicate_each_other(env):  # noqa: F811
    store = ReviewJobStore(env["db"])
    server_job = _row(store, "server", 0)
    assert server_job is not None
    found = store.find_active("p", OWNER, REPO, 0, HEAD, "server")
    assert found is not None and found.id == server_job.id
    assert store.find_active("p", OWNER, REPO, 0, HEAD) is None  # requester by default
    requester_job = _row(store, "requester", 0)
    assert requester_job is not None
    found = store.find_active("p", OWNER, REPO, 0, HEAD)
    assert found is not None and found.id == requester_job.id


def _no_app_client() -> TestClient:
    from mira.platforms.server import create_app

    return TestClient(create_app(app_auth=None, bot_name="kory"), base_url="https://testserver")


def test_server_snapshot_runs_without_a_github_app(server):
    with _no_app_client() as client:
        resp = _local(client)
        assert resp.status_code == 202, resp.text
        done = _poll(client, resp.json()["id"])
        pr = _submit(client, execution_mode="server")
        requester_local = _local(client, head=NEW_HEAD, execution_mode="requester")
        requester_pr = _submit(client)
    assert done["state"] == "succeeded", done["error"]
    for refused in (pr, requester_local, requester_pr):
        assert refused.status_code == 503
        assert refused.json()["error"]["code"] == "review_execution_unavailable"


# ── limits ────────────────────────────────────────────────────────


def _row(store: ReviewJobStore, mode: str, number: int, *, max_queued: int = 10):
    return store.create(
        principal="p",
        owner=OWNER,
        repo=REPO,
        pr_number=number,
        head_sha=HEAD,
        base_sha=BASE,
        max_queued=max_queued,
        execution_mode=mode,
    )


def test_store_limits_count_requester_jobs_only(env):  # noqa: F811
    store = ReviewJobStore(env["db"])
    assert _row(store, "requester", 1, max_queued=1) is not None
    assert _row(store, "requester", 2, max_queued=1) is None  # requester queue full
    servers = [_row(store, "server", n, max_queued=1) for n in (3, 4, 5)]
    assert all(servers)  # never refused for the queue
    # Server jobs do not use up requester queue room either.
    store2 = ReviewJobStore(env["db"])
    assert store2.claim_next("w", lease_seconds=30, deadline_seconds=60, max_running=1)
    assert _row(store, "requester", 6, max_queued=1) is not None

    # The requester cap is full (one running), yet every server job is claimed.
    for _ in servers:
        claimed = store.claim_next(
            "w", lease_seconds=30, deadline_seconds=60, max_running=1, execution_mode="server"
        )
        assert claimed is not None and claimed.execution_mode == "server"
    assert store.running_count("server") == 3
    # Three server jobs running do not free or take a requester slot.
    assert store.claim_next("w", lease_seconds=30, deadline_seconds=60, max_running=1) is None
    assert store.claim_next("w", lease_seconds=30, deadline_seconds=60, max_running=2)
    assert store.running_count("requester") == 2


async def test_executor_starts_server_jobs_while_requester_slots_are_full(env):  # noqa: F811
    store = ReviewJobStore(env["db"])
    release = asyncio.Event()
    started: list[str] = []

    async def runner(job, reader_factory, set_stage):  # type: ignore[no-untyped-def]
        started.append(job.execution_mode)
        await release.wait()
        return JobOutcome("succeeded", result={})

    for n in (1, 2):
        _row(store, "requester", n)
    for n in (3, 4, 5):
        _row(store, "server", n)
    executor = ReviewExecutor(
        store, _settings(max_running=1, server_execution=True), None, runner=runner
    )
    await executor.start()
    try:
        deadline = time.time() + 5
        while len(started) < 4 and time.time() < deadline:
            await asyncio.sleep(0.02)
        await asyncio.sleep(0.1)
        assert sorted(started) == ["requester", "server", "server", "server"]
        assert store.running_count("requester") == 1
        release.set()
        await executor.drain()
        deadline = time.time() + 5
        while len(started) < 5 and time.time() < deadline:
            await asyncio.sleep(0.02)
        assert started.count("requester") == 2
    finally:
        release.set()
        await executor.drain()
        await executor.stop()


async def test_executor_with_server_execution_off_leaves_server_jobs_queued(env):  # noqa: F811
    store = ReviewJobStore(env["db"])
    ran: list[str] = []

    async def runner(job, reader_factory, set_stage):  # type: ignore[no-untyped-def]
        ran.append(job.execution_mode)
        return JobOutcome("succeeded", result={})

    server_job = _row(store, "server", 1)
    requester_job = _row(store, "requester", 2)
    assert server_job is not None and requester_job is not None
    executor = ReviewExecutor(store, _settings(), None, runner=runner)
    await executor.start()
    try:
        await asyncio.sleep(0.2)
        await executor.drain()
    finally:
        await executor.stop()
    assert ran == ["requester"]
    assert store.get(server_job.id).state == "queued"  # type: ignore[union-attr]


def test_server_job_is_accepted_while_the_requester_queue_is_full(server, monkeypatch):
    monkeypatch.setenv("MIRA_REVIEW_API_MAX_QUEUED", "0")
    with _client() as client:
        refused = _submit(client)
        accepted = _local(client)
        assert refused.status_code == 429
        assert accepted.status_code == 202, accepted.text
        assert _poll(client, accepted.json()["id"])["state"] == "succeeded"


# ── schema ────────────────────────────────────────────────────────


def test_schema_upgrade_adds_execution_mode(tmp_path, monkeypatch):
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE review_api_jobs (id TEXT PRIMARY KEY, principal TEXT NOT NULL, "
        "platform TEXT NOT NULL DEFAULT 'github', owner TEXT NOT NULL, repo TEXT NOT NULL, "
        "pr_number INTEGER NOT NULL, requested_head_sha TEXT NOT NULL, "
        "reviewed_head_sha TEXT NOT NULL DEFAULT '', base_sha TEXT NOT NULL DEFAULT '', "
        "merge_base_sha TEXT NOT NULL DEFAULT '', state TEXT NOT NULL, stage TEXT NOT NULL, "
        "error_code TEXT NOT NULL DEFAULT '', error_message TEXT NOT NULL DEFAULT '', "
        "result_json TEXT NOT NULL DEFAULT '', model_calls_json TEXT NOT NULL DEFAULT '[]', "
        "lease_owner TEXT NOT NULL DEFAULT '', lease_expires_at DOUBLE PRECISION NOT NULL "
        "DEFAULT 0, deadline_at DOUBLE PRECISION NOT NULL DEFAULT 0, created_at DOUBLE "
        "PRECISION NOT NULL DEFAULT 0, started_at DOUBLE PRECISION NOT NULL DEFAULT 0, "
        "updated_at DOUBLE PRECISION NOT NULL DEFAULT 0, finished_at DOUBLE PRECISION NOT "
        "NULL DEFAULT 0)"
    )
    conn.execute(
        "INSERT INTO review_api_jobs (id, principal, owner, repo, pr_number, "
        "requested_head_sha, state, stage) VALUES ('rev_old', 'p', 'o', 'r', 1, ?, "
        "'succeeded', 'done')",
        (HEAD,),
    )
    conn.commit()
    conn.close()

    db = AppDatabase(url=str(path), admin_password="pw")
    store = ReviewJobStore(db)
    ReviewJobStore(db)  # idempotent
    old = store.get("rev_old")
    assert old is not None
    assert (old.role, old.snapshot_diff, old.execution_mode) == ("opinion", "", "requester")
    assert json.loads(old.model_calls_json) == []
