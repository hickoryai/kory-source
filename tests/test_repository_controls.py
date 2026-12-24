"""Repository controls preserve platform ownership across a disable and re-enable."""

import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from mira.auto_review.store import AutoReviewStore
from mira.core.repository_control import RepositoryKey
from mira.dashboard import api
from mira.dashboard.db import AppDatabase
from mira.dashboard.repository_scope import change_repository_control
from mira.dashboard.routers import repos
from mira.index.relationships import RelationshipStore
from mira.index.status import tracker
from mira.index.store import ExternalRef, FileSummary, IndexStore
from mira.registry import Registry, busy
from mira.registry.busy import RegistryBusy
from mira.registry.db import RegistryDB
from mira.registry.model import NotFound
from mira.registry.repository_scope import (
    AmbiguousRepository,
    ownership_transaction,
    try_exclude_writers,
)
from mira.review_api.store import ReviewJobStore
from tests.server_db import BACKENDS, SERVERS, app_database, fresh_database

RECORDS = {"github": "dec_000000000001", "gitlab": "dec_000000000002"}


@pytest.fixture
def installation(tmp_path, monkeypatch):
    db = AppDatabase(str(tmp_path / "_app.db"), admin_password="fixture")
    registry = Registry(RegistryDB(path=str(tmp_path / "registry.db")))
    monkeypatch.setattr(api, "_app_db", db)
    monkeypatch.setattr("mira.registry._registry", registry)
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    app = FastAPI()
    app.include_router(api.router)

    @app.middleware("http")
    async def user(request, call_next):
        request.state.user = SimpleNamespace(is_admin=request.headers.get("X-Fixture-Admin") == "1")
        return await call_next(request)

    for platform in ("github", "gitlab"):
        db.register_repo("example", "app", platform=platform)
        store = IndexStore.open("example", "app", platform=platform)
        store.record_review(
            pr_number=7,
            pr_title=f"{platform} fixture",
            pr_url="https://example.com/example/app/pull/7",
            comments_posted=0,
            blockers=0,
            warnings=0,
        )
        store.replace_manifest_packages(
            "packages.txt",
            [
                {
                    "name": f"fixture-{platform}",
                    "kind": "pip",
                    "version": "1.0",
                    "file_path": "packages.txt",
                    "is_dev": False,
                }
            ],
        )
        store.replace_vulnerabilities_for_package(
            f"fixture-{platform}",
            "PyPI",
            "1.0",
            [
                {
                    "cve_id": f"fixture-{platform}",
                    "summary": "",
                    "severity": "low",
                    "advisory_url": "",
                    "fixed_in": "",
                }
            ],
        )
        store.close()
        registry.db.execute(
            "INSERT INTO registry_decisions (id, title, repo, repo_platform) VALUES (?, ?, ?, ?)",
            (RECORDS[platform], platform, "example/app", platform),
        )
    with TestClient(app) as client:
        yield db, registry, client, tmp_path
    registry.db.close()
    db.close()


def set_enabled(client, platform, enabled, *, admin=True):
    return client.put(
        "/api/repos/example/app/enabled",
        headers={"X-Fixture-Admin": "1" if admin else "0"},
        json={"platform": platform, "enabled": enabled},
    )


@pytest.mark.parametrize(("selected", "twin"), [("github", "gitlab"), ("gitlab", "github")])
def test_disables_only_the_selected_platform(installation, selected, twin):
    db, registry, client, _ = installation
    assert set_enabled(client, selected, False, admin=False).status_code == 403
    assert client.get("/api/repos?include_disabled=true").status_code == 403
    assert set_enabled(client, selected, False).json() == {"enabled": False}
    assert [row["platform"] for row in client.get("/api/repos").json()] == [twin]
    inventory = client.get(
        "/api/repos?include_disabled=true", headers={"X-Fixture-Admin": "1"}
    ).json()
    assert {r["platform"]: r["enabled"] for r in inventory} == {selected: False, twin: True}
    for suffix in ("", "/files", "/reviews", "/vulnerabilities", "/blast-radius.svg"):
        assert client.get(f"/api/repos/example/app{suffix}?platform={selected}").status_code == 404
    assert [row["pr_title"] for row in client.get("/api/repos/example/app/reviews").json()] == [
        f"{twin} fixture"
    ]
    assert [r["title"] for r in registry.search("", limit=10)] == [twin]
    with pytest.raises(NotFound):
        registry.get_visible(RECORDS[selected], None)
    assert registry.get_visible(RECORDS[twin], None)["title"] == twin
    assert registry.decision_counts()["recorded"] == 1
    assert client.get("/api/stats").json()["review_stats"]["total_reviews"] == 1
    assert sum(bucket["reviews"] for bucket in client.get("/api/stats/timeseries").json()) == 1
    assert [event["platform"] for event in client.get("/api/activity").json()["events"]] == [twin]
    assert client.get(f"/api/activity/example/app/7?platform={selected}").status_code == 404
    assert client.get(f"/api/activity/example/app/7?platform={twin}").status_code == 200
    assert [hit["name"] for hit in client.get("/api/packages/search?limit=1").json()] == [
        f"fixture-{twin}"
    ]
    assert [item["platform"] for item in client.get("/api/vulnerabilities?limit=1").json()] == [
        twin
    ]
    assert client.get("/api/vulnerabilities/summary").json()["total"] == 1
    db.delete_repo("example", "app", platform=selected)
    db.register_repo("example", "app", platform=selected)
    assert not db.repository_control(RepositoryKey(selected, "example", "app")).enabled
    assert set_enabled(client, selected, True).json() == {"enabled": True}
    assert (
        client.get(f"/api/repos/example/app/reviews?platform={selected}").json()[0]["pr_title"]
        == f"{selected} fixture"
    )
    assert {r["title"] for r in registry.search("", limit=10)} == {selected, twin}


