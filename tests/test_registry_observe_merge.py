"""HAI-15195: merge reporting without webhooks, and the opt-in gate commit status."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from unittest.mock import MagicMock

import httpx
import jwt
import pytest
from click.testing import CliRunner

from mira.auto_review.poster import (
    GATE_STATUS_CONTEXT,
    post_if_current,
    publish_gate_status,
)
from mira.auto_review.store import AutoReviewStore
from mira.cli import main as cli
from mira.dashboard.db import AppDatabase
from mira.models import PRInfo, ReviewComment, ReviewResult, Severity
from mira.providers.github import GitHubProvider
from mira.registry.agent_keys import repo_allowed
from mira.registry.auth import mint_token
from tests.test_decision_registry import AGENT, approved, claim
from tests.test_registry_token import (  # noqa: F401  (fixtures)
    AGENT_KEY,
    SECRET,
    exchange,
    keys_file,
    reg,
    server,
)

REPO = "example/repository"
OBSERVE = "/api/registry/observe-merge"
BASE, HEAD, MERGE = "b" * 40, "c" * 40, "d" * 40


def payload(**extra) -> dict:
    body = {
        "repo": REPO,
        "target_branch": "staging",
        "base_sha": BASE,
        "head_sha": HEAD,
        "merge_sha": MERGE,
    }
    body.update(extra)
    return body


def report(client, token: str, **extra):
    return client.post(OBSERVE, json=payload(**extra), headers={"Authorization": f"Bearer {token}"})


def scoped_token(client) -> str:
    r = exchange(client, json={"model": "ci"})
    assert r.status_code == 200, r.text
    return r.json()["token"]


async def stated_on_wip(reg, **extra) -> dict:  # noqa: F811
    fields = {"repo": REPO, "branch": "wip/foo", "session": "sess-wip"}
    fields.update(extra)
    return (await reg.put_object(claim(**fields), AGENT))["object"]


# ── the repo allowlist ──────────────────────────────────────────────────


def test_repo_allowlist_matches_exact_and_owner_wildcard():
    assert repo_allowed(["example/repository"], "Example/Repository")
    assert repo_allowed(["example/*"], "example/other")
    assert not repo_allowed(["example/repository"], "example/other")
    assert not repo_allowed(["other/*"], "example/repository")
    assert not repo_allowed([], "example/repository")
    assert not repo_allowed("example/repository", "example/repository")
    assert not repo_allowed(["example/*"], "example/a/b")


def test_minted_token_carries_the_key_repos(server, keys_file):  # noqa: F811
    claims = jwt.decode(scoped_token(server), SECRET, algorithms=["HS256"])
    assert claims["repos"] == ["example/repository"]


# ── POST /api/registry/observe-merge ────────────────────────────────────


async def test_stated_decision_on_wip_branch_is_merged_on_staging(server, reg, keys_file):  # noqa: F811
    obj = await stated_on_wip(reg)
    assert obj["realization"] == "stated"
    r = report(server, scoped_token(server), session_ids=["sess-wip"], pr_number=12)
    assert r.status_code == 200, r.text
    assert r.json() == {"changed": [obj["id"]], "matched_by": ["session_ids"]}
    done = reg.get(obj["id"])
    assert (done["realization"], done["merge_commit"]) == ("merged", MERGE)
    # A merge never confers authority.
    assert (done["status"], done["author_kind"]) == ("recorded", "agent")


async def test_replay_is_idempotent(server, reg, keys_file):  # noqa: F811
    obj = await stated_on_wip(reg)
    token = scoped_token(server)
    assert report(server, token, session_ids=["sess-wip"]).json()["changed"] == [obj["id"]]
    before = reg.get(obj["id"])
    again = report(server, token, session_ids=["sess-wip"], merge_sha="e" * 40)
    assert again.status_code == 200
    assert again.json()["changed"] == []
    assert reg.get(obj["id"]) == before


async def test_work_in_a_matched_session_records_the_merge_once(server, reg, keys_file):  # noqa: F811
    decision = await stated_on_wip(reg)
    work = await reg.put_work(
        {
            "title": "Apps editing",
            "repo": REPO,
            "scope": "repo",
            "session": "sess-wip",
            "ticket": "ABC-1",
        },
        AGENT,
    )
    elsewhere = await reg.put_work(
        {
            "title": "Other",
            "repo": REPO,
            "scope": "repo",
            "session": "sess-other",
            "ticket": "ABC-2",
        },
        AGENT,
    )
    token = scoped_token(server)
    r = report(server, token, session_ids=["sess-wip"])
    assert r.status_code == 200, r.text
    assert sorted(r.json()["changed"]) == sorted([decision["id"], work["id"]])
    done = reg.get(work["id"])
    assert done["merge_commit"] == MERGE
    assert done["delivery_state"] == work["delivery_state"]  # no state means merged
    assert reg.get(elsewhere["id"])["merge_commit"] == ""
    before = reg.get(work["id"])
    again = report(server, token, session_ids=["sess-wip"], merge_sha="e" * 40)
    assert again.json()["changed"] == []
    assert reg.get(work["id"]) == before


async def test_head_sha_matches_through_evidence_at_that_revision(server, reg, keys_file):  # noqa: F811
    obj = await stated_on_wip(reg, kind="requirement", title="Edits are logged")
    reg.put_evidence(
        {
            "requirement_ids": [obj["id"]],
            "tested_revision": HEAD.upper(),
            "method": "pytest",
            "result": "pass",
            "repo": REPO,
            "session": "sess-wip",
        },
        AGENT,
    )
    r = report(server, scoped_token(server), head_sha=HEAD.upper(), merge_sha=MERGE.upper())
    assert r.json() == {"changed": [obj["id"]], "matched_by": ["evidence_revision"]}
    done = reg.get(obj["id"])
    assert (done["realization"], done["merge_commit"]) == ("merged", MERGE)


async def test_unmatched_merge_changes_nothing(server, reg, keys_file):  # noqa: F811
    obj = await stated_on_wip(reg)
    other_repo = await stated_on_wip(reg, repo="example/other", title="Other repo")
    r = report(server, scoped_token(server), session_ids=["another-session"])
    assert r.json()["changed"] == []
    r = report(server, scoped_token(server))
    assert r.json() == {"changed": [], "matched_by": ["none"]}
    assert reg.get(obj["id"])["realization"] == "stated"
    # The session matched, but only claims in the reported repo move.
    report(server, scoped_token(server), session_ids=["sess-wip"])
    assert reg.get(other_repo["id"])["realization"] == "stated"


async def test_merge_onto_unresolved_conflict_records_merged_with_conflict(
    server,  # noqa: F811
    reg,  # noqa: F811
    keys_file,  # noqa: F811
):
    existing = await approved(reg, repo=REPO, branch="feat/old")
    conflicted = await stated_on_wip(
        reg, title="Admins only", body="From now on only admins may edit Apps."
    )
    r = report(server, scoped_token(server), session_ids=["sess-wip"])
    assert r.json()["changed"] == [conflicted["id"]]
    after = reg.get(conflicted["id"])
    assert (after["status"], after["realization"]) == ("recorded", "merged_with_conflict")
    assert reg.unresolved(after)  # still unresolved: a merge resolves nothing
    assert reg.get(existing["id"])["status"] == "recorded"


async def test_token_whose_repos_exclude_the_target_is_refused(server, reg, keys_file):  # noqa: F811
    obj = await stated_on_wip(reg, repo="example/elsewhere")
    r = report(server, scoped_token(server), repo="example/elsewhere", session_ids=["sess-wip"])
    assert r.status_code == 403
    assert reg.get(obj["id"])["realization"] == "stated"


async def test_unscoped_token_is_refused(server, reg, keys_file):  # noqa: F811
    obj = await stated_on_wip(reg)
    for kind, model in (("agent", "m"), ("human", "")):
        unscoped = mint_token(kind, "someone", model=model, ttl=60, key=SECRET)
        assert report(server, unscoped, session_ids=["sess-wip"]).status_code == 403
    assert reg.get(obj["id"])["realization"] == "stated"


def test_missing_bad_and_raw_key_credentials_are_401(server, keys_file):  # noqa: F811
    assert server.post(OBSERVE, json=payload()).status_code == 401
    assert report(server, "not-a-jwt").status_code == 401
    assert report(server, AGENT_KEY).status_code == 401
    wrong = mint_token("agent", "x", model="m", ttl=60, key="another-secret-" + "z" * 20)
    assert report(server, wrong).status_code == 401


def test_invalid_payloads_are_400(server, keys_file):  # noqa: F811
    token = scoped_token(server)
    for bad in (
        {"repo": "no-slash"},
        {"target_branch": " "},
        {"base_sha": "not-a-sha"},
        {"head_sha": None},
        {"merge_sha": "xyz"},
        {"pr_number": 0},
        {"pr_number": True},
        {"commit_shas": ["nope"]},
        {"session_ids": [""]},
        {"session_ids": "sess-wip"},
        {"merged_at": "yesterday"},
        {"merged_at": 1800000000},
        {"merged_at": "2026-01-15"},
    ):
        assert report(server, token, **bad).status_code == 400, bad


async def test_reported_merge_time_dates_other_decisions(server, reg, keys_file):  # noqa: F811
    built = await stated_on_wip(reg, ticket="ABC-1")
    reg.clock.now += 600  # recorded after the merge below, before the report
    late = await stated_on_wip(reg, ticket="ABC-1", branch="feat/late", session="sess-late")
    reg.clock.now += 600
    merged_at = datetime.fromtimestamp(reg.clock.now - 900, UTC).isoformat()
    r = report(server, scoped_token(server), session_ids=["sess-wip"], merged_at=merged_at)
    assert r.status_code == 200, r.text
    assert reg.get(built["id"])["realization"] == "merged"
    assert reg.get(late["id"])["realization"] == "stated"
    assert reg.ticket_pull_request("ABC-1")["merged_at"] == reg.clock.now - 900


def test_plain_http_to_a_remote_host_is_refused(server, keys_file):  # noqa: F811
    from fastapi.testclient import TestClient

    token = scoped_token(server)
    plain = TestClient(server.app, base_url="http://kory-source.example.com")
    assert report(plain, token).status_code == 403


# ── POST /api/registry/observe-deploy ───────────────────────────────────


def release(client, token: str, **changes):
    body = {"repo": REPO, "commit_shas": [MERGE], "deployed_at": "2026-01-15T10:00:00Z"}
    return client.post(
        "/api/registry/observe-deploy",
        json={**body, **changes},
        headers={"Authorization": f"Bearer {token}"},
    )


def test_a_release_report_counts_what_is_new(server, reg, keys_file):  # noqa: F811
    token = scoped_token(server)
    first = release(server, token)
    assert first.status_code == 200, first.text
    assert first.json() == {"commits": 1, "pull_requests": 0, "shipped_items": 0}
    assert release(server, token).json()["commits"] == 0


@pytest.mark.parametrize(
    ("changes", "status"),
    [
        ({"repo": "example/other"}, 403),
        ({"commit_shas": []}, 400),
        ({"commit_shas": ["abc1234"]}, 400),
        ({"commit_shas": [f"{MERGE}\n"]}, 400),
        ({"commit_shas": [MERGE] * 1001}, 400),
        ({"deployed_at": "yesterday"}, 400),
        ({"deployed_at": "1970-01-01T00:00:00Z"}, 400),
        ({"deployed_at": "9999-12-31T23:59:59Z"}, 400),
    ],
)
def test_a_release_report_is_refused(server, reg, keys_file, changes, status):  # noqa: F811
    assert release(server, scoped_token(server), **changes).status_code == status


def test_a_release_report_needs_a_token(server, reg, keys_file):  # noqa: F811
    assert release(server, "not-a-token").status_code == 401


# ── mira registry observe-merge ─────────────────────────────────────────


def cli_args(*extra: str) -> list[str]:
    return [
        "registry",
        "observe-merge",
        "--server",
        "https://registry.example.com/",
        "--repo",
        REPO,
        "--target-branch",
        "staging",
        "--base-sha",
        BASE,
        "--head-sha",
        HEAD,
        "--merge-sha",
        MERGE,
        *extra,
    ]


class _Transport:
    """Serves the two calls the CLI makes and records them."""

    def __init__(self, token_status: int = 200, merge_status: int = 200) -> None:
        self.requests: list[httpx.Request] = []
        self.token_status = token_status
        self.merge_status = merge_status
        self.overrides: dict[str, httpx.Response] = {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.path in self.overrides:
            return self.overrides[request.url.path]
        if request.url.path == "/api/registry/token":
            if self.token_status != 200:
                return httpx.Response(self.token_status, json={"error": "Invalid agent API key"})
            return httpx.Response(200, json={"token": "minted-jwt"})
        if self.merge_status != 200:
            return httpx.Response(self.merge_status, json={"error": "not allowed"})
        return httpx.Response(200, json={"changed": ["obj-1"], "matched_by": ["session_ids"]})


@pytest.fixture
def transport(monkeypatch) -> _Transport:
    handler = _Transport()
    real = httpx.Client

    def client(*args, **kwargs):
        return real(*args, transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(httpx, "Client", client)
    monkeypatch.setenv("KORY_SOURCE_AGENT_KEY", AGENT_KEY)
    return handler


def test_cli_exchanges_the_key_then_reports(transport):
    out = CliRunner().invoke(
        cli,
        cli_args("--pr-number", "12", "--session-id", "sess-wip", "--commit-sha", HEAD),
    )
    assert out.exit_code == 0, out.output
    assert "obj-1" in out.output and AGENT_KEY not in out.output
    token_call, merge_call = transport.requests
    assert str(token_call.url) == "https://registry.example.com/api/registry/token"
    assert token_call.headers["authorization"] == f"Bearer {AGENT_KEY}"
    assert merge_call.headers["authorization"] == "Bearer minted-jwt"
    body = json.loads(merge_call.content)
    assert body == payload(pr_number=12, session_ids=["sess-wip"], commit_shas=[HEAD])


def test_cli_sends_the_merge_time_when_given(transport):
    out = CliRunner().invoke(cli, cli_args("--merged-at", "2026-01-15T10:00:00+00:00"))
    assert out.exit_code == 0, out.output
    body = json.loads(transport.requests[1].content)
    assert body == payload(merged_at="2026-01-15T10:00:00+00:00", commit_shas=[], session_ids=[])


def test_cli_fails_on_refusal_and_missing_key(transport, monkeypatch):
    transport.merge_status = 403
    out = CliRunner().invoke(cli, cli_args())
    assert out.exit_code != 0 and "403" in out.output
    transport.token_status = 401
    out = CliRunner().invoke(cli, cli_args())
    assert out.exit_code != 0 and "401" in out.output
    monkeypatch.delenv("KORY_SOURCE_AGENT_KEY")
    out = CliRunner().invoke(cli, cli_args())
    assert out.exit_code != 0 and "KORY_SOURCE_AGENT_KEY" in out.output


def test_cli_never_sends_the_key_over_plain_http(transport):
    args = cli_args()
    for url in ("http://registry.example.com", "ftp://registry.example.com", "registry"):
        args[args.index("--server") + 1] = url
        out = CliRunner().invoke(cli, args)
        assert out.exit_code != 0 and "https://" in out.output, url
    assert transport.requests == []
    for url in ("http://127.0.0.1:8000", "http://localhost:8000"):
        args[args.index("--server") + 1] = url
        assert CliRunner().invoke(cli, args).exit_code == 0, url


@pytest.mark.parametrize(
    ("path", "response", "message"),
    [
        ("/api/registry/token", httpx.Response(200, text="<html>portal</html>"), "not JSON"),
        ("/api/registry/token", httpx.Response(200, json={"nope": 1}), "without token"),
        ("/api/registry/token", httpx.Response(200, json={"token": ""}), "without a token"),
        ("/api/registry/observe-merge", httpx.Response(200, text="ok"), "not JSON"),
        ("/api/registry/observe-merge", httpx.Response(200, json=[]), "without changed"),
        (
            "/api/registry/observe-merge",
            httpx.Response(200, json={"changed": "x", "matched_by": []}),
            "unexpected body",
        ),
    ],
)
def test_cli_reports_a_malformed_reply_without_a_traceback(transport, path, response, message):
    transport.overrides[path] = response
    out = CliRunner().invoke(cli, cli_args())
    assert out.exit_code == 1, out.output
    assert message in out.output
    assert not isinstance(out.exception, ValueError | KeyError | TypeError)


async def test_cli_reaches_the_real_route(server, reg, keys_file, monkeypatch):  # noqa: F811
    """End to end through the app: the CLI's two calls against the real routes."""
    obj = await stated_on_wip(reg)
    monkeypatch.setattr(httpx, "Client", lambda *_args, **_kwargs: server)
    monkeypatch.setenv("KORY_SOURCE_AGENT_KEY", AGENT_KEY)
    out = CliRunner().invoke(cli, cli_args("--session-id", "sess-wip"))
    assert out.exit_code == 0, out.output
    assert obj["id"] in out.output
    assert reg.get(obj["id"])["realization"] == "merged"


