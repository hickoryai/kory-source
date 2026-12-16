"""The Rules API is a read-only browser of merged Git rules."""

from __future__ import annotations

from collections.abc import Generator
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mira.dashboard import api
from mira.dashboard.auth import AuthMiddleware
from mira.dashboard.db import AppDatabase
from mira.registry.repo_rules import mirror
from tests.test_rules_mirror import FakeReader

ROOT = (
    "# Rules\n\n- Every change needs a test.\n"
    "- Full rule: [registry](docs/registry.md).\n"
    "- See the [style guide](docs/style.md).\n"
    "- Read [gone](docs/gone.md).\n"
)
FILES = {
    "AGENTS.md": ROOT,
    "api/AGENTS.md": "- Validate every request body.\n",
    "docs/registry.md": "# Registry\nWrite every decision down.\n",
    "docs/style.md": "# Style\nnot read\n",
}


@pytest.fixture
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Generator[AppDatabase, None, None]:
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("MIRA_GITHUB_API_URL", raising=False)
    monkeypatch.delenv("MIRA_GITHUB_WEB_URL", raising=False)
    database = AppDatabase(url="", admin_password="pw")
    monkeypatch.setattr(api, "_app_db", database)
    database.register_repo("acme", "svc", installation_id=1)
    database.register_repo("group/sub", "lab", platform="gitlab")
    yield database
    database.close()


@pytest.fixture
def client(db: AppDatabase) -> TestClient:
    app = FastAPI()
    app.include_router(api.router)
    return TestClient(app)


