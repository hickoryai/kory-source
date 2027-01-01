"""Review-without-post API (HAI-12286).

These tests boot the real app (``create_app`` + lifespan), the real job
executor, and the real review engine. GitHub is an ``httpx.MockTransport``
that fails any non-GET request. Model calls are answered the way the Kory
Code client answers them (HAI-12330): poll ``pending_work`` and post each
completion to ``/api/reviews/{id}/work/{work_id}``. The relay HTTP transport
must never run. The database is SQLite under a temporary ``MIRA_INDEX_DIR``.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import sqlite3
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

import mira.config
import mira.dashboard.api as dashboard_api
from mira.auto_review.store import AutoReviewStore
from mira.core.repository_checks import RULE_PACK_PATH
from mira.dashboard.db import AppDatabase
from mira.llm.kory import KoryProvider, RouterTransportError
from mira.models import PRInfo, ReviewResult
from mira.review_api import runner as review_runner
from mira.review_api import service as review_service
from mira.review_api.executor import ReviewExecutor
from mira.review_api.runner import JobOutcome, run_job
from mira.review_api.settings import ReviewApiSettings
from mira.review_api.snapshot import (
    FrozenSnapshot,
    PullMeta,
    ReadOnlySnapshotProvider,
    ReadOnlyViolation,
    SnapshotReader,
)
from mira.review_api.store import ReviewJobStore
from tests.screening_steps import LARGE, PROHIBITION

OWNER, REPO = "hickoryai", "widget"
HEAD = "a" * 40
NEW_HEAD = "c" * 40
BASE = "b" * 40
MERGE_BASE = "d" * 40
ENGINEER_TOKEN = "kst_engineer_secret"
RELAY_TOKEN = "kst_relay_secret"
OTHER_TOKEN = "kst_other_repo_secret"

PATCH = "@@ -1,2 +1,3 @@\n def handle(x):\n-    return x\n+    y = x / 0\n+    return y\n"
FINDING = {
    "path": "app/handler.py",
    "line": 2,
    "end_line": None,
    "severity": "blocker",
    "category": "bug",
    "title": "Division by zero",
    "body": "`x / 0` always raises `ZeroDivisionError`.",
    "confidence": 0.95,
    "existing_code": "    y = x / 0",
}


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


# ── fakes ──────────────────────────────────────────────────────────


class FakeGitHub:
    """Serves one repo's PRs by SHA and records every request."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.writes: list[str] = []
        self.pulls: dict[int, dict[str, Any]] = {}
        # Compare results are keyed by head SHA: commits are immutable.
        self.compares: dict[str, list[dict[str, Any]]] = {}
        self.add_pull(7, title="Divide things", head=HEAD)

    def add_pull(self, number: int, *, title: str, head: str, **extra: Any) -> None:
        self.pulls[number] = {
            "number": number,
            "title": title,
            "body": "PR body",
            "state": "open",
            "head": {"sha": head, "ref": "feature", "repo": {"full_name": f"{OWNER}/{REPO}"}},
            "base": {"sha": BASE, "ref": "main"},
            "html_url": f"https://github.com/{OWNER}/{REPO}/pull/{number}",
            "user": {"login": "dev"},
            "changed_files": 2,
            **extra,
        }
        self.compares[head] = [
            {"filename": "app/handler.py", "status": "modified", "patch": PATCH},
            {"filename": "assets/logo.png", "status": "added"},
        ]

    def move_head(self, number: int, sha: str) -> None:
        self.pulls[number]["head"]["sha"] = sha

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.method != "GET":
            self.writes.append(f"{request.method} {request.url.path}")
            return httpx.Response(500, json={"message": "write attempted"})
        path = request.url.path
        prefix = f"/repos/{OWNER}/{REPO}"
        if not path.startswith(prefix):
            return httpx.Response(404, json={})
        rest = path[len(prefix) :]
        if rest.startswith("/pulls/"):
            pull = self.pulls.get(int(rest.split("/")[2]))
            if pull is None:
                return httpx.Response(404, json={})
            return httpx.Response(200, json=pull)
        if rest.startswith("/compare/"):
            base, _, head = rest[len("/compare/") :].partition("...")
            files = self.compares.get(head) if base == BASE else None
            if files is None:
                return httpx.Response(404, json={})
            page = int(request.url.params.get("page", "1"))
            return httpx.Response(
                200,
                json={
                    "merge_base_commit": {"sha": MERGE_BASE},
                    "files": files if page == 1 else [],
                },
            )
        if rest == f"/contents/{RULE_PACK_PATH}":
            assert "ref" not in request.url.params
            return httpx.Response(404, json={})
        if rest.startswith("/contents/"):
            content = base64.b64encode(b"def handle(x):\n    y = x / 0\n    return y\n").decode()
            return httpx.Response(200, json={"content": content})
        if rest.startswith("/git/trees/"):
            return httpx.Response(200, json={"tree": [{"path": "app/handler.py", "type": "blob"}]})
        if rest == "/commits":
            return httpx.Response(200, json=[])
        return httpx.Response(404, json={})

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handler)


class FakeSeat:
    """Stands in for the requester's seat: one prompt in, one completion out."""

    def __init__(self) -> None:
        self.prompts: list[str] = []
        self.findings: list[dict[str, Any]] = [FINDING]
        self.actual_model = "grok/grok-4.6"
        self.fail_main: list[str] = []  # router states for successive main-review calls
        self.fail_security: str | None = None

    def respond(self, prompt: str) -> dict[str, Any]:
        self.prompts.append(prompt)
        actual = self.actual_model
        if "Title: Other PR" in prompt or "Other PR" in prompt:
            actual = "claude/sonnet-5.5"
        if "`submit_walkthrough`" in prompt:
            text = {
                "summary": "Adds a division.",
                "change_groups": [
                    {
                        "label": "Core",
                        "files": [
                            {
                                "path": "app/handler.py",
                                "change_type": "modified",
                                "description": "divides",
                            }
                        ],
                    }
                ],
            }
        elif "`submit_review`" in prompt and "dedicated security reviewer" in prompt:
            if self.fail_security:
                raise RouterTransportError("busy", kind=self.fail_security)
            text = {"comments": [], "summary": "No security issues."}
        elif "`submit_review`" in prompt:
            if self.fail_main:
                raise RouterTransportError("busy", kind=self.fail_main.pop(0))
            text = {"comments": self.findings, "summary": "One problem."}
        else:
            return {"text": "Summary of the review.", "actual_model": actual}
        return {"text": json.dumps(text), "actual_model": actual}


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path / "idx"))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("LLM_OTLP_ENDPOINT", raising=False)
    # Set to values that would fail if read: the review API has no relay.
    monkeypatch.setenv("MIRA_KORY_URL", "http://relay.example.com")
    monkeypatch.setenv("MIRA_KORY_TOKEN", "must-not-be-sent")
    monkeypatch.setenv("MIRA_KORY_SESSION", "must-not-be-sent")
    monkeypatch.setattr(review_runner, "WORK_POLL_SECONDS", 0.01)
    monkeypatch.setenv("MIRA_KORY_ALLOW_UNTRACED", "1")
    monkeypatch.setenv("MIRA_REVIEW_API_ENABLED", "1")
    monkeypatch.setenv(
        "MIRA_REVIEW_API_TOKENS",
        json.dumps(
            [
                {
                    "principal": "zane-laptop",
                    "kind": "engineer",
                    "sha256": _digest(ENGINEER_TOKEN),
                    "repos": [f"{OWNER}/{REPO}"],
                },
                {
                    "principal": "kory-relay",
                    "kind": "relay",
                    "sha256": _digest(RELAY_TOKEN),
                    "repos": [f"{OWNER}/*"],
                },
                {
                    "principal": "elsewhere",
                    "kind": "engineer",
                    "sha256": _digest(OTHER_TOKEN),
                    "repos": ["someone/else"],
                },
            ]
        ),
    )
    db = AppDatabase(url=str(tmp_path / "app.db"), admin_password="pw")
    db.register_repo(OWNER, REPO, installation_id=42)
    monkeypatch.setattr(dashboard_api, "_app_db", db)
    monkeypatch.setattr(
        mira.config,
        "_global_defaults",
        {
            "llm": {"provider": "kory", "model": "auto", "kory_max_retries": 1},
            "review": {"self_critique": False},
        },
    )

    github = FakeGitHub()
    seat = FakeSeat()

    relay_calls: list[dict[str, Any]] = []

    async def relay_spy(self, request):  # type: ignore[no-untyped-def]
        relay_calls.append(request)
        raise AssertionError("the review API dialed the relay")

    monkeypatch.setattr(KoryProvider, "_http_transport", relay_spy)
    monkeypatch.setattr(sys.modules[__name__], "_SEAT", seat)
    KoryProvider.call_log.clear()

    original_factory = review_service.github_reader_factory
    monkeypatch.setattr(
        review_service,
        "github_reader_factory",
        lambda app_auth, transport=None: original_factory(app_auth, transport=github.transport()),
    )

    async def no_backfill(_auth):  # type: ignore[no-untyped-def]
        return None

    async def no_poller():  # type: ignore[no-untyped-def]
        return None

    monkeypatch.setattr("mira.platforms.server.backfill_missing_indexes", no_backfill)
    monkeypatch.setattr("mira.security.poller.run_forever", no_poller)
    monkeypatch.setattr(review_runner, "custom_rules_providers", [])
    return {"db": db, "github": github, "seat": seat, "tmp": tmp_path, "relay_calls": relay_calls}


class FakeAppAuth:
    async def get_installation_token(self, installation_id: int) -> str:
        assert installation_id == 42
        return "ghs_installation"


def _client(base_url: str = "https://testserver") -> TestClient:
    from mira.platforms.server import create_app

    app = create_app(app_auth=FakeAppAuth(), webhook_secret="s", bot_name="kory")  # type: ignore[arg-type]
    return TestClient(app, base_url=base_url)


def _auth(token: str = ENGINEER_TOKEN) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _submit(client: TestClient, token: str = ENGINEER_TOKEN, **body: Any) -> httpx.Response:
    payload = {"repo": f"{OWNER}/{REPO}", "pr_number": 7, "head_sha": HEAD, **body}
    return client.post("/api/reviews", json=payload, headers=_auth(token))


_SEAT: FakeSeat | None = None


def _seat_payload(seat: FakeSeat, prompt: str) -> dict[str, Any]:
    try:
        return seat.respond(prompt)
    except RouterTransportError as exc:
        return {"error": exc.kind}


def _answer(
    client: TestClient, job_id: str, item: dict[str, Any], token: str = ENGINEER_TOKEN
) -> httpx.Response:
    assert _SEAT is not None
    return client.post(
        f"/api/reviews/{job_id}/work/{item['work_id']}",
        json=_seat_payload(_SEAT, item["prompt"]),
        headers=_auth(token),
    )


def _wait(
    client: TestClient, job_id: str, token: str = ENGINEER_TOKEN, *, answer: bool = True
) -> dict[str, Any]:
    """Poll like the Kory Code client: run each pending prompt, post it back."""
    deadline = time.time() + 20
    while time.time() < deadline:
        body = client.get(f"/api/reviews/{job_id}", headers=_auth(token)).json()
        if body["state"] in {"succeeded", "failed", "interrupted"}:
            assert body["pending_work"] == []
            return body
        for item in body["pending_work"] if answer else []:
            resp = _answer(client, job_id, item, token)
            assert resp.status_code in {200, 409}, resp.text
        time.sleep(0.02)
    raise AssertionError(f"job {job_id} did not finish")


def _assert_no_side_effects(env: dict[str, Any]) -> None:
    assert env["github"].writes == []
    assert all(r.method == "GET" for r in env["github"].requests)
    db: AppDatabase = env["db"]
    assert db._sqlite_conn is not None
    assert db._sqlite_conn.execute("SELECT COUNT(*) FROM pr_review_progress").fetchone()[0] == 0


# ── submission, status, report ─────────────────────────────────────