# ── opt-in gate commit status ───────────────────────────────────────────


def pr_info() -> PRInfo:
    return PRInfo(
        title="t",
        description="",
        base_branch="staging",
        head_branch="wip/foo",
        url="https://github.com/example/repository/pull/7",
        number=7,
        owner="example",
        repo="repository",
        head_sha=HEAD,
    )


def comment(severity: Severity) -> ReviewComment:
    return ReviewComment(
        path="a.py",
        line=1,
        end_line=None,
        severity=severity,
        category="bug",
        title="t",
        body="b",
        confidence=0.9,
    )


class StatusRecorder:
    last_review_id = 5

    def __init__(self, fail: bool = False) -> None:
        self.statuses: list[tuple] = []
        self.fail = fail

    async def post_review(self, *_args, **_kwargs):
        return [1]

    async def post_commit_status(self, *args):
        if self.fail:
            raise RuntimeError("no permission")
        self.statuses.append(args)


async def test_status_is_off_by_default(monkeypatch):
    monkeypatch.delenv("MIRA_GITHUB_COMMIT_STATUS", raising=False)
    provider = StatusRecorder()
    assert not await publish_gate_status(provider, pr_info(), ReviewResult(), HEAD)
    monkeypatch.setenv("MIRA_GITHUB_COMMIT_STATUS", "true")
    assert not await publish_gate_status(provider, pr_info(), ReviewResult(), HEAD)
    assert provider.statuses == []