def test_ambiguity_leaves_control_and_indexing_unchanged(installation):
    db, registry, client, _ = installation
    registry.db.execute(
        "INSERT INTO registry_documents (id, title, repo) VALUES (?, ?, ?)",
        ("doc_fixture", "Fixture", "example/app"),
    )
    key = RepositoryKey("github", "example", "app")
    tracker.start(key.slug, platform=key.platform)
    try:
        result = set_enabled(client, "github", False)
        assert result.status_code == 409
        detail = result.json()["detail"]
        assert detail["record"] == "doc_fixture"
        assert detail["candidates"] == ["github", "gitlab"]
        assert db.repository_control(key).enabled
        assert not tracker.is_cancel_requested(key.slug, platform=key.platform)
    finally:
        tracker.complete(key.slug, 0, platform=key.platform)


def test_competing_controls_keep_an_ambiguous_repo_unchanged(installation):
    db, registry, _, directory = installation
    registry.db.execute(
        "INSERT INTO registry_work (id, title, repo) VALUES (?, ?, ?)",
        ("sample-2", "Fixture", "example/app"),
    )
    db.register_repo("example", "other")
    ambiguous = RepositoryKey("gitlab", "example", "app")
    unrelated = RepositoryKey("github", "example", "other")
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(change_repository_control, db, ambiguous, False, str(directory))
        second = pool.submit(change_repository_control, db, unrelated, False, str(directory))
        with pytest.raises(AmbiguousRepository):
            first.result()
        assert not second.result().enabled
    assert db.repository_control(ambiguous).enabled


def test_control_checks_both_ends_of_a_legacy_edge(installation):
    db, _, client, _ = installation
    db.register_repo("example", "source")
    edge_id = db.add_custom_edge("example/source", "example/app", "fixture", 1)
    response = client.put(
        "/api/repos/example/source/enabled",
        headers={"X-Fixture-Admin": "1"},
        json={"platform": "github", "enabled": False},
    )
    assert response.status_code == 409
    assert response.json()["detail"]["source"] == "custom_edges"
    assert "target" in response.json()["detail"]["record"]
    db.delete_custom_edge(edge_id)
    db.add_custom_edge("github:example/source", "gitlab:example/app", "fixture", 2)
    assert (
        client.put(
            "/api/repos/example/source/enabled",
            headers={"X-Fixture-Admin": "1"},
            json={"platform": "github", "enabled": False},
        ).status_code
        == 200
    )


def test_disabling_stops_queued_and_running_jobs_for_one_platform(installation, monkeypatch):
    db, _, client, _ = installation
    auto = AutoReviewStore(db)
    args = {
        "owner": "example",
        "repo": "app",
        "pr_number": 7,
        "head_sha": "a" * 40,
        "base_sha": "b" * 40,
        "installation_id": 1,
    }
    selected, _ = auto.enqueue(platform="github", **args)
    twin, _ = auto.enqueue(platform="gitlab", **args)
    jobs = ReviewJobStore(db)
    monkeypatch.setattr("mira.review_api.service.current", lambda: SimpleNamespace(store=jobs))
    review = jobs.create(
        principal="fixture",
        owner="example",
        repo="app",
        pr_number=7,
        head_sha=args["head_sha"],
        base_sha=args["base_sha"],
        max_queued=10,
    )
    assert review is not None
    claimed = jobs.claim_next(
        "fixture",
        lease_seconds=30,
        deadline_seconds=30,
        max_running=1,
        execution_mode="requester",
    )
    assert claimed is not None and claimed.id == review.id

    assert set_enabled(client, "github", False).status_code == 200
    assert auto.get(selected.id).state == "skipped"
    assert auto.get(twin.id).state == "queued"
    assert jobs.get(review.id).state == "interrupted"
    assert client.get(f"/api/reviews/{review.id}").status_code == 404
    assert set_enabled(client, "github", True).status_code == 200
    fresh, inserted = auto.enqueue(platform="github", revive_unposted=True, **args)
    assert inserted and fresh.id != selected.id
    assert auto.repository_allows(fresh)
    assert not auto.repository_allows(selected)