def test_review_succeeds_without_touching_github(env):
    with _client() as client:
        resp = _submit(client)
        assert resp.status_code == 202, resp.text
        created = resp.json()
        assert created["state"] == "queued"
        assert created["requested_head_sha"] == HEAD
        assert created["findings"] is None
        assert created["status_url"] == f"https://testserver/api/reviews/{created['id']}"
        assert created["report_url"].endswith(f"/api/reviews/{created['id']}/report")

        done = _wait(client, created["id"])
        assert done["state"] == "succeeded", (done["error"], done["model_calls"])
        assert done["error"] is None
        assert done["reviewed_head_sha"] == HEAD
        assert done["base_sha"] == BASE
        assert done["merge_base_sha"] == MERGE_BASE
        assert [f["title"] for f in done["findings"]] == ["Division by zero"]
        finding = done["findings"][0]
        assert finding["severity"] == "blocker"
        assert finding["registry_ids"] == []
        assert done["models"] == {"requested": ["auto"], "actual": ["grok/grok-4.6"]}
        assert all(c["state"] == "ok" for c in done["model_calls"])
        skipped = {s["path"]: s["reason"] for s in done["coverage"]["skipped"]}
        assert skipped == {"assets/logo.png": "patch_unavailable"}
        assert done["coverage"]["reviewed_paths"] == ["app/handler.py"]

        report = client.get(done["report_url"].replace("https://testserver", ""), headers=_auth())
        assert report.status_code == 200
        assert "Division by zero" in report.text
        assert "Nothing was posted to GitHub." in report.text

    _assert_no_side_effects(env)
    assert env["relay_calls"] == []
    reads = env["github"].requests
    for r in reads:
        path = r.url.path
        if path.endswith(f"/contents/{RULE_PACK_PATH}"):
            assert "ref" not in r.url.params
        elif "/contents/" in path:
            assert r.url.params["ref"] == HEAD
        if "/git/trees/" in path:
            assert path.endswith(HEAD)
        if path.endswith("/commits"):
            assert r.url.params["sha"] == HEAD
        if "/compare/" in path:
            assert path.endswith(f"{BASE}...{HEAD}")


def test_local_snapshot_reviews_without_github(env):
    diff = "diff --git a/app/handler.py b/app/handler.py\n@@ -1 +1 @@\n-old\n+new\n"
    with _client() as client:
        resp = client.post(
            "/api/reviews",
            json={
                "repo": f"{OWNER}/{REPO}",
                "base_sha": BASE,
                "head_sha": HEAD,
                "diff": diff,
                "role": "gate",
            },
            headers=_auth(),
        )
        assert resp.status_code == 202, resp.text
        created = resp.json()
        assert created["pr_number"] == 0
        assert created["local"] is True
        assert created["role"] == "gate"
        assert "diff" not in created
        assert created["base_sha"] == BASE
        done = _wait(client, created["id"])
        assert done["state"] == "succeeded", done.get("error")
        assert done["reviewed_head_sha"] == HEAD
        assert done["merge_base_sha"] == BASE
        assert done["models"]["requested"] == ["auto"]
        report = client.get(f"/api/reviews/{created['id']}/report", headers=_auth())
        assert report.status_code == 200
        assert "local snapshot review" in report.text
        assert "Role: gate" in report.text
        assert "Nothing was posted to GitHub." in report.text
        assert diff not in report.text
    assert env["github"].requests == []
    assert env["github"].writes == []
    assert env["seat"].prompts
    assert all(prompt.startswith("[router: skill=review-pr]\n") for prompt in env["seat"].prompts)


def test_dashboard_model_pin_is_requested_as_auto(env):
    env["db"].set_setting("review_model", "grok/grok-4.7")
    env["db"].set_setting("indexing_model", "grok/grok-4.7")
    env["db"].set_setting("security_model", "grok/grok-4.7")
    with _client() as client:
        done = _wait(client, _submit(client).json()["id"])
    assert done["state"] == "succeeded", done.get("error")
    assert done["role"] == "opinion"
    assert done["local"] is False
    assert done["models"]["requested"] == ["auto"]
    assert all(prompt.startswith("[router: skill=review-pr]\n") for prompt in env["seat"].prompts)


def test_zero_findings_is_an_empty_list(env):
    env["seat"].findings = []
    with _client() as client:
        done = _wait(client, _submit(client).json()["id"])
    assert done["state"] == "succeeded"
    assert done["findings"] == []


def test_stale_head_is_rejected_before_any_model_call(env):
    env["github"].move_head(7, NEW_HEAD)
    with _client() as client:
        resp = _submit(client)
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "head_sha_mismatch"
    assert resp.json()["error"]["current_head_sha"] == NEW_HEAD
    assert env["seat"].prompts == []
    db = env["db"]
    assert db._sqlite_conn.execute("SELECT COUNT(*) FROM review_api_jobs").fetchone()[0] == 0


@pytest.mark.parametrize(
    "body",
    [
        {"repo": f"{OWNER}/{REPO}", "pr_number": 7, "head_sha": HEAD, "post": True},
        {"repo": f"{OWNER}/{REPO}", "pr_number": 7, "head_sha": HEAD[:12]},
        {"repo": f"{OWNER}/{REPO}", "pr_number": 7, "head_sha": HEAD.upper()},
        {"repo": f"{OWNER}/{REPO}", "pr_number": "7", "head_sha": HEAD},
        {"repo": f"{OWNER}/{REPO}", "pr_number": True, "head_sha": HEAD},
        {"repo": f"{OWNER}/{REPO}", "pr_number": 0, "head_sha": HEAD},
        {"repo": "not-a-repo", "pr_number": 7, "head_sha": HEAD},
        {"pr_number": 7, "head_sha": HEAD},
    ],
)
def test_invalid_bodies_are_rejected(env, body):
    with _client() as client:
        resp = client.post("/api/reviews", json=body, headers=_auth())
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "invalid_request"
    assert env["github"].requests == []


def test_authentication_and_repo_isolation(env):
    with _client() as client:
        assert _submit(client, token="wrong").status_code == 401
        assert client.post("/api/reviews", json={}).status_code == 401
        # A review token is not a dashboard credential.
        assert client.get("/api/repos", headers=_auth()).status_code == 401
        assert client.get("/api/admin/settings", headers=_auth()).status_code == 401

        denied = _submit(client, token=OTHER_TOKEN)
        assert denied.status_code == 403
        assert denied.json()["error"]["code"] == "repo_not_allowed"
        assert env["github"].requests == []

        job = _submit(client).json()
        _wait(client, job["id"])
        # Another principal cannot see the job, even one allowed on the repo.
        assert (
            client.get(f"/api/reviews/{job['id']}", headers=_auth(RELAY_TOKEN)).status_code == 404
        )
        assert (
            client.get(f"/api/reviews/{job['id']}", headers=_auth(OTHER_TOKEN)).status_code == 404
        )

        # Dashboard users can read any job and its report, but cannot submit.
        login = client.post("/api/auth/login", json={"username": "admin", "password": "pw"})
        assert login.status_code == 200
        assert client.get(f"/api/reviews/{job['id']}").json()["state"] == "succeeded"
        assert client.get(f"/api/reviews/{job['id']}/report").status_code == 200
        session_submit = client.post(
            "/api/reviews", json={"repo": f"{OWNER}/{REPO}", "pr_number": 7, "head_sha": HEAD}
        )
        assert session_submit.status_code == 403
        assert session_submit.json()["error"]["code"] == "token_required"


def test_bearer_tokens_require_https_off_loopback(env):
    with _client(base_url="http://kory-source.example.com") as client:
        assert _submit(client).status_code == 403
        forwarded = client.post(
            "/api/reviews",
            json={"repo": f"{OWNER}/{REPO}", "pr_number": 7, "head_sha": NEW_HEAD},
            headers={**_auth(), "X-Forwarded-Proto": "https"},
        )
        assert forwarded.status_code == 409  # authenticated; head check ran
    with _client(base_url="http://127.0.0.1:8765") as client:
        assert _submit(client).status_code == 202


def test_disabled_executor_returns_503_before_github(env, monkeypatch):
    monkeypatch.delenv("MIRA_REVIEW_API_ENABLED")
    with _client() as client:
        resp = _submit(client)
    assert resp.status_code == 503
    assert resp.json()["error"]["code"] == "review_execution_unavailable"
    assert env["github"].requests == []


def test_duplicate_submission_returns_the_active_job(env, monkeypatch):
    monkeypatch.setenv("MIRA_REVIEW_API_MAX_RUNNING", "1")
    started = asyncio.Event()

    with _client() as client:
        svc = review_service.current()
        assert svc is not None and svc.executor is not None
        release: asyncio.Future[None] | None = None

        async def blocked(job, reader_factory, set_stage):  # type: ignore[no-untyped-def]
            nonlocal release
            release = asyncio.get_running_loop().create_future()
            started.set()
            await release
            return JobOutcome(
                "succeeded",
                result={"summary": "", "findings": [], "key_issues": [], "coverage": {}},
            )

        svc.executor._runner = blocked
        first = _submit(client).json()
        second = _submit(client).json()
        assert second["id"] == first["id"]
        assert second["deduplicated"] is True
        deadline = time.time() + 5
        while release is None and time.time() < deadline:
            time.sleep(0.02)
        assert release is not None
        client.portal.call(lambda: release.set_result(None))  # type: ignore[union-attr]
        assert _wait(client, first["id"])["state"] == "succeeded"


# ── capture: forks, races, incomplete diffs ────────────────────────


def test_fork_head_is_compared_in_the_base_repo(env):
    env["github"].pulls[7]["head"]["repo"] = {"full_name": "contributor/widget"}
    with _client() as client:
        done = _wait(client, _submit(client).json()["id"])
    assert done["state"] == "succeeded"
    compares = [r.url.path for r in env["github"].requests if "/compare/" in r.url.path]
    assert compares == [f"/repos/{OWNER}/{REPO}/compare/{BASE}...{HEAD}"]


def test_incomplete_diff_fails_without_model_calls(env):
    env["github"].pulls[7]["changed_files"] = 500
    with _client() as client:
        done = _wait(client, _submit(client).json()["id"])
    assert done["state"] == "failed"
    assert done["error"]["code"] == "diff_incomplete"
    assert done["findings"] is None
    assert env["seat"].prompts == []


def _job_row(store: ReviewJobStore, head: str = HEAD, number: int = 7):
    job = store.create(
        principal="zane-laptop",
        owner=OWNER,
        repo=REPO,
        pr_number=number,
        head_sha=head,
        base_sha=BASE,
        max_queued=10,
    )
    assert job is not None
    return job


def _reader_factory(github: FakeGitHub):
    async def token() -> str:
        return "ghs"

    async def factory(owner: str, repo: str) -> SnapshotReader:
        return SnapshotReader(owner, repo, token, transport=github.transport())

    return factory


async def _run_answered(env: dict[str, Any], job: Any, set_stage: Any = None) -> JobOutcome:
    """Run one job in-process while a fake requester answers its work rows."""
    store = ReviewJobStore(env["db"])
    claimed = store.claim_next("w_test", lease_seconds=60, deadline_seconds=60, max_running=10)
    assert claimed is not None and claimed.id == job.id

    async def requester() -> None:
        while True:
            for work in store.pending_work(job.id):
                payload = _seat_payload(env["seat"], work.prompt)
                store.answer_work(
                    job.id,
                    work.id,
                    text=payload.get("text", ""),
                    actual_model=payload.get("actual_model", "unknown"),
                    error_code=payload.get("error", ""),
                )
            await asyncio.sleep(0.01)

    answering = asyncio.create_task(requester())
    try:
        return await run_job(
            claimed, _reader_factory(env["github"]), set_stage or (lambda *a, **k: None)
        )
    finally:
        answering.cancel()


def test_auto_review_store_waits_for_an_open_job_write(tmp_path):
    """Both stores write to one SQLite connection, so they must share its lock.

    At startup the executor's first job write can overlap the auto-review schema
    setup, whose ``BEGIN IMMEDIATE`` fails inside another open transaction.
    """
    db = AppDatabase(url=str(tmp_path / "app.db"), admin_password="pw")
    jobs = ReviewJobStore(db)
    lock = db._sqlite_lock
    first_attempt: list[bool] = []  # Did the opener get the lock at once?
    attempted = threading.Event()
    errors: list[BaseException] = []

    class ProbedLock:
        def __enter__(self) -> None:
            if threading.current_thread() is not opener:
                lock.acquire()
                return
            acquired = lock.acquire(blocking=False)
            first_attempt.append(acquired)
            attempted.set()
            if not acquired:
                lock.acquire()

        def __exit__(self, *exc: object) -> None:
            lock.release()

    def open_auto_review_store() -> None:
        try:
            AutoReviewStore(db)
        except BaseException as exc:
            errors.append(exc)

    opener = threading.Thread(target=open_auto_review_store, daemon=True)
    db._sqlite_lock = ProbedLock()  # type: ignore[assignment]
    try:
        with jobs._cursor() as cur:
            cur.execute("UPDATE review_api_jobs SET stage = 'done' WHERE state = 'interrupted'")
            assert cur.connection.in_transaction
            opener.start()
            assert attempted.wait(10), errors
            assert first_attempt[0] is False, "the open job write did not hold the shared lock"
        opener.join(10)
        assert not opener.is_alive()
        assert errors == []
    finally:
        if opener.ident is not None:
            opener.join(10)
        db.close()