async def test_status_is_failure_on_a_blocker_and_success_otherwise(monkeypatch):
    monkeypatch.setenv("MIRA_GITHUB_COMMIT_STATUS", "1")
    provider = StatusRecorder()
    blocked = ReviewResult(comments=[comment(Severity.BLOCKER), comment(Severity.WARNING)])
    assert await publish_gate_status(provider, pr_info(), blocked, HEAD)
    clean = ReviewResult(comments=[comment(Severity.WARNING)])
    assert await publish_gate_status(provider, pr_info(), clean, HEAD)
    (_, sha1, state1, desc1, ctx1, _), (_, _, state2, desc2, _, _) = provider.statuses
    assert GATE_STATUS_CONTEXT == "kory-source/gate"
    assert (sha1, state1, ctx1) == (HEAD, "failure", "kory-source/gate")
    assert desc1 == "1 blocker(s), 1 warning(s)"
    assert (state2, desc2) == ("success", "0 blocker(s), 1 warning(s)")


async def test_status_error_never_fails_the_review(monkeypatch):
    monkeypatch.setenv("MIRA_GITHUB_COMMIT_STATUS", "1")
    assert not await publish_gate_status(StatusRecorder(fail=True), pr_info(), ReviewResult(), HEAD)
    assert not await publish_gate_status(object(), pr_info(), ReviewResult(), HEAD)