def test_github_contribution_totals_exclude_only_github_disable(installation):
    db, _, client, _ = installation
    contributor = db.upsert_contributor("github", "fixture")
    for repo in ("app", "other"):
        db.record_contribution(
            contributor.id,
            "example",
            repo,
            "commit",
            f"commit-{repo}",
            event_at=3600,
        )
    assert set_enabled(client, "gitlab", False).status_code == 200
    assert db.get_contributor_days(contributor.id, "1970-01-01", "1970-01-01")[0].total == 2
    assert set_enabled(client, "github", False).status_code == 200
    assert db.get_contributor_days(contributor.id, "1970-01-01", "1970-01-01")[0].total == 1
    assert db.aggregate_contributions(0, 7200)["commits"] == 1
    assert [row["repo"] for row in db.get_contributor_repo_breakdown(contributor.id)] == ["other"]


@pytest.mark.parametrize(("selected", "twin"), [("github", "gitlab"), ("gitlab", "github")])
def test_qualified_graph_references_stay_with_their_platform(installation, selected, twin):
    db, _, client, _ = installation
    db.register_repo("example", "source")
    store = IndexStore.open("example", "source")
    store.upsert_summary(
        FileSummary(
            path="main.go",
            language="go",
            summary="Fixture",
            external_refs=[
                ExternalRef("main.go", "git_url", f"https://{platform}.com/example/app")
                for platform in ("github", "gitlab")
            ],
        )
    )
    store.close()
    assert client.get("/api/stats").json()["total_edges"] == 2
    assert set_enabled(client, selected, False).status_code == 200
    edges = client.get("/api/relationships").json()["edges"]
    assert [(edge["source_repo"], edge["target_repo"]) for edge in edges] == [
        ("example/source", f"{twin}:example/app"),
    ]
    assert client.get(f"/api/relationships/example/app?platform={selected}").status_code == 404
    blast = client.get(f"/api/repos/example/app/blast-radius?platform={twin}").json()
    assert [ref["target"] for ref in blast["cross_repo"][0]["files"]] == [
        f"https://{twin}.com/example/app",
    ]
    assert client.get("/api/stats").json()["total_edges"] == 1


@pytest.mark.parametrize("backend", BACKENDS)
def test_catalog_transactions_and_visible_heatmaps_on_each_backend(tmp_path, backend):
    with app_database(backend, str(tmp_path / "app.db")) as db:
        db.register_repo("example", "one")
        db.register_repo("example", "two")
        contributor = db.upsert_contributor("github", "fixture")
        for name in ("one", "two"):
            db.record_contribution(
                contributor.id,
                "example",
                name,
                "commit",
                f"commit-{name}",
                event_at=86_399,
            )
        key = RepositoryKey("github", "example", "one")
        with db.repository_transaction() as execute:
            db.write_repository_control(execute, key, False, 1)
        assert not db.repository_control(key).enabled
        cells = db.get_contributor_days(contributor.id, "1970-01-01", "1970-01-01")
        assert [(cell.day, cell.commits, cell.total) for cell in cells] == [("1970-01-01", 1, 1)]


def test_unqualified_graph_label_follows_dashboard_platform_order(installation):
    db, _, _, directory = installation
    db.register_repo("example", "app", platform="forgejo")
    IndexStore.open("example", "app", platform="forgejo").close()
    graph = RelationshipStore(str(directory), app_db=db)
    try:
        assert graph.repo_label("example", "app") == "github:example/app"
        assert graph.repo_label("example", "app", "forgejo") == "forgejo:example/app"
    finally:
        graph.close()


def test_qualified_learned_rule_action_updates_only_its_index(installation):
    _, _, client, _ = installation
    rule_ids = {}
    for platform in ("github", "gitlab"):
        store = IndexStore.open("example", "app", platform=platform)
        rule_ids[platform] = store.create_learned_rule(platform, "other", status="pending").id
        store.close()
    response = client.post(
        f"/api/learned-rules/example/app/{rule_ids['gitlab']}/approve?platform=gitlab",
        headers={"X-Fixture-Admin": "1"},
    )
    assert response.status_code == 200
    for platform, expected in (("github", "pending"), ("gitlab", "approved")):
        store = IndexStore.open("example", "app", platform=platform)
        assert store.get_learned_rule(rule_ids[platform]).status == expected
        store.close()