async def test_head_moving_before_capture_fails_cleanly(env):
    store = ReviewJobStore(env["db"])
    job = _job_row(store)
    env["github"].move_head(7, NEW_HEAD)
    outcome = await run_job(job, _reader_factory(env["github"]), lambda *a, **k: None)
    assert outcome.state == "failed"
    assert outcome.error_code == "head_sha_mismatch"
    assert env["seat"].prompts == []


async def test_push_after_capture_does_not_change_the_review(env):
    store = ReviewJobStore(env["db"])
    job = _job_row(store)
    github, seat = env["github"], env["seat"]
    original = seat.respond

    def push_then_respond(prompt: str) -> dict[str, Any]:
        github.move_head(7, NEW_HEAD)
        github.compares[NEW_HEAD] = [
            {"filename": "app/other.py", "status": "added", "patch": "@@ -0,0 +1 @@\n+x = 1\n"}
        ]
        return original(prompt)

    seat.respond = push_then_respond  # type: ignore[method-assign]
    stages: list[tuple[str, dict]] = []
    outcome = await _run_answered(env, job, lambda stage, **f: stages.append((stage, f)))
    assert outcome.state == "succeeded"
    assert stages[0] == (
        "reviewing",
        {"reviewed_head_sha": HEAD, "base_sha": BASE, "merge_base_sha": MERGE_BASE},
    )
    assert outcome.result is not None
    assert outcome.result["coverage"]["reviewed_paths"] == ["app/handler.py"]
    for r in github.requests:
        if r.url.path.endswith(f"/contents/{RULE_PACK_PATH}"):
            assert "ref" not in r.url.params
        elif "/contents/" in r.url.path:
            assert r.url.params["ref"] == HEAD
        if "/git/trees/" in r.url.path:
            assert r.url.path.endswith(HEAD)
    assert github.writes == []


# ── seats: exhaustion, outage, swallowed optional failures ─────────


@pytest.mark.parametrize(
    ("states", "code"),
    [
        (["seat_exhausted", "seat_exhausted"], "seat_exhausted"),
        (["workstation_outage", "workstation_outage"], "workstation_outage"),
        (["model_mismatch"], "model_mismatch"),
        (["timeout"], "model_timeout"),
    ],
)
def test_seat_failures_are_distinct(env, states, code):
    env["seat"].fail_main = list(states)
    with _client() as client:
        done = _wait(client, _submit(client).json()["id"])
    assert done["state"] == "failed"
    assert done["error"]["code"] == code
    assert done["findings"] is None
    assert any(c["state"] != "ok" for c in done["model_calls"])
    _assert_no_side_effects(env)


def test_retry_within_budget_succeeds_and_reports_attempts(env):
    env["seat"].fail_main = ["seat_exhausted"]
    with _client() as client:
        done = _wait(client, _submit(client).json()["id"])
    assert done["state"] == "succeeded"
    assert max(c["attempts"] for c in done["model_calls"]) == 2


def test_swallowed_optional_pass_failure_still_fails_the_job(env):
    # The engine tolerates a failed security pass; the API must not.
    env["seat"].fail_security = "seat_exhausted"
    with _client() as client:
        done = _wait(client, _submit(client).json()["id"])
    assert done["state"] == "failed"
    assert done["error"]["code"] == "seat_exhausted"
    assert done["findings"] is None


async def test_non_seat_provider_is_refused(env, monkeypatch):
    monkeypatch.setattr(
        mira.config, "_global_defaults", {"llm": {"provider": "openrouter", "model": "x/y"}}
    )
    store = ReviewJobStore(env["db"])
    outcome = await run_job(_job_row(store), _reader_factory(env["github"]), lambda *a, **k: None)
    assert outcome.state == "failed"
    assert outcome.error_code == "seat_provider_unconfigured"
    assert env["seat"].prompts == []


def test_concurrent_jobs_keep_their_own_model_calls(env):
    env["github"].add_pull(8, title="Other PR", head=NEW_HEAD)
    with _client() as client:
        a = _submit(client).json()
        b = _submit(client, pr_number=8, head_sha=NEW_HEAD).json()
        done_a, done_b = _wait(client, a["id"]), _wait(client, b["id"])
    assert done_a["state"] == done_b["state"] == "succeeded"
    assert done_a["models"]["actual"] == ["grok/grok-4.6"]
    assert done_b["models"]["actual"] == ["claude/sonnet-5.5"]


async def test_custom_rules_hook_reaches_the_prompt(env, monkeypatch):
    async def registry_rules(snapshot: FrozenSnapshot) -> list[dict[str, str]]:
        assert snapshot.meta.head_sha == HEAD
        return [{"title": "Registry rule", "content": "Never divide by a literal zero."}]

    monkeypatch.setattr(review_runner, "custom_rules_providers", [registry_rules])
    store = ReviewJobStore(env["db"])
    outcome = await _run_answered(env, _job_row(store))
    assert outcome.state == "succeeded"
    assert any("Never divide by a literal zero." in p for p in env["seat"].prompts)


# ── requester work: protocol, auth, clocks ─────────────────────────


def _first_pending(
    client: TestClient, job_id: str, token: str = ENGINEER_TOKEN
) -> tuple[dict[str, Any], dict[str, Any]]:
    deadline = time.time() + 10
    while time.time() < deadline:
        body = client.get(f"/api/reviews/{job_id}", headers=_auth(token)).json()
        if body["pending_work"]:
            return body, body["pending_work"][0]
        assert body["state"] in {"queued", "running"}, body["error"]
        time.sleep(0.02)
    raise AssertionError("no work became pending")


def test_pending_work_shape_and_relay_never_dialed(env):
    with _client() as client:
        created = _submit(client).json()
        assert created["pending_work"] == []
        view, item = _first_pending(client, created["id"])
        assert (view["state"], view["stage"]) == ("running", "reviewing")
        assert set(item) == {"work_id", "prompt", "model", "timeout_seconds"}
        assert item["work_id"].startswith("wrk_") and len(item["work_id"]) == 36
        assert item["model"] == "auto"
        assert item["timeout_seconds"] == 900
        assert "Kory Source" in item["prompt"]
        report = client.get(f"/api/reviews/{created['id']}/report", headers=_auth())
        assert item["prompt"] not in report.text
        done = _wait(client, created["id"])
    assert done["state"] == "succeeded"
    assert done["models"]["actual"] == ["grok/grok-4.6"]
    assert env["relay_calls"] == []


def test_only_the_submitting_token_can_answer(env):
    with _client() as client:
        job_id = _submit(client).json()["id"]
        _, item = _first_pending(client, job_id)
        url = f"/api/reviews/{job_id}/work/{item['work_id']}"
        good = {"text": "x", "actual_model": "grok/grok-4.6"}

        other = client.post(url, json=good, headers=_auth(RELAY_TOKEN))
        assert other.status_code == 404
        assert other.json()["error"]["code"] == "review_not_found"
        assert client.post(url, json=good).status_code == 401
        assert client.post(url, json=good, headers=_auth("wrong")).status_code == 401
        still = client.get(f"/api/reviews/{job_id}", headers=_auth()).json()["pending_work"]
        assert item["work_id"] in {w["work_id"] for w in still}

        missing = client.post(f"/api/reviews/{job_id}/work/wrk_nope", json=good, headers=_auth())
        assert missing.status_code == 404
        assert missing.json()["error"]["code"] == "work_not_found"

        for bad in (
            {"text": "x", "actual_model": "m", "error": "timeout"},
            {"text": "   ", "actual_model": "m"},
            {"text": "x"},
            {"text": "x", "actual_model": "m" * 201},
            {"error": "on_fire"},
            {"text": "x", "actual_model": "m", "extra": 1},
        ):
            resp = client.post(url, json=bad, headers=_auth())
            assert resp.status_code == 422, bad
            assert resp.json()["error"]["code"] == "invalid_request"
        still = client.get(f"/api/reviews/{job_id}", headers=_auth()).json()["pending_work"]
        assert item["work_id"] in {w["work_id"] for w in still}

        login = client.post("/api/auth/login", json={"username": "admin", "password": "pw"})
        assert login.status_code == 200
        session = client.post(url, json=good)
        assert session.status_code == 403
        assert session.json()["error"]["code"] == "token_required"
        client.cookies.clear()

        first = _answer(client, job_id, item)
        assert first.status_code == 200
        assert first.json() == {"work_id": item["work_id"], "state": "answered"}
        again = _answer(client, job_id, item)
        assert again.status_code == 409
        assert again.json()["error"]["code"] == "work_not_pending"
        done = _wait(client, job_id)
        assert done["state"] == "succeeded"
        late = _answer(client, job_id, item)
        assert late.json()["error"]["code"] == "work_not_pending"


def test_bearer_reaches_the_work_route_only(env):
    with _client() as client:
        job_id = _submit(client).json()["id"]
        _, item = _first_pending(client, job_id)
        for path in (
            f"/api/reviews/{job_id}/work",
            f"/api/reviews/{job_id}/work/{item['work_id']}/x",
            f"/api/reviews/{job_id}/other/{item['work_id']}",
        ):
            assert client.post(path, json={}, headers=_auth()).status_code == 401, path
        _wait(client, job_id)


def test_unanswered_work_times_out_without_findings(env, monkeypatch):
    monkeypatch.setattr(
        mira.config,
        "_global_defaults",
        {
            "llm": {"provider": "kory", "model": "auto", "kory_timeout_seconds": 1},
            "review": {"self_critique": False},
        },
    )
    with _client() as client:
        job_id = _submit(client).json()["id"]
        _, item = _first_pending(client, job_id)
        assert item["timeout_seconds"] == 1
        done = _wait(client, job_id, answer=False)
        late = _answer(client, job_id, item)
    assert done["state"] == "failed"
    assert done["error"]["code"] == "model_timeout"
    assert done["findings"] is None
    assert any(c["state"] == "timeout" for c in done["model_calls"])
    assert late.status_code == 409
    rows = (
        env["db"]
        ._sqlite_conn.execute("SELECT state FROM review_api_work WHERE job_id = ?", (job_id,))
        .fetchall()
    )
    assert {r[0] for r in rows} <= {"failed", "answered", "expired"}


def test_configured_model_is_requested_as_auto(env, monkeypatch):
    """A deployment pin must not reject the router's fallback model."""
    monkeypatch.setattr(
        mira.config,
        "_global_defaults",
        {
            "llm": {"provider": "kory", "model": "grok/grok-4.6"},
            "review": {"self_critique": False},
        },
    )
    env["seat"].actual_model = "claude/sonnet-5.5"
    with _client() as client:
        done = _wait(client, _submit(client).json()["id"])
    assert done["state"] == "succeeded", done.get("error")
    assert done["models"]["requested"] == ["auto"]
    assert done["models"]["actual"] == ["claude/sonnet-5.5"]


def test_retry_opens_a_new_work_item(env):
    env["seat"].fail_main = ["workstation_outage"]
    with _client() as client:
        job_id = _submit(client).json()["id"]
        done = _wait(client, job_id)
    assert done["state"] == "succeeded"
    rows = (
        env["db"]
        ._sqlite_conn.execute(
            "SELECT state, error_code FROM review_api_work WHERE job_id = ?", (job_id,)
        )
        .fetchall()
    )
    assert ("failed", "workstation_outage") in rows
    assert sum(1 for r in rows if r[0] == "answered") >= 2


async def test_finishing_a_job_expires_its_pending_work(env):
    store = ReviewJobStore(env["db"])
    job = _job_row(store)
    claimed = store.claim_next("w1", lease_seconds=30, deadline_seconds=60, max_running=2)
    assert claimed is not None
    work_id = store.create_work(job.id, "p", "auto", 900)
    assert [w.id for w in store.pending_work(job.id)] == [work_id]
    assert store.finish(job.id, "w1", state="failed", error_code="deadline_exceeded")
    assert store.get_work(work_id).state == "expired"  # type: ignore[union-attr]
    assert store.pending_work(job.id) == []
    assert not store.answer_work(job.id, work_id, text="x", actual_model="m")