@pytest.fixture
def store(tmp_path, monkeypatch) -> AutoReviewStore:
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    return AutoReviewStore(AppDatabase(url="", admin_password="admin"))


def running(store: AutoReviewStore, role: str):
    row, inserted = store.enqueue(
        platform="github",
        owner="example",
        repo="repository",
        pr_number=7,
        head_sha=HEAD,
        base_sha=BASE,
        installation_id=1,
        title="trial",
        role=role,
    )
    assert inserted
    job = store.claim_next("worker", lease_seconds=60, deadline_seconds=60)
    assert job is not None and job.id == row.id
    return job


@pytest.mark.parametrize(("role", "posted"), [("gate", 1), ("opinion", 0)])
async def test_only_gate_reviews_post_a_status(store, monkeypatch, role, posted):
    monkeypatch.setenv("MIRA_GITHUB_COMMIT_STATUS", "1")
    provider = StatusRecorder()
    job = running(store, role)
    result = ReviewResult(comments=[comment(Severity.BLOCKER)])
    assert await post_if_current(store, job.id, provider, pr_info(), result, HEAD) == 5
    assert len(provider.statuses) == posted


async def test_github_provider_sets_the_status_on_the_commit():
    provider = GitHubProvider.__new__(GitHubProvider)

    async def _token() -> str:
        return "token"

    provider._token_supplier = _token
    gh = MagicMock()
    provider._make_client = lambda _token: gh  # type: ignore[method-assign]
    await provider.post_commit_status(
        pr_info(), HEAD, "failure", "x" * 200, "kory-source/gate", "https://example.test"
    )
    gh.get_repo.assert_called_once_with("example/repository")
    gh.get_repo.return_value.get_commit.assert_called_once_with(HEAD)
    gh.get_repo.return_value.get_commit.return_value.create_status.assert_called_once_with(
        "failure",
        description="x" * 140,
        context="kory-source/gate",
        target_url="https://example.test",
    )