def test_path_anchors_match_only_the_requested_platform(installation):
    _, registry, _, _ = installation
    for platform, record_id in RECORDS.items():
        registry.db.execute(
            "INSERT INTO registry_anchors (object_id, repo, path, repo_platform) VALUES (?, ?, ?, ?)",
            (record_id, "example/app", "main.py", platform),
        )
    assert registry.objects_on_paths("example/app", ["main.py"], platform="github") == [
        RECORDS["github"],
    ]
    assert registry.objects_on_paths("example/app", ["main.py"], platform="gitlab") == [
        RECORDS["gitlab"],
    ]


def test_empty_repo_anchors_respect_platform_tags(installation):
    _, registry, _, _ = installation
    rows = (
        (RECORDS["github"], "", "github"),
        (RECORDS["gitlab"], "", "gitlab"),
        ("global-object", "", ""),
        ("unbound-object", "example/app", ""),
    )
    for object_id, repo, platform in rows:
        registry.db.execute(
            "INSERT INTO registry_anchors (object_id, repo, path, repo_platform) VALUES (?, ?, ?, ?)",
            (object_id, repo, "shared.py", platform),
        )
    found = registry.objects_on_paths("example/app", ["shared.py"], platform="github")
    assert RECORDS["github"] in found
    assert "global-object" in found
    assert RECORDS["gitlab"] not in found
    # The slug is registered on more than one platform, so an untagged
    # repo-bound anchor cannot be attributed to GitHub.
    assert "unbound-object" not in found


@pytest.fixture(params=SERVERS)
def shared_registry(request, installation, monkeypatch):
    """The same installation with its registry on a server, and an import job beside it."""
    db, _, client, _ = installation
    db.register_repo("example", "alone")
    with fresh_database(request.param) as url:
        registry = Registry(RegistryDB(url=url))
        registry.db.limit_lock_waits(0.5)
        job = RegistryDB(url=url, migrate_schema=False)
        monkeypatch.setattr("mira.registry._registry", registry)
        try:
            yield db, registry, client, job
        finally:
            job.close()
            registry.db.close()


def _switch(client, enabled):
    return client.put(
        "/api/repos/example/alone/enabled",
        headers={"X-Fixture-Admin": "1"},
        json={"platform": "github", "enabled": enabled},
    )


def test_a_switch_waits_for_an_import_and_holds_nothing_meanwhile(shared_registry):
    db, registry, client, job = shared_registry
    key = RepositoryKey("github", "example", "alone")
    held, release = Event(), Event()

    def write():
        with ownership_transaction(job):
            held.set()
            release.wait(30)

    with ThreadPoolExecutor(2) as pool:
        importing = pool.submit(write)
        try:
            assert held.wait(10)
            switching = pool.submit(_switch, client, False)
            for _ in range(5):
                time.sleep(0.2)
                started = time.monotonic()
                registry.db.execute("SELECT 1")
                db.register_repo("example", "app")  # takes the lock every catalog change takes
                if registry.db.postgres:  # writers share the lock there
                    with ownership_transaction(registry.db):
                        pass
                assert time.monotonic() - started < 1
            assert not switching.done()
            assert db.repository_control(key).enabled
        finally:
            release.set()
        assert switching.result(10).json() == {"enabled": False}
        importing.result(10)
    assert not db.repository_control(key).enabled


@pytest.mark.parametrize("lock", ["this release", "former release"])
def test_a_switch_and_a_writer_exclude_each_other(shared_registry, lock):
    _, registry, _, job = shared_registry
    keys = {"this release": 1282_5023, "former release": 1282_5022}
    with job.transaction():
        job.execute("SELECT pg_advisory_xact_lock_shared(?)", (keys[lock],))
        with try_exclude_writers(registry.db) as alone:
            assert not alone
    with try_exclude_writers(job) as alone, busy.patience(0):
        assert alone
        with pytest.raises(RegistryBusy), ownership_transaction(registry.db):
            pytest.fail("wrote during a switch")


async def test_a_switch_whose_request_ended_changes_nothing(shared_registry):
    db, _, _, job = shared_registry

    async def ended():
        return True

    request = SimpleNamespace(
        state=SimpleNamespace(user=SimpleNamespace(is_admin=True)), is_disconnected=ended
    )
    body = repos.RepositoryEnabledUpdate(platform="github", enabled=False)
    with ownership_transaction(job), pytest.raises(HTTPException):
        await repos.set_repo_enabled("example", "alone", body, request)
    assert db.repository_control(RepositoryKey("github", "example", "alone")).enabled