async def test_cancelled_waiter_expires_its_item_without_a_failure(env):
    store = ReviewJobStore(env["db"])
    job = _job_row(store)
    store.claim_next("w1", lease_seconds=30, deadline_seconds=60, max_running=2)
    transport = review_runner.requester_transport(store, job.id)
    task = asyncio.create_task(
        transport({"body": {"prompt": "p", "model": "auto", "timeout_seconds": 900}})
    )
    await asyncio.sleep(0.05)
    (work,) = store.pending_work(job.id)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert store.get_work(work.id).state == "expired"  # type: ignore[union-attr]


async def test_registry_judge_uses_the_job_requester(env, monkeypatch, tmp_path):
    from mira import registry
    from mira.exceptions import LLMError
    from mira.llm.kory import job_llm
    from mira.registry.conflicts import default_judge
    from mira.registry.db import RegistryDB
    from mira.registry.service import Registry

    monkeypatch.setattr(registry, "_registry", Registry(RegistryDB(path=str(tmp_path / "r.db"))))
    judge = default_judge()
    assert judge is not None
    new = {"id": "", "kind": "rule", "title": "New", "summary": "", "body": ""}
    old = {"id": "dec_1", "kind": "rule", "title": "Old", "summary": "", "body": ""}
    with pytest.raises(LLMError) as exc:
        await judge(new, old)
    assert exc.value.code == "seat_provider_unconfigured"
    assert env["relay_calls"] == []

    class Seat:
        async def complete(self, messages, json_mode=True):  # type: ignore[no-untyped-def]
            return json.dumps({"relation": "none", "new_clause": "", "existing_clause": ""})

    token = job_llm.set(Seat())
    try:
        assert (await judge(new, old))["relation"] == "none"
    finally:
        job_llm.reset(token)


@pytest.mark.parametrize(
    ("mode", "expected", "reason"),
    [
        ("server", "done", None),
        ("server_disabled", "failed", "no_model_available"),
        ("checks_disabled", "not_run", "disabled"),
        ("missing", "failed", "no_model_available"),
        ("error", "failed", "judge_error"),
        ("router_timeout", "failed", "timeout"),
        ("deadline", "failed", "timeout"),
        ("bad_answer", "failed", "unreadable_answer"),
        ("invented_clause", "failed", "unreadable_answer"),
        ("empty_clause", "failed", "unreadable_answer"),
        ("partial_word_clause", "failed", "unreadable_answer"),
        ("non_string_clause", "failed", "unreadable_answer"),
    ],
)
async def test_put_decision_conflict_check_outside_review_job(
    env, monkeypatch, mode, expected, reason
):
    from mira.registry import Actor
    from mira.registry.conflicts import SEAT_JUDGE_TIMEOUT_SECONDS, default_judge
    from mira.registry.db import RegistryDB
    from mira.registry.mcp import handle_message
    from mira.registry.service import Registry

    prompts = []
    private_words = "Keep the temporary lantern collection on the top shelf"
    invalid_clauses = {
        "invented_clause": "Keep items outdoors",
        "empty_clause": "  ",
        "partial_word_clause": "pper",
        "non_string_clause": ["Use the upper shelf"],
    }
    if mode == "deadline":
        monkeypatch.setattr("mira.registry.service.RECHECK_JUDGE_TIMEOUT_SECONDS", 0.05)
    # A reachable seat is judged by the background recheck, never by the write.
    deferred = mode not in {"server_disabled", "checks_disabled"}

    class LocalSeat:
        async def complete(self, body, timeout):
            prompts.append(body["prompt"])
            assert 0 < body["timeout_seconds"] <= SEAT_JUDGE_TIMEOUT_SECONDS
            assert timeout == body["timeout_seconds"]
            if mode == "deadline":
                await asyncio.Event().wait()
            if mode == "router_timeout":
                return 504, {"state": "timeout"}
            if mode == "error":
                return 503, {"state": "workstation_outage"}
            return 200, {
                "text": json.dumps(
                    {
                        "relation": "unknown" if mode == "bad_answer" else "reverses",
                        "new_clause": "Use the lower shelf",
                        "existing_clause": invalid_clauses.get(mode, "Use the upper shelf"),
                        "screening": PROHIBITION,
                    }
                ),
                "actual_model": "example/model",
            }

    def seat_factory():
        assert mode not in {"server_disabled", "checks_disabled"}
        return None if mode == "missing" else LocalSeat()

    work_store = ReviewJobStore(env["db"])
    service = review_service.ReviewService(
        _settings(
            server_execution=mode != "server_disabled",
            registry_server_conflict_checks=mode != "checks_disabled",
        ),
        work_store,
        None,
        None,
        seat_factory,
    )
    monkeypatch.setattr(review_service, "_service", service)
    registry = Registry(RegistryDB(path=str(env["tmp"] / "registry.db")), judge=default_judge())
    base = {"repo": "example/widget", "session": "example-session", "branch": "feature"}
    old = await registry.put_object(
        {
            **base,
            "scope": "org",
            "title": private_words,
            "plain_title": "Use the upper shelf",
            "plain_summary": "Store the items above eye level.",
        },
        Actor("human", "person@example.com"),
    )
    assert old["conflict_check"] == "done"
    owner = Actor("human", "person@example.com")
    protected = registry._blank("decision", owner)
    protected.update(
        title="Protected corpus decision",
        repo=base["repo"],
        authority_tier="explicit_human",
        wording_source="bot_steering",
    )
    registry._write(protected, insert=True)
    registry.link_anchor(protected["id"], {"path": "src/widget.py"}, owner)
    protected.update(source_system="linear", corpus_id="example-corpus")
    registry._write(protected)

    monkeypatch.setattr("mira.registry._registry", registry)
    response = await handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "put_decision",
                "arguments": {
                    **base,
                    "title": "Use the lower shelf",
                    "anchors": [{"path": "src/widget.py"}],
                },
            },
        },
        Actor("agent", "example-agent"),
    )

    assert not response["result"]["isError"]
    result = response["result"]["structuredContent"]
    record_id = result["object"]["id"]
    candidates, _ = registry.conflict_candidates(registry.get(record_id))
    assert protected["id"] in {candidate["id"] for candidate in candidates}
    assert result["conflicts"] == []
    if deferred:
        assert result["conflict_check"] == "pending"
        assert result["conflict_check_reason"] == "queued"
        assert result["judgments"] == []
        assert prompts == []
        await registry.recheck_conflicts()
    else:
        assert result["conflict_check_reason"] == reason
    stored = registry.detail(record_id)
    assert stored["conflict_check"] == expected
    assert registry.conflict_check_reason(record_id) == (reason or "")
    assert env["relay_calls"] == []
    if mode in {"server", "error", "router_timeout", "deadline", "bad_answer"} or (
        mode in invalid_clauses
    ):
        (prompt,) = prompts
        assert "Use the upper shelf" in prompt
        assert private_words not in prompt
        assert protected["id"] not in prompt
    else:
        assert prompts == []
    links = registry.relationships(record_id, direction="out", type="conflicts_with")
    if mode == "server":
        # A later read shows the recheck's verdict on the decision.
        (link,) = links
        assert link["target_id"] == old["object"]["id"]
        assert link["relation"] == "reverses"
        (conflict,) = stored["conflicts"]
        assert conflict["target_id"] == old["object"]["id"]
        assert private_words not in json.dumps(stored["conflicts"])
    else:
        assert links == []


@pytest.mark.parametrize("slow_step", ["judge", "candidate_lookup"])
async def test_put_decision_bounds_the_whole_conflict_check(env, monkeypatch, slow_step):
    from mira.registry import Actor
    from mira.registry.db import RegistryDB
    from mira.registry.mcp import handle_message
    from mira.registry.service import Registry

    registry = Registry(RegistryDB(path=str(env["tmp"] / "registry.db")))
    monkeypatch.setattr("mira.registry._registry", registry)
    monkeypatch.setattr("mira.registry.service._WRITE_CHECK_SECONDS", 0.5)
    monkeypatch.setattr("mira.registry.service._WRITE_CHECK_SAVE_SECONDS", 0.1)
    monkeypatch.setattr("mira.registry.service.WRITE_JUDGE_TIMEOUT_SECONDS", 1.0)
    fields = {"repo": "example/widget", "session": "example", "branch": "feature"}
    owner = Actor("human", "person@example.com")
    for title in ("Upper shelf", "Middle shelf", "Bottom shelf"):
        await registry.put_object({**fields, "title": title, "scope": "org"}, owner)

    calls = []

    async def judge(new, existing):
        calls.append(existing["id"])
        if len(calls) > 1:
            await asyncio.Event().wait()
        return {
            "relation": "reverses",
            "screening": LARGE,
            "new_clause": "Use the lower shelf",
            "existing_clause": "Use the upper shelf",
        }

    registry.judge = judge
    if slow_step == "candidate_lookup":
        candidates = Registry._lexical_conflict_candidates

        def slow_candidates(*args):
            time.sleep(0.8)
            return candidates(*args)

        monkeypatch.setattr(Registry, "_lexical_conflict_candidates", slow_candidates)

    started = time.monotonic()
    reply = await asyncio.wait_for(
        handle_message(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "put_decision",
                    "arguments": {**fields, "title": "Use the lower shelf"},
                },
            },
            Actor("agent", "example-agent"),
        ),
        timeout=0.65,
    )
    assert time.monotonic() - started < 0.65
    assert not reply["result"]["isError"]
    result = reply["result"]["structuredContent"]
    record_id = result["object"]["id"]
    # What the write could not judge in time waits for the background recheck.
    assert result["conflict_check"] == registry.get(record_id)["conflict_check"] == "pending"
    assert result["conflict_check_reason"] == "queued"
    links = registry.relationships(record_id, direction="out", type="conflicts_with")
    if slow_step == "judge":
        assert len(calls) == 2
        assert [entry["existing_id"] for entry in result["judgments"]] == calls[:1]
        assert [link["target_id"] for link in links] == calls[:1]
    else:
        assert calls == links == result["judgments"] == []


async def test_write_conflict_judges_share_process_capacity(env, caplog):
    from mira.registry import Actor
    from mira.registry.db import RegistryDB
    from mira.registry.service import Registry

    caplog.set_level("INFO", logger="mira.registry.service")
    base = {"repo": "example/widget", "session": "example-session", "branch": "feature"}
    person = Actor("human", "person@example.com")
    actor = Actor("agent", "example-agent")
    both_running = asyncio.Event()
    release = asyncio.Event()
    active = 0

    async def judge(new, existing):
        nonlocal active
        active += 1
        assert active <= 2
        if active == 2:
            both_running.set()
        try:
            await release.wait()
            return {"relation": "none", "new_clause": "", "existing_clause": ""}
        finally:
            active -= 1

    registries = []
    for index in range(3):
        db = RegistryDB(path=str(env["tmp"] / f"registry-{index}.db"))
        registry = Registry(db, judge=None)
        for item in range(8):
            await registry.put_object(
                {**base, "scope": "org", "title": f"Use shelf {item}"},
                person,
            )
        registry.judge = judge
        registries.append(registry)

    caplog.clear()
    fields = {**base, "title": "Use the shelf"}
    running = [
        asyncio.create_task(registry.put_object(fields, actor)) for registry in registries[:2]
    ]
    try:
        await asyncio.wait_for(both_running.wait(), timeout=2)
        skipped = await asyncio.wait_for(registries[2].put_object(fields, actor), timeout=1)
        assert skipped["conflict_check"] == skipped["object"]["conflict_check"] == "not_run"
        assert skipped["conflict_check_reason"] == "capacity_exhausted"
        assert skipped["judgments"] == []
        skipped_record = skipped["object"]["id"]
        registries[2].observe_merge(base["repo"], merge_sha="d" * 40, session_ids=[base["session"]])
        after = registries[2].get(skipped_record)
        assert after["conflict_check"] == "not_run"
        assert after["realization"] == "merged"
    finally:
        release.set()
        results = await asyncio.gather(*running)

    for result in results:
        assert result["conflict_check"] == "done"
        assert "conflict_check_reason" not in result
        assert len(result["judgments"]) == 8
    assert caplog.text.count("count=1 outcome=ok duration_s=") == 16
    assert "count=0 outcome=capacity_exhausted duration_s=0" in caplog.text