@pytest.fixture
def no_github(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Any GitHub read from a browse request fails the test."""
    calls: list[str] = []

    def refuse(*args: object, **kwargs: object) -> object:
        calls.append("sync")
        raise AssertionError("the browser must not read GitHub")

    monkeypatch.setattr(mirror, "sync_repo", refuse)
    return calls


def test_browser_lists_repositories_with_state_and_freshness(
    db: AppDatabase, client: TestClient, no_github: list[str]
):
    _sync(db, FakeReader(FILES))
    got = {
        (r["platform"], r["owner"], r["repo"]): r
        for r in client.get("/api/rules/repositories").json()
    }
    svc = got[("github", "acme", "svc")]
    assert svc["revision"] == "1" * 40 and svc["state"] == "git_only"
    assert svc["freshness"]["status"] == "fresh"
    assert svc["summary"]["rule_files"] == 2
    lab = got[("gitlab", "group/sub", "lab")]
    assert lab["freshness"]["status"] == "unavailable" and lab["state"] == "preparing"
    assert no_github == []


def test_detail_groups_rules_by_scope_with_links_to_the_file_and_revision(
    db: AppDatabase, client: TestClient, no_github: list[str]
):
    _sync(db, FakeReader(FILES))
    detail = client.get("/api/rules/repositories/acme/svc").json()
    scopes = [(s["scope"], s["label"]) for s in detail["scopes"]]
    assert scopes == [("", "the whole repository"), ("api", "files under api/")]
    root = detail["scopes"][0]["sources"]
    assert [(s["path"], s["kind"]) for s in root] == [
        ("AGENTS.md", "agents"),
        ("docs/registry.md", "reference"),
    ]
    rule = root[0]["rules"][0]
    assert rule["title"] == "Every change needs a test" and rule["section"] == "Rules"
    assert rule["url"] == f"https://github.com/acme/svc/blob/{'1' * 40}/AGENTS.md#L3"
    assert root[1]["via"] == ["AGENTS.md:4"]
    assert [link["resolved"] for link in detail["links"] if link["kind"] == "illustrative"] == [
        "docs/style.md"
    ]
    assert [g["target"] for g in detail["gaps"]] == ["docs/gone.md"]
    assert "not a file" in detail["gaps"][0]["description"]
    assert detail["inventory"]["parity"] is True
    assert no_github == []


def test_unregistered_repository_is_404_without_reading_github(
    client: TestClient, no_github: list[str]
):
    assert client.get("/api/rules/repositories/nobody/repo").status_code == 404
    assert client.get("/api/rules/repositories/acme/svc?platform=gitlab").status_code == 404
    assert no_github == []


def test_never_synced_repository_shows_never(client: TestClient):
    detail = client.get("/api/rules/repositories/acme/svc").json()
    assert detail["freshness"]["status"] == "never" and detail["scopes"] == []


def test_enterprise_links_use_the_web_host(
    db: AppDatabase, client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    _sync(db, FakeReader(FILES))
    monkeypatch.setenv("MIRA_GITHUB_API_URL", "https://git.example.com/api/v3")
    detail = client.get("/api/rules/repositories/acme/svc").json()
    assert detail["scopes"][0]["sources"][0]["rules"][0]["url"].startswith(
        "https://git.example.com/acme/svc/blob/"
    )


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("post", "/api/rules/global", {"title": "t", "content": "c"}),
        ("put", "/api/rules/global/1", {"title": "t", "content": "c"}),
        ("delete", "/api/rules/global/1", None),
        ("patch", "/api/rules/global/1/toggle", None),
        ("post", "/api/repos/acme/svc/rules", {"title": "t", "content": "c"}),
        ("put", "/api/repos/acme/svc/rules/1", {"title": "t", "content": "c"}),
        ("delete", "/api/repos/acme/svc/rules/1", None),
        ("post", "/api/repos/acme/svc/context", {"title": "t", "content": "c"}),
        ("put", "/api/repos/acme/svc/context/1", {"title": "t", "content": "c"}),
        ("delete", "/api/repos/acme/svc/context/1", None),
    ],
)
def test_dashboard_rule_writes_are_gone(
    db: AppDatabase, client: TestClient, method: str, path: str, body: dict | None
):
    rule = db.upsert_global_rule("Kept", "Still applies until cutover.")
    kwargs = {"json": body} if body is not None else {}
    resp = getattr(client, method)(path, **kwargs)
    assert resp.status_code == 410
    assert "AGENTS.md" in resp.json()["detail"]
    assert [(r.id, r.enabled) for r in db.list_global_rules()] == [(rule.id, True)]


def test_existing_dashboard_rules_stay_readable(db: AppDatabase, client: TestClient):
    db.upsert_global_rule("Kept", "Still applies until cutover.")
    assert [r["title"] for r in client.get("/api/rules/global").json()] == ["Kept"]
    assert client.get("/api/repos/acme/svc/rules").json() == []


def test_learned_rule_management_is_unchanged(db: AppDatabase, client: TestClient):
    """Learned feedback and its approvals are not repository rule authoring."""
    resp = client.get("/api/learned-rules")
    assert resp.status_code == 200
    routes = {(r.path, m) for r in api.router.routes for m in getattr(r, "methods", ())}
    for route in (
        ("/api/learned-rules/{owner:path}/{repo}/{rule_id}/approve", "POST"),
        ("/api/learned-rules/{owner:path}/{repo}/{rule_id}/reject", "POST"),
        ("/api/learned-rules/{owner:path}/{repo}/{rule_id}/active", "PATCH"),
        ("/api/learned-rules/{owner:path}/{repo}", "POST"),
    ):
        assert route in routes


def test_rules_api_requires_sign_in(db: AppDatabase):
    app = FastAPI()
    app.add_middleware(AuthMiddleware, db=db)
    app.include_router(api.router)
    anonymous = TestClient(app)
    assert anonymous.get("/api/rules/repositories").status_code == 401
    assert anonymous.get("/api/rules/repositories/acme/svc").status_code == 401


# Captured before the ``no_github`` fixture replaces it, to seed snapshots.
_original_sync = mirror.sync_repo


def _sync(db: AppDatabase, reader: FakeReader) -> None:
    assert _original_sync("acme", "svc", db=db, reader=reader).status == "synced"