async def test_write_preserves_partial_status_after_losing_judge_capacity(env, monkeypatch):
    from unittest.mock import Mock

    from mira.registry import Actor
    from mira.registry.db import RegistryDB
    from mira.registry.service import Registry

    reg = Registry(RegistryDB(path=str(env["tmp"] / "registry.db")))
    fields = {"repo": "example/widget", "session": "example", "branch": "feature"}
    owner = Actor("human", "person@example.com")
    for title in ("Upper shelf", "Middle shelf"):
        await reg.put_object({**fields, "title": title, "scope": "org"}, owner)

    async def judge(new, existing):
        return {"relation": "none", "new_clause": "", "existing_clause": ""}

    slots = Mock()
    slots.acquire.side_effect = [True, False]
    monkeypatch.setattr("mira.registry.service._write_judge_slots", slots)
    reg.judge = judge
    result = await reg.put_object(
        {**fields, "title": "Lower shelf"}, Actor("agent", "example-agent")
    )
    slots.release.assert_called_once()
    assert result["conflict_check"] == "partial"
    assert result["conflict_check_reason"] == "capacity_exhausted"
    assert len(result["judgments"]) == 1
    assert result["conflicts"] == []
    reg.observe_merge(fields["repo"], merge_sha="d" * 40, session_ids=[fields["session"]])
    row = reg.get(result["object"]["id"])
    assert row["conflict_check"] == "partial"
    assert row["realization"] == "merged_with_conflict"


async def test_decision_write_waiting_for_search_snapshot_keeps_event_loop_responsive(env):
    import threading

    from mira.registry import Actor
    from mira.registry.db import RegistryDB
    from mira.registry.service import Registry

    reg = Registry(RegistryDB(path=str(env["tmp"] / "registry.db")))
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    release = threading.Event()
    snapshot_ended = threading.Event()

    def hold_search_snapshot():
        with reg.db.transaction(snapshot=True):
            loop.call_soon_threadsafe(started.set)
            # Bound the wait so a regression cannot deadlock the test.
            release.wait(timeout=2)
        snapshot_ended.set()

    search = asyncio.create_task(asyncio.to_thread(hold_search_snapshot))
    write = None
    try:
        await asyncio.wait_for(started.wait(), timeout=1)
        write = asyncio.create_task(
            reg.put_object(
                {
                    "repo": "example/widget",
                    "session": "example-session",
                    "branch": "feature",
                    "title": "Use the lower shelf",
                },
                Actor("agent", "example-agent"),
            )
        )
        await asyncio.sleep(0)
        assert not snapshot_ended.is_set()
        assert not write.done()
    finally:
        release.set()
        await search
        if write is not None:
            result = await write

    assert result["conflict_check"] == "done"


@pytest.mark.parametrize("release_early", [True, False])
async def test_search_slot_wait_keeps_health_and_writes_available(env, monkeypatch, release_early):
    import threading

    import jwt

    from mira.platforms.server import create_app
    from mira.registry import Actor, mcp
    from mira.registry.db import RegistryDB
    from mira.registry.service import Registry

    registry = Registry(RegistryDB(path=str(env["tmp"] / "registry.db")))
    monkeypatch.setattr("mira.registry._registry", registry)
    # A pause of the whole process, such as garbage collection, can take a second
    # in a full run. No limit here may expire during one. Only the refusal case
    # shortens the slot wait: it needs the wait to end while the other searches run.
    monkeypatch.setattr(mcp, "SEARCH_SECONDS", 10 if release_early else 4)
    if not release_early:
        monkeypatch.setattr(mcp, "_SEARCH_SLOT_WAIT_SECONDS", 0.2)
    secret = "test-secret-of-adequate-length-123"
    monkeypatch.setenv("REGISTRY_JWT_SECRET", secret)
    token = jwt.encode(
        {"kind": "agent", "sub": "agent", "model": "example", "exp": time.time() + 60},
        secret,
        algorithm="HS256",
    )
    fields = {"repo": "example/widget", "session": "example", "branch": "feature"}
    await registry.put_object({**fields, "title": "Upper shelf"}, Actor("agent", "setup"))

    loop = asyncio.get_running_loop()
    all_searching = asyncio.Event()
    release = threading.Event()
    readers = []
    lock = threading.Lock()
    # A fresh registry ranks from the word index.
    rank = Registry._indexed_ranked_ids

    def slow_rank(reader, *args):
        assert reader.db is not registry.db
        assert reader.db.read_only
        assert reader.db.in_transaction
        with lock:
            readers.append(reader.db)
            if len(readers) == mcp._SEARCH_CONCURRENCY:
                loop.call_soon_threadsafe(all_searching.set)
        release.wait(timeout=30)
        return rank(reader, *args)

    monkeypatch.setattr(Registry, "_indexed_ranked_ids", slow_rank)
    app = create_app(app_auth=None, webhook_secret="", bot_name="example")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://testserver"
    ) as client:

        async def call(name, args):
            response = await client.post(
                "/mcp",
                headers={"Authorization": f"Bearer {token}"},
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": name, "arguments": args},
                },
            )
            assert response.status_code == 200
            return response.json()["result"]

        async def search():
            return await call("search_decisions", {"query": "shelf"})

        searches = [asyncio.create_task(search()) for _ in range(mcp._SEARCH_CONCURRENCY)]
        extra = None
        try:
            await asyncio.wait_for(all_searching.wait(), timeout=5)
            started = time.monotonic()
            extra = asyncio.create_task(search())
            await asyncio.sleep(0.05)
            assert not extra.done()
            if release_early:
                release.set()
                assert not (await asyncio.wait_for(extra, timeout=10))["isError"]
                assert all(not result["isError"] for result in await asyncio.gather(*searches))
                return

            refused = await asyncio.wait_for(extra, timeout=3)
            assert time.monotonic() - started >= 0.19
            assert all(not task.done() for task in searches)
            assert refused["isError"] is True and "busy" in refused["content"][0]["text"]
            health, write = await asyncio.wait_for(
                asyncio.gather(
                    client.get("/health"),
                    call("put_decision", {**fields, "title": "Lower shelf"}),
                ),
                timeout=3,
            )
            assert health.status_code == 200
            assert write["isError"] is False
            assert all(not task.done() for task in searches)
            for timed_out in await asyncio.wait_for(asyncio.gather(*searches), timeout=10):
                assert timed_out["isError"] is True
                assert "timed out" in timed_out["content"][0]["text"]
            # Timed-out threads cannot be replaced until they release their readers.
            refused = await asyncio.wait_for(search(), timeout=5)
            assert refused["isError"] is True and "busy" in refused["content"][0]["text"]
        finally:
            release.set()
            await asyncio.gather(*searches, *([extra] if extra else []), return_exceptions=True)
        async with asyncio.timeout(10):
            while True:
                response = await search()
                if not response["isError"] or "busy" not in response["content"][0]["text"]:
                    break
                await asyncio.sleep(0.01)
        assert response["isError"] is False
        assert "Lower shelf" in response["content"][0]["text"]


async def test_standalone_decision_uses_review_worker_with_default_model_config(
    env, monkeypatch, caplog
):
    from types import SimpleNamespace

    from mira.auto_review import runner as auto_runner
    from mira.auto_review.store import AutoReviewStore
    from mira.auto_review.worker import _process_item
    from mira.legacy_names import is_kory_provider
    from mira.platforms.server import create_app
    from mira.registry import Actor, get_registry

    def unexpected_provider(config):
        raise AssertionError(f"Generic provider {config.provider} selected for a worker check")

    monkeypatch.setattr(mira.config, "_global_defaults", {})
    monkeypatch.setattr("mira.llm.create_llm", unexpected_provider)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.setenv("KORY_SOURCE_AUTO_REVIEW", "1")
    monkeypatch.setenv("KORY_SOURCE_AUTO_REVIEW_TOKEN", "test-review-worker-token")
    monkeypatch.setenv("MIRA_REGISTRY_WORKER_CONFLICT_CHECKS", "1")
    monkeypatch.delenv("MIRA_REVIEW_API_SERVER_EXECUTION", raising=False)
    monkeypatch.delenv("MIRA_REGISTRY_SERVER_CONFLICT_CHECKS", raising=False)
    monkeypatch.setattr("mira.registry._registry", None)
    monkeypatch.setattr(auto_runner, "WORK_POLL_SECONDS", 0.01)
    assert not is_kory_provider(mira.config.load_config().llm.provider)
    store = AutoReviewStore(env["db"])
    monkeypatch.setattr(auto_runner, "_executor", SimpleNamespace(store=store))
    reg = get_registry()
    assert reg is not None
    base = {"repo": "example/widget", "session": "session-1", "branch": "feature"}
    private_words = "Leave the cobalt-lantern collection on the top shelf indefinitely"
    old = await reg.put_object(
        {
            **base,
            "scope": "org",
            "title": private_words,
            "plain_title": "Use the upper shelf",
            "plain_summary": "Store the lanterns above eye level.",
        },
        Actor("human", "person@example.com"),
    )
    app = create_app(app_auth=None, webhook_secret="", bot_name="example")
    headers = {
        "Authorization": "Bearer test-review-worker-token",
        "X-Kory-Source-Worker": "example-worker",
    }

    async def complete(body, timeout):
        assert body["model"] == "auto"
        assert body["prompt"].startswith("[router: skill=review-pr]")
        assert "Use the upper shelf" in body["prompt"]
        assert private_words not in body["prompt"]
        return 200, {
            "actual_model": "example/model",
            "text": json.dumps(
                {
                    "relation": "reverses",
                    "new_clause": "Use the lower shelf",
                    "existing_clause": "Use the upper shelf",
                    "screening": PROHIBITION,
                }
            ),
        }

    started = time.monotonic()
    result = await reg.put_object(
        {**base, "title": "Use the lower shelf"}, Actor("agent", "example-agent")
    )
    # The write never waits on the worker: the recheck judges it.
    assert time.monotonic() - started < 2
    assert result["conflict_check"] == "pending"
    assert result["conflict_check_reason"] == "queued"
    assert store.work_for_request("") == []
    record_id = result["object"]["id"]
    recheck = asyncio.create_task(reg.recheck_conflicts())
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://testserver"
        ) as client:
            async with asyncio.timeout(3):
                while not recheck.done():
                    response = await client.post("/api/auto-review/work", json={}, headers=headers)
                    if response.status_code == 204:
                        await asyncio.sleep(0.01)
                        continue
                    assert response.status_code == 200, response.text
                    item = response.json()
                    await _process_item(
                        client, "https://testserver", complete, item, "example-worker"
                    )
                    break
            counts = await recheck
            assert counts["finished"] == 1
            assert response.status_code == 200
            assert store.get_work(item["work_id"]) is None
    finally:
        if not recheck.done():
            recheck.cancel()
            await asyncio.gather(recheck, return_exceptions=True)
    assert env["relay_calls"] == []
    stored = reg.detail(record_id)
    assert stored["conflict_check"] == "done"
    (conflict,) = stored["conflicts"]
    assert conflict["target_id"] == old["object"]["id"]
    assert conflict["relation"] == "reverses"
    assert "Registry conflict judge failed" not in caplog.text


async def test_cancelled_standalone_seat_call_keeps_a_late_queue_insert():
    """A call inserted after its caller left stays open for a late answer (HAI-15659)."""
    import threading

    from mira.auto_review.runner import seat_transport

    loop = asyncio.get_running_loop()
    inserting = asyncio.Event()
    inserted = asyncio.Event()
    release = threading.Event()
    expired: list[str] = []

    class SlowQueue:
        def take_late_answer(self, prompt, model):
            return None

        def create_work(self, request_id, **kwargs):
            assert request_id == ""
            loop.call_soon_threadsafe(inserting.set)
            assert release.wait(2)
            loop.call_soon_threadsafe(inserted.set)
            return "example-work"

        def expire_work(self, item_id):
            expired.append(item_id)

    call = asyncio.create_task(seat_transport(SlowQueue())({"body": {"prompt": "example"}}))
    try:
        await asyncio.wait_for(inserting.wait(), timeout=0.5)
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(call, timeout=0.5)
    finally:
        release.set()
        await asyncio.gather(call, return_exceptions=True)
    await asyncio.wait_for(inserted.wait(), timeout=0.5)
    await asyncio.sleep(0.05)
    assert expired == []


async def test_webhook_review_fails_before_any_github_write(env, monkeypatch):
    from mira.core.review_status import tracker
    from mira.exceptions import LLMError
    from mira.platforms import handlers

    entered: list[str] = []

    async def review_pr(self, pr_url):  # type: ignore[no-untyped-def]
        entered.append(pr_url)

    monkeypatch.setattr(handlers.ReviewEngine, "review_pr", review_pr)

    class NoWrites:
        def __getattr__(self, name: str) -> Any:
            raise AssertionError(f"provider.{name} was used")

    with pytest.raises(LLMError) as exc:
        await handlers.run_pr_review(
            NoWrites(), OWNER, REPO, 7, "https://github.com/hickoryai/widget/pull/7", False, "kory"
        )
    assert exc.value.code == "seat_provider_unconfigured"
    assert entered == []
    assert tracker.try_start(f"{OWNER}/{REPO}", 7, "", "u")  # the slot was released
    tracker.complete(f"{OWNER}/{REPO}", 7)


# ── read-only provider ─────────────────────────────────────────────


async def test_snapshot_provider_refuses_every_write(env):
    meta = PullMeta(OWNER, REPO, 7, "t", "d", "open", HEAD, "f", "", BASE, "main", "u", "dev", 1)
    snap = FrozenSnapshot(meta, MERGE_BASE, "", [])
    reader = SnapshotReader(OWNER, REPO, lambda: None, transport=env["github"].transport())  # type: ignore[arg-type]
    provider = ReadOnlySnapshotProvider(reader, snap)
    info = snap.pr_info()
    calls = [
        provider.post_review(info, ReviewResult()),
        provider.post_comment(info, "x"),
        provider.find_bot_comment(info, "m"),
        provider.update_comment(info, 1, "x"),
        provider.resolve_outdated_review_threads(info),
        provider.resolve_threads(info, ["t"]),
        provider.update_pr_description(info, "x"),
        provider.add_label(info, "l"),
        provider.remove_label(info, "l"),
        provider.reply_to_review_comment(info, 1, "x"),
    ]
    for call in calls:
        with pytest.raises(ReadOnlyViolation):
            await call
    assert len(provider.write_attempts) == len(calls)
    assert env["github"].requests == []
    assert isinstance(info, PRInfo) and info.head_branch == HEAD


# ── store and executor lifecycle ───────────────────────────────────


def _settings(**overrides: Any) -> ReviewApiSettings:
    base: dict[str, Any] = {
        "enabled": True,
        "max_running": 2,
        "max_queued": 10,
        "deadline_seconds": 60,
        "lease_seconds": 30,
        "poll_seconds": 0.05,
        "public_url": "",
    }
    base.update(overrides)
    return ReviewApiSettings(**base)  # type: ignore[arg-type]


def test_store_claims_within_cap_and_never_requeues(env):
    store = ReviewJobStore(env["db"])
    jobs = [_job_row(store, number=n) for n in (1, 2, 3)]
    first = store.claim_next("w1", lease_seconds=30, deadline_seconds=60, max_running=2)
    second = store.claim_next("w2", lease_seconds=30, deadline_seconds=60, max_running=2)
    assert {first.id, second.id} == {jobs[0].id, jobs[1].id}  # type: ignore[union-attr]
    assert store.claim_next("w1", lease_seconds=30, deadline_seconds=60, max_running=2) is None
    assert store.running_count() == 2

    assert store.finish(first.id, "w2", state="succeeded", result={}) is False  # type: ignore[union-attr]
    assert store.heartbeat(first.id, "w1", 30)  # type: ignore[union-attr]

    assert store.interrupt_expired(now=time.time() + 3600) == 2
    interrupted = store.get(first.id)  # type: ignore[union-attr]
    assert interrupted is not None
    assert interrupted.state == "interrupted"
    assert interrupted.error_code == "executor_interrupted"
    # Interrupted jobs are terminal: the next claim takes the queued job only.
    third = store.claim_next("w1", lease_seconds=30, deadline_seconds=60, max_running=2)
    assert third is not None and third.id == jobs[2].id
    assert store.claim_next("w1", lease_seconds=30, deadline_seconds=60, max_running=2) is None


def test_store_queue_limit(env):
    store = ReviewJobStore(env["db"])
    assert store.create(
        principal="p",
        owner=OWNER,
        repo=REPO,
        pr_number=1,
        head_sha=HEAD,
        base_sha=BASE,
        max_queued=1,
    )
    assert (
        store.create(
            principal="p",
            owner=OWNER,
            repo=REPO,
            pr_number=2,
            head_sha=HEAD,
            base_sha=BASE,
            max_queued=1,
        )
        is None
    )


def test_schema_upgrade_on_existing_database_is_additive(tmp_path, monkeypatch):
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    path = tmp_path / "old.db"
    old = AppDatabase(url=str(path), admin_password="pw")
    old.register_repo(OWNER, REPO, installation_id=42)
    old._sqlite_conn.close()  # type: ignore[union-attr]

    upgraded = AppDatabase(url=str(path), admin_password="pw")
    ReviewJobStore(upgraded)
    ReviewJobStore(upgraded)  # idempotent
    record = upgraded.get_repo(OWNER, REPO)
    assert record is not None and record.installation_id == 42
    conn = sqlite3.connect(path)
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"review_api_jobs", "repos", "users", "pr_review_progress"} <= tables


async def test_executor_deadline_marks_job_failed(env):
    store = ReviewJobStore(env["db"])
    job = _job_row(store)

    async def slow(job, reader_factory, set_stage):  # type: ignore[no-untyped-def]
        await asyncio.sleep(30)

    executor = ReviewExecutor(
        store, _settings(deadline_seconds=1), _reader_factory(env["github"]), runner=slow
    )
    await executor.start()
    await asyncio.sleep(0.2)
    await executor.drain()
    # stop() must return without waiting out the runner. On 3.11 a stuck
    # poll task used to block here until the suite was killed.
    await asyncio.wait_for(executor.stop(), timeout=2)
    final = store.get(job.id)
    assert final is not None
    assert (final.state, final.error_code) == ("failed", "deadline_exceeded")


async def test_executor_shutdown_interrupts_running_jobs(env):
    store = ReviewJobStore(env["db"])
    job = _job_row(store)
    started = asyncio.Event()

    async def forever(job, reader_factory, set_stage):  # type: ignore[no-untyped-def]
        started.set()
        await asyncio.sleep(3600)

    executor = ReviewExecutor(store, _settings(), _reader_factory(env["github"]), runner=forever)
    await executor.start()
    await asyncio.wait_for(started.wait(), timeout=5)
    await asyncio.wait_for(executor.stop(), timeout=2)
    final = store.get(job.id)
    assert final is not None
    assert (final.state, final.error_code) == ("interrupted", "executor_shutdown")


async def test_restart_interrupts_orphaned_jobs_without_rerunning(env):
    store = ReviewJobStore(env["db"])
    job = _job_row(store)
    claimed = store.claim_next(
        "dead-worker", lease_seconds=0.01, deadline_seconds=60, max_running=2
    )
    assert claimed is not None
    await asyncio.sleep(0.05)
    ran: list[str] = []

    async def runner(job, reader_factory, set_stage):  # type: ignore[no-untyped-def]
        ran.append(job.id)
        return JobOutcome("succeeded", result={})

    executor = ReviewExecutor(store, _settings(), _reader_factory(env["github"]), runner=runner)
    await executor.start()
    await asyncio.sleep(0.2)
    await executor.stop()
    final = store.get(job.id)
    assert final is not None
    assert (final.state, final.error_code) == ("interrupted", "executor_interrupted")
    assert ran == []


async def test_crashed_runner_is_reported_as_internal_error(env):
    store = ReviewJobStore(env["db"])
    job = _job_row(store)

    async def boom(job, reader_factory, set_stage):  # type: ignore[no-untyped-def]
        raise RuntimeError("bug")

    executor = ReviewExecutor(store, _settings(), _reader_factory(env["github"]), runner=boom)
    await executor.start()
    await asyncio.sleep(0.2)
    await executor.drain()
    await executor.stop()
    final = store.get(job.id)
    assert final is not None
    assert (final.state, final.error_code, final.result_json) == ("failed", "internal_error", "")


# ── uncited-decision advisories (HAI-12775) ────────────────────────


ADVISORY_BODY = (
    "Adds a division.\n\n"
    "## Decisions I made\n"
    "- Divide before returning\n"
    "- Keep the handler sync (reg_0123456789ab)\n"
)


def _advisories(done: dict[str, Any]) -> list[dict[str, Any]]:
    return [f for f in done["findings"] if f["source_pass"] == "registry_uncited_decision"]


def test_uncited_decision_is_an_advisory_finding(env):
    env["seat"].findings = []
    env["github"].pulls[7]["body"] = ADVISORY_BODY
    with _client() as client:
        done = _wait(client, _submit(client).json()["id"])
        assert done["state"] == "succeeded", done["error"]
        [finding] = done["findings"]
        assert finding == {
            "id": "f1",
            "path": "",
            "line": 1,
            "end_line": None,
            "severity": "suggestion",
            "category": "registry",
            "title": "Decision lacks a registry citation",
            "body": finding["body"],
            "confidence": finding["confidence"],
            "suggestion": None,
            "source_pass": "registry_uncited_decision",
            "registry_ids": [],
            "decision_required": False,
            "disposition": None,
            "decision_key": None,
            "decision_ref": None,
            "decision_id": None,
        }
        assert finding["body"].startswith("The pull request body, line 4, ")
        assert '"Divide before returning"' in finding["body"]
        assert "handler sync" not in finding["body"]
        report = client.get(done["report_url"].replace("https://testserver", ""), headers=_auth())
        assert "<i>pull request</i>" in report.text
        assert "<code>:1</code>" not in report.text
    _assert_no_side_effects(env)


def test_advisories_survive_a_diff_with_no_reviewable_file(env):
    github = env["github"]
    github.pulls[7]["body"] = ADVISORY_BODY
    github.pulls[7]["changed_files"] = 1
    github.compares[HEAD] = [{"filename": "assets/logo.png", "status": "added"}]
    with _client() as client:
        done = _wait(client, _submit(client).json()["id"])
    assert done["state"] == "succeeded", done["error"]
    assert [f["source_pass"] for f in done["findings"]] == ["registry_uncited_decision"]
    assert done["coverage"]["reviewed_files"] == 0
    _assert_no_side_effects(env)


def test_advisory_sits_beside_a_contradiction_blocker(env, monkeypatch):
    from mira.registry import set_registry
    from mira.registry.db import RegistryDB
    from mira.registry.service import Registry

    registry = Registry(RegistryDB(path=str(env["tmp"] / "registry.db")))

    async def contradiction(**_kwargs: Any) -> dict[str, Any]:
        return {
            "status": "ran",
            "hits": [
                {
                    "relation": "narrows",
                    "approved_id": "reg_aaaaaaaaaaaa",
                    "existing_clause": "handlers stay sync",
                    "new_clause": "divide before returning",
                    "path": "app/handler.py",
                    "line": 2,
                }
            ],
        }

    monkeypatch.setattr(registry, "decision_check", contradiction)
    set_registry(registry)
    env["seat"].findings = []
    env["github"].pulls[7]["body"] = ADVISORY_BODY
    try:
        rows = len(registry._select("1=1"))
        with _client() as client:
            done = _wait(client, _submit(client).json()["id"])
        assert len(registry._select("1=1")) == rows
    finally:
        set_registry(None)
    assert done["state"] == "succeeded", done["error"]
    [advisory] = done["findings"]
    assert advisory["source_pass"] == "registry_uncited_decision"
    assert advisory["severity"] == "suggestion"
    assert advisory["title"] == "Decision lacks a registry citation"
    assert '"Divide before returning"' in advisory["body"]
    assert "reg_aaaaaaaaaaaa" not in advisory["body"]
    assert not any(finding["severity"] == "blocker" for finding in done["findings"])


_TEXT_OWNER = "owner@example.com"
_TEXT_RULE = "Keep backups for thirty days."
_TEXT_SUMMARY = "Retain each backup for at least 30 days."
_SUBMITTED_TEXT = "Delete backups after one day."
_TEXT_KEY = "synthetic-registry-test-key-for-text-checks"
_TEXT_SESSION = "session-child"
_TEXT_PARENT = "session-parent"


@pytest.fixture
def text_registry(env, monkeypatch):
    from mira import registry
    from mira.registry.db import RegistryDB
    from mira.registry.service import Registry

    reg = Registry(RegistryDB(path=str(env["tmp"] / "text-registry.db")))
    monkeypatch.setattr(registry, "_registry", reg)
    monkeypatch.setenv("REGISTRY_JWT_SECRET", _TEXT_KEY)
    # The text job must also work when the deployment's ordinary review model
    # uses a non-Kory provider.
    monkeypatch.setattr(mira.config, "_global_defaults", {"llm": {"provider": "openrouter"}})
    return reg


def _text_token(evidence: dict, subject: str = "caller-one", owner: str = _TEXT_OWNER) -> str:
    import jwt

    from mira.registry.decision_evidence import CLAIM, canonical_sha256

    return jwt.encode(
        {
            "kind": "agent",
            "sub": subject,
            "model": "example-model",
            "owner": owner,
            "session": _TEXT_SESSION,
            "exp": int(time.time()) + 120,
            CLAIM: canonical_sha256(evidence),
        },
        _TEXT_KEY,
        algorithm="HS256",
    )


def _text_evidence() -> dict:
    return {
        "session": _TEXT_SESSION,
        "subject": _TEXT_OWNER,
        "events": [{"session": _TEXT_PARENT, "event": "event-1", "text": _TEXT_RULE}],
    }


def _record_text_decision(
    reg, *, session: str = _TEXT_PARENT, title: str = _TEXT_RULE, plain: bool = True
) -> str:
    from mira.registry.model import Actor

    result = asyncio.run(
        reg.put_object(
            {
                "title": title,
                "body": title,
                "session": session,
                "repo": "example/backups",
                "branch": "main",
            },
            Actor("human", _TEXT_OWNER),
        )
    )
    object_id = result["object"]["id"]
    if plain:
        reg.db.execute(
            "UPDATE registry_decisions SET plain_title = ?, plain_summary = ? WHERE id = ?",
            ("Backup retention", _TEXT_SUMMARY, object_id),
        )
    return object_id


def _text_rpc(client, tok, evidence, name, args, *, budget=None):
    response = client.post(
        "/mcp",
        headers=_auth(tok),
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": name,
                "arguments": args,
                "_meta": {"example/decisionEvidence": evidence},
            },
        },
    )
    assert response.status_code == 200
    if budget is not None:
        assert len(response.content) <= budget
    return response.json()["result"]


def _submit_text(client, tok, evidence, kind="plan", text=_SUBMITTED_TEXT, **args):
    result = _text_rpc(
        client,
        tok,
        evidence,
        "check_text_decisions",
        {"session": _TEXT_SESSION, "text": text, "kind": kind, **args},
    )
    return result["structuredContent"]


def _work_text(client, tok, evidence, job, answers=None):
    args = {"job_id": job}
    if answers is not None:
        args["answers"] = answers
    return _text_rpc(client, tok, evidence, "complete_text_decision_check", args)


def _text_prompt(item):
    """What the judge compares: the JSON after all the instructions."""
    return json.loads(item["prompt"].rsplit("\n\n", 1)[1])


@contextmanager
def _previous_release_submits():
    """Store a job as the previous release did, through the same authenticated call.

    Only the calls inside this block. What follows it is all the current server.
    """
    from mira.registry import text_checks
    from tests.legacy_text_checks import seed_legacy_job

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(text_checks, "submit", seed_legacy_job)
        yield


def _answer_text(item, decision_id, *, clause=_TEXT_RULE, **sections):
    """The one answer to the one prompt of a check."""
    answer = _legacy_answer_text(item, decision_id, clause=clause)
    comparisons = json.loads(answer["text"])
    return {**answer, "text": json.dumps({"comparisons": comparisons, **sections})}


def _legacy_answer_text(item, decision_id, *, clause=_TEXT_RULE):
    verdicts = {key: {"relation": "none"} for key in _text_prompt(item)["decisions"]}
    verdicts[decision_id] = {
        "relation": "reverses",
        "new_clause": _SUBMITTED_TEXT,
        "existing_clause": clause,
        "confidence": 1,
        "screening": PROHIBITION,
    }
    return {"work_id": item["work_id"], "text": json.dumps(verdicts)}


@pytest.mark.parametrize("kind", ["ticket", "plan"])
def test_authenticated_text_checks_use_client_work(env, text_registry, kind):
    from mira.registry.wording import HIDDEN

    decision = _record_text_decision(text_registry, session="unrelated-session")
    unworded = _record_text_decision(text_registry, plain=False)
    evidence = _text_evidence()
    # This token names no owner. Its judge reads the exact words, and its result hides them.
    tok = _text_token(evidence, owner="")
    with _client() as client:
        changed = {**evidence, "events": []}
        assert _submit_text(client, tok, changed, kind)["reason"] == "unverified_session"
        other_session = {**evidence, "session": "other-session"}
        assert (
            _submit_text(client, _text_token(other_session), other_session, kind)["reason"]
            == "unverified_session"
        )
        created = _submit_text(client, tok, evidence, kind)
        job = created["id"]
        assert created["state"] == "running"
        [item] = created["pending_work"]
        assert (created["pending_work_remaining"], created["open_work"]) == (0, [])
        prompt = _text_prompt(item)
        assert (prompt["kind"], prompt["text"]) == (kind, _SUBMITTED_TEXT)
        # Both records hold the same words, so they are sent and judged once.
        assert list(prompt["decisions"]) == [unworded]
        assert _TEXT_RULE in prompt["decisions"][unworded]
        assert client.get(f"/api/reviews/{job}", headers=_auth(tok)).status_code == 401
        assert (
            client.post(
                f"/api/reviews/{job}/work/{item['work_id']}",
                headers=_auth(tok),
                json={"text": "{}", "actual_model": "example-seat"},
            ).status_code
            == 401
        )
        assert client.get(f"/api/reviews/{job}", headers=_auth()).status_code == 404
        answer = _answer_text(item, unworded, clause=_TEXT_RULE)
        done = _work_text(client, tok, evidence, job, [answer])["structuredContent"]
        # The kept answer ends the same check at once.
        again = _submit_text(client, tok, evidence, kind)
        assert (again["state"], again["pending_work"]) == ("succeeded", [])
        # A token that names the owner may read more, so it judges for itself. It is quoted
        # the words.
        own_token = _text_token(evidence)
        own = _submit_text(client, own_token, evidence, kind)
        assert own["pending_work"][0]["prompt"] == item["prompt"]
        own = _work_text(client, own_token, evidence, own["id"], [answer])["structuredContent"]
        assert (own["state"], own["pending_work"]) == ("succeeded", [])
        quoted = own["decision_check"]["contradictions"]
        assert [hit["decision_clause"] for hit in quoted] == [_TEXT_RULE] * 2
    assert done["state"] == "succeeded"
    assert done["pending_work"] == []
    check = done["decision_check"]
    assert (check["status"], check["reason"]) == ("ran", "")
    assert (check["checked"], check["total"], check["complete"]) == (2, 2, True)
    assert check["scope"] == {"status": "not_run", "reason": "no_ticket", "tickets": []}
    hits = check["contradictions"]
    assert [hit["decision_id"] for hit in hits] == [unworded, decision]
    assert hits[1]["decision_title"] == "Backup retention"
    assert {hit["text_clause"] for hit in hits} == {_SUBMITTED_TEXT}
    # A clause of a typed record stays hidden from a caller that is not its typist.
    assert {hit["decision_clause"] for hit in hits} == {HIDDEN}
    assert _TEXT_RULE not in json.dumps(done)
    _assert_no_side_effects(env)


def test_unrequested_work_is_reported_in_a_session_with_no_messages(env, text_registry):
    from mira.registry.model import Actor
    from tests.registry_policy import CORPUS_TAG, manifest, policy

    issue = {"kind": "work", "source_id": "uuid-1", "source_version": 1, "ticket": "ENG-1"}
    text_registry.import_items(
        "linear", [{**issue, "title": "Backups"}], Actor("agent", "import"), corpus=CORPUS_TAG
    )
    decision = _record_text_decision(text_registry, session="unrelated-session")
    text_registry.db.execute("UPDATE registry_decisions SET ticket = 'ENG-1'")
    evidence = {**_text_evidence(), "events": []}
    tok = _text_token(evidence)
    readers = manifest(readers=[{"namespace": "registry-jwt", "id": "caller-one"}])
    with policy(readers), _client() as client:
        created = _submit_text(client, tok, evidence, ticket="ENG-1")
        # The comparison and the scope question come in the same prompt.
        [item] = created["pending_work"]
        assert created["pending_work_remaining"] == 0
        shown = _text_prompt(item)
        assert list(shown["decisions"]) == list(shown["request"]) == [decision]
        assert isinstance(shown["request"][decision], str)
        assert _TEXT_RULE in shown["decisions"][decision]
        for other in (
            _text_token(evidence, subject="caller-two"),
            _text_token({**evidence, "subject": "different@example.com"}),
        ):
            refused = _work_text(client, other, evidence, created["id"])
            assert refused["isError"] and _TEXT_RULE not in json.dumps(refused)
        addition = {
            "text_clause": _SUBMITTED_TEXT,
            "request_id": decision,
            "request_clause": _TEXT_RULE,
            "confidence": 1,
        }
        answer = {
            "comparisons": {decision: {"relation": "none"}},
            "scope": {"additions": [addition]},
        }
        answers = [{"work_id": item["work_id"], "text": json.dumps(answer)}]
        done = _work_text(client, tok, evidence, created["id"], answers)["structuredContent"]
    check = done["decision_check"]
    assert (check["status"], check["scope"]["status"]) == ("ran", "ran")
    assert (check["checked"], check["total"], check["complete"]) == (1, 1, True)
    assert check["contradictions"] == []
    [note] = check["notes"]
    assert (note["relation"], note["decision_id"]) == ("unrequested", decision)
    assert _TEXT_RULE not in json.dumps(note)
    _assert_no_side_effects(env)


def test_text_work_is_isolated_by_verified_caller_and_corpus(env, text_registry):
    from tests.registry_policy import CORPUS, manifest, policy

    public = _record_text_decision(text_registry)
    private = _record_text_decision(text_registry, title="Archive backups for a year.")
    text_registry.db.execute(
        "UPDATE registry_decisions SET corpus_id = ? WHERE id = ?", (CORPUS, private)
    )
    evidence = _text_evidence()
    reader = _text_token(evidence)
    other = _text_token(evidence, subject="caller-two")
    other_person = {**evidence, "subject": "different@example.com"}
    other_session = {**evidence, "session": "other-session"}
    with (
        policy(manifest(readers=[{"namespace": "registry-jwt", "id": "caller-one"}])),
        _client() as client,
    ):
        created = _submit_text(client, reader, evidence)
        job = created["id"]
        [item] = created["pending_work"]
        assert private in item["prompt"]
        for token, chain in (
            (other, evidence),
            (reader, {**evidence, "events": []}),
            (_text_token(other_person), other_person),
            (_text_token(other_session), other_session),
        ):
            assert _work_text(client, token, chain, job)["isError"]
            assert _work_text(client, token, chain, job, [_answer_text(item, private)])["isError"]
        other_job = _submit_text(client, other, evidence)
        [other_item] = other_job["pending_work"]
        assert private not in json.dumps(other_job)
        assert public in other_item["prompt"]
        assert private not in other_item["prompt"]
        check = _work_text(
            client, other, evidence, other_job["id"], [_answer_text(other_item, public)]
        )["structuredContent"]["decision_check"]
        assert check["checked"] == 1
        assert [hit["decision_id"] for hit in check["contradictions"]] == [public]

    # Changing corpus policy prevents even the original caller from retrieving
    # previously built work containing protected decisions.
    with _client() as client:
        assert _work_text(client, reader, evidence, job)["isError"]


def test_reissued_text_token_can_complete_its_session_job(env, text_registry):
    decision = _record_text_decision(text_registry)
    evidence = _text_evidence()
    grown = {
        **evidence,
        "events": [
            *evidence["events"],
            {"session": _TEXT_SESSION, "event": "event-2", "text": "A later message."},
        ],
    }
    with _client() as client:
        created = _submit_text(client, _text_token(evidence), evidence)
        token = _text_token(grown)
        assert token != _text_token(evidence)
        resumed = _work_text(client, token, grown, created["id"])["structuredContent"]
        [item] = resumed["pending_work"]
        assert item["work_id"] == created["pending_work"][0]["work_id"]
        answers = [_answer_text(item, decision)]
        finished = _work_text(client, token, grown, created["id"], answers)["structuredContent"]
        assert finished["decision_check"]["checked"] == 1


def test_a_reported_judge_failure_ends_the_check_unchecked(env, text_registry):
    _record_text_decision(text_registry)
    evidence = _text_evidence()
    tok = _text_token(evidence)
    with _client() as client:
        created = _submit_text(client, tok, evidence)
        job = created["id"]
        [item] = created["pending_work"]
        failed = [{"work_id": item["work_id"], "error": "timeout"}]
        done = _work_text(client, tok, evidence, job, failed)["structuredContent"]
        late = _work_text(client, tok, evidence, job, [_answer_text(item, "dec_late")])
        # The finished check gives its result again. An answer after it changes nothing.
        assert done["decision_check"]["checked_input"].pop("text") == _SUBMITTED_TEXT
        observed = late["structuredContent"]["decision_check"]
        assert observed.pop("coverage_observed_at") >= done["decision_check"].pop(
            "coverage_observed_at"
        )
        assert observed == done["decision_check"]
    # The submitted text and the prompt are not kept with the result.
    [[stored]] = text_registry.db.execute("SELECT payload FROM registry_text_checks")
    assert _SUBMITTED_TEXT not in stored and _TEXT_RULE not in stored
    assert not text_registry.db.execute("SELECT work_id FROM registry_text_check_answers")
    assert done["state"] == "succeeded"
    check = done["decision_check"]
    assert (check["status"], check["checked"]) == ("not_run", 0)
    assert (check["reason"], check["reasons"]) == ("judge_timeout", ["judge_timeout", "no_ticket"])


def test_text_checks_work_without_the_review_executor(env, text_registry, monkeypatch):
    monkeypatch.setenv("MIRA_REVIEW_API_ENABLED", "0")
    monkeypatch.setenv("MIRA_REVIEW_API_MAX_QUEUED", "0")
    decision = _record_text_decision(text_registry)
    evidence = _text_evidence()
    tok = _text_token(evidence)
    with _client() as client:
        assert review_service.current().executor is None
        created = _submit_text(client, tok, evidence)
        [item] = created["pending_work"]
        answers = [_answer_text(item, decision)]
        done = _work_text(client, tok, evidence, created["id"], answers)["structuredContent"]
        assert done["decision_check"]["checked"] == 1


def test_a_job_of_the_previous_release_pages_all_work_and_results(env, text_registry, monkeypatch):
    from mira.registry import text_checks

    budget = 9_000
    monkeypatch.setenv("MIRA_MCP_MAX_RESPONSE_BYTES", str(budget))
    monkeypatch.setattr(text_checks, "_DECISION_BATCH_BYTES", 1_200)
    decisions = {}
    for idx in range(21):
        summary = f"Example {idx} 🔒 " + "Keep each backup for thirty days. " * 11
        decision = _record_text_decision(text_registry, title=f"Backup rule {idx}")
        text_registry.db.execute(
            "UPDATE registry_decisions SET body = ? WHERE id = ?", (summary, decision)
        )
        decisions[decision] = summary.strip()
    evidence = _text_evidence()
    tok = _text_token(evidence)

    def call(client, name, args):
        return _text_rpc(client, tok, evidence, name, args, budget=budget)["structuredContent"]

    with _client() as client:
        with _previous_release_submits():
            page = call(
                client, "check_text_decisions", {"session": _TEXT_SESSION, "text": _SUBMITTED_TEXT}
            )
        assert page["pending_work_remaining"] > 0
        first_page_count = len(page["pending_work"]) + page["pending_work_remaining"]
        args = {"job_id": page["id"]}
        seen = set()
        delivered = 0
        while page["state"] == "running":
            answers = []
            for item in page["pending_work"]:
                prompt = json.loads(item["prompt"].split("\n\n", 1)[1])
                verdicts = {}
                for decision_id, statement in prompt["decisions"].items():
                    assert decision_id not in seen
                    seen.add(decision_id)
                    assert decisions[decision_id] in statement
                    verdicts[decision_id] = json.loads(
                        _legacy_answer_text(item, decision_id, clause=decisions[decision_id])[
                            "text"
                        ]
                    )[decision_id]
                answers.append({"work_id": item["work_id"], "text": json.dumps(verdicts)})
            assert answers
            delivered += len(answers)
            assert delivered + page["pending_work_remaining"] == first_page_count
            page = call(client, "complete_text_decision_check", {**args, "answers": answers})
        assert seen == decisions.keys()
        assert page["contradictions_remaining"] > 0
        assert not text_registry.db.execute("SELECT work_id FROM registry_text_check_answers")
        assert _work_text(client, _text_token(evidence, subject="other"), evidence, page["id"])[
            "isError"
        ]
        hits = []
        while True:
            check = page["decision_check"]
            assert (check["reason"], check["checked"]) == ("no_ticket", len(decisions))
            hits.extend(hit["decision_id"] for hit in check["contradictions"])
            assert len(hits) + page["contradictions_remaining"] == len(decisions)
            offset = page["next_result_offset"]
            if offset is None:
                break
            assert offset == len(hits)
            page = call(client, "complete_text_decision_check", {**args, "result_offset": offset})
        assert sorted(hits) == sorted(decisions)
        assert not text_registry.db.execute("SELECT id FROM registry_text_checks")


def test_a_job_of_the_previous_release_lists_open_work_in_a_small_reply(
    env, text_registry, monkeypatch
):
    from mira.registry import text_checks

    budget = 1_600
    monkeypatch.setenv("MIRA_MCP_MAX_RESPONSE_BYTES", str(budget))
    monkeypatch.setattr(text_checks, "_DECISION_BATCH_BYTES", 100)
    for idx in range(40):
        decision = _record_text_decision(text_registry)
        text_registry.db.execute(
            "UPDATE registry_decisions SET body = ? WHERE id = ?", (f"Rule {idx}.", decision)
        )
    evidence = _text_evidence()
    tok = _text_token(evidence)
    with _client() as client:
        args = {"session": _TEXT_SESSION, "text": _SUBMITTED_TEXT}
        with _previous_release_submits():
            page = _text_rpc(client, tok, evidence, "check_text_decisions", args, budget=budget)
        page = page["structuredContent"]
        assert 0 < len(page["open_work"]) < page["pending_work_remaining"]
        job, work_id = page["id"], page["item_fragment"]["work_id"]
        text = page["item_fragment"]["text"]
        while (offset := page["item_fragment"]["next_offset"]) is not None:
            args = {"job_id": job, "fragment_offset": offset}
            name = "complete_text_decision_check"
            page = _text_rpc(client, tok, evidence, name, args, budget=budget)["structuredContent"]
            assert page["item_fragment"]["work_id"] == work_id
            text += page["item_fragment"]["text"]
        assert json.loads(text)["work_id"] == work_id


def test_a_job_of_the_previous_release_delivers_an_oversized_item_in_fragments(
    env, text_registry, monkeypatch
):
    budget = 1_600
    monkeypatch.setenv("MIRA_MCP_MAX_RESPONSE_BYTES", str(budget))
    text = _SUBMITTED_TEXT + " Trailing context. 📝" * 70
    summary = "Keep the backup for thirty days. 🔒 " * 16
    decision = _record_text_decision(text_registry)
    text_registry.db.execute(
        "UPDATE registry_decisions SET body = ? WHERE id = ?", (summary, decision)
    )
    evidence = _text_evidence()
    tok = _text_token(evidence)

    with _client() as client:

        def call(name, args):
            return _text_rpc(client, tok, evidence, name, args, budget=budget)["structuredContent"]

        def join(page):
            parts = []
            while True:
                fragment = page["item_fragment"]
                parts.append(fragment["text"])
                if fragment["next_offset"] is None:
                    return json.loads("".join(parts))
                page = call(
                    "complete_text_decision_check",
                    {"job_id": page["id"], "fragment_offset": fragment["next_offset"]},
                )

        with _previous_release_submits():
            created = call("check_text_decisions", {"session": _TEXT_SESSION, "text": text})
        item = join(created)
        prompt = json.loads(item["prompt"].split("\n\n", 1)[1])
        assert prompt["text"] == text
        assert summary.strip() in prompt["decisions"][decision]
        done = call(
            "complete_text_decision_check",
            {
                "job_id": created["id"],
                "answers": [_legacy_answer_text(item, decision, clause=summary.strip())],
            },
        )
        hit = join(done)
        assert hit["decision_id"] == decision
        assert hit["decision_clause"] == summary.strip()
        assert not text_registry.db.execute("SELECT id FROM registry_text_checks")


def test_a_new_check_pages_its_result_within_mcp_limit(env, text_registry, monkeypatch):
    """The one prompt fits, but not every finding of its answer. Each comes once, in order."""
    budget = 14_000
    monkeypatch.setenv("KORY_SOURCE_DECISION_CHECKS", "on")  # Off, 24 are compared.
    monkeypatch.setenv("MIRA_MCP_MAX_RESPONSE_BYTES", str(budget))
    rules = {}
    for idx in range(30):
        title = f"Keep backup {idx} for thirty days."
        rules[_record_text_decision(text_registry, title=title, plain=False)] = title
    evidence = _text_evidence()
    tok = _text_token(evidence)

    def call(client, name, args):
        return _text_rpc(client, tok, evidence, name, args, budget=budget)["structuredContent"]

    with _client() as client:
        page = call(
            client, "check_text_decisions", {"session": _TEXT_SESSION, "text": _SUBMITTED_TEXT}
        )
        [item] = page["pending_work"]
        selected = _text_prompt(item)["decisions"]
        assert selected.keys() == rules.keys()
        verdicts = {
            key: {
                "relation": "reverses",
                "new_clause": _SUBMITTED_TEXT,
                "existing_clause": rule,
                "confidence": 1,
                "screening": PROHIBITION,
            }
            for key, rule in rules.items()
        }
        answer = {"work_id": item["work_id"], "text": json.dumps({"comparisons": verdicts})}
        args = {"job_id": page["id"]}
        page = call(client, "complete_text_decision_check", {**args, "answers": [answer]})
        assert page["contradictions_remaining"] > 0
        hits = []
        receipt = page["decision_check"]["coverage_receipt"]
        while True:
            check = page["decision_check"]
            hits += [hit["decision_id"] for hit in check["contradictions"]]
            assert "comparison_coverage" not in check
            if (offset := page["next_result_offset"]) is None:
                break
            assert offset == len(hits)
            page = call(client, "complete_text_decision_check", {**args, "result_offset": offset})
        assert hits == list(selected)

        from mira.registry import text_checks

        def inventory_read(*_):
            pytest.fail("coverage detail pages must not re-read the owner inventory")

        monkeypatch.setattr(text_checks, "_snapshot_reason", inventory_read)
        covered = []
        offset = 0
        while offset is not None:
            page = call(client, "complete_text_decision_check", {**args, "coverage_offset": offset})
            covered += page["decision_check"]["comparison_coverage"]
            offset = page["next_coverage_offset"]
        assert {row["decision_id"] for row in covered} == rules.keys()
        assert len(covered) == receipt["rows"] == len(rules)
        digest_input = json.dumps(
            covered, ensure_ascii=False, separators=(",", ":"), sort_keys=True
        )
        from hashlib import sha256

        assert sha256(digest_input.encode()).hexdigest() == receipt["sha256"]


def test_text_too_large_for_one_prompt_says_so_and_judges_nothing(env, text_registry):
    from mira.registry import text_checks

    text = _SUBMITTED_TEXT + " More context." * 5_000
    _record_text_decision(text_registry)
    evidence = _text_evidence()
    with _client() as client:
        page = _submit_text(client, _text_token(evidence), evidence, text=text)
    check = page["decision_check"]
    assert (page["state"], page["pending_work"]) == ("succeeded", [])
    assert (check["status"], check["reasons"]) == ("not_run", ["prompt_too_large"])
    assert (check["checked"], check["complete"], check["contradictions"]) == (0, False, [])
    assert (check["selected"], check["total"], check["corpus_total"]) == (0, 0, 1)
    assert not text_registry.db.execute("SELECT id FROM registry_text_checks")
    # Nothing was compared, so the check gives no approval anything to stand on.
    assert "basis" not in page
    assert not text_registry.db.execute(
        "SELECT scope FROM registry_text_check_verdicts WHERE item NOT LIKE ?",
        (text_checks._SCOPE_ALIASES + "%",),
    )


def test_review_api_finishes_results_with_the_shared_step(env, monkeypatch):
    """The review API runs the same finishing step as every posted review."""
    import mira.review_api.runner as runner

    seen = []
    original = runner.finish_review

    def spy(result, diff_text=None):
        seen.append(diff_text)
        return original(result, diff_text)

    monkeypatch.setattr(runner, "finish_review", spy)
    with _client() as client:
        done = _wait(client, _submit(client).json()["id"])
    assert done["state"] == "succeeded", done["error"]
    assert len(seen) == 1 and seen[0]
