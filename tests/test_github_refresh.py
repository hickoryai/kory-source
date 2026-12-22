"""Installation recovery and isolation of GitHub scans from interactive requests."""

import asyncio
import threading
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from mira.dashboard import api
from mira.dashboard.routers.admin import get_setup_status
from mira.platforms.github import refresh, webhook
from mira.platforms.github.auth import GitHubAppAuth
from mira.registry import Actor, install, mcp, set_registry
from mira.registry.db import RegistryDB
from mira.registry.service import Registry
from tests.server_db import BACKENDS, app_database


@pytest.fixture(params=BACKENDS)
def db(request, tmp_path, monkeypatch):
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    with app_database(request.param, "") as database:
        monkeypatch.setattr(api, "_app_db", database)
        yield database


@pytest.fixture
def auth():
    auth = AsyncMock()
    auth.list_installations.return_value = [{"id": 1}]
    auth.list_installation_repos.return_value = [
        {"full_name": "example/code", "private": False, "default_branch": "trunk"}
    ]
    return auth


@pytest.mark.asyncio
async def test_periodic_recovery_and_restart(db, auth, monkeypatch):
    clock = [1_800_000_000]
    monkeypatch.setattr(refresh, "time", MagicMock(time=lambda: clock[0]))
    fetcher = AsyncMock()
    fetcher.repo_tree.return_value = ["example.py"]
    monkeypatch.setattr(webhook, "make_fetcher", lambda *a: fetcher)
    monkeypatch.setattr(webhook, "_queue_initial_index", MagicMock())
    for _ in range(3):
        assert get_setup_status()["repo_count"] == 0
    auth.list_installations.assert_not_called()
    await webhook.backfill_missing_indexes(auth, startup=False)
    await asyncio.gather(*refresh._tasks)
    assert get_setup_status()["repo_count"] == 1
    assert db.get_repo("example", "code").file_count_estimate == 1
    assert await refresh.discover(auth, True) is None
    auth.list_installations.assert_awaited_once()
    clock[0] += refresh.interval()
    await refresh.discover(auth, True)
    await refresh.drain(auth)
    fetcher.repo_tree.assert_awaited_once_with("example", "code", "trunk")
    auth.list_installation_repos.return_value[0]["default_branch"] = "next"
    await refresh.discover(auth, False)
    fetcher.repo_tree.side_effect = RuntimeError("failed tree")
    await refresh.drain(auth)
    assert db.get_repo("example", "code").file_count_estimate == 1
    fetcher.repo_tree.side_effect = None
    fetcher.repo_tree.return_value = []
    clock[0] += refresh.interval()
    await refresh.drain(auth)
    await refresh.drain(auth)
    assert db.get_repo("example", "code").file_count_estimate == 0
    assert fetcher.repo_tree.await_count == 3
    monkeypatch.setattr(refresh, "_rules", lambda: "updated")
    await refresh.discover(auth, False)
    await refresh.drain(auth)
    assert fetcher.repo_tree.await_count == 4


@pytest.mark.asyncio
async def test_incomplete_snapshot_never_prunes_and_uninstall_survives(db, auth):
    db.register_repo("example", "old", 1)
    db.register_repo("other", "untouched", 2)
    db.set_repo_visibility("other", "untouched", False)
    auth.list_installations.return_value.append({"id": 2})
    auth.list_installation_repos.side_effect = [
        auth.list_installation_repos.return_value,
        OSError(),
    ]
    result = await refresh.discover(auth, False)
    assert result["removed"] == 0
    assert db.get_repo("example", "old")
    assert db.get_repo("example", "code")
    assert not db.get_repo("other", "untouched").private
    assert not db.list_pending_uninstalls()
    await refresh.remove_event(1, "example", [])
    auth.list_installation_repos.side_effect = [
        auth.list_installation_repos.return_value,
        [{"full_name": "other/untouched", "private": False}],
    ]
    await refresh.discover(auth, False)
    assert db.get_repo("example", "old").private
    assert db.list_pending_uninstalls() == [(1, "example")]


@pytest.mark.asyncio
@pytest.mark.parametrize("repos", [False, True])
async def test_broken_second_page_is_an_error(monkeypatch, repos):
    auth = GitHubAppAuth("1", "unused")
    monkeypatch.setattr(auth, "_generate_jwt", lambda: "unused")
    monkeypatch.setattr(auth, "get_installation_token", AsyncMock(return_value="unused"))
    page = (
        {"total_count": 2, "repositories": [{"full_name": "example/code"}]}
        if repos
        else [{"id": 1}]
    )
    req = httpx.Request("GET", "https://example.invalid")
    get = AsyncMock(
        side_effect=[
            httpx.Response(
                200,
                request=req,
                json=page,
                headers={"link": '<https://example.invalid/next>; rel="next"'},
            ),
            httpx.Response(503, request=req),
        ]
    )
    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    with pytest.raises(httpx.HTTPStatusError):
        await (auth.list_installation_repos(1) if repos else auth.list_installations())
    assert get.await_count == 2


@pytest.mark.asyncio
async def test_reads_finish_during_scan_and_newer_change_wins(db, auth, tmp_path, monkeypatch):
    started, release = threading.Event(), threading.Event()
    loop_thread = threading.get_ident()
    branches = []

    async def tree(owner, repo, branch):
        assert threading.get_ident() != loop_thread
        branches.append(branch)
        if branch == "trunk":
            started.set()
            assert release.wait(8)
            return ["first.py"]
        return ["first.py", "second.py"]

    fetcher = MagicMock(repo_tree=tree)
    monkeypatch.setattr(webhook, "make_fetcher", lambda *a: fetcher)
    reg = Registry(RegistryDB(path=str(tmp_path / "registry.db")), judge=None)
    set_registry(reg)
    app = FastAPI()

    @app.middleware("http")
    async def user(request, call_next):
        request.state.user = type("User", (), {"username": "reader", "is_admin": True})()
        return await call_next(request)

    install(app)
    actor = Actor("agent", "example-agent", "example-model")
    work = await reg.put_work({"ticket": "EX-1", "title": "Example", "scope": "org"}, actor)
    await refresh.run_worker(refresh.discover, auth, True)
    scan = asyncio.create_task(refresh.run_worker(refresh.drain, auth, pool=refresh._counts))
    try:
        assert await asyncio.to_thread(started.wait, 3)
        # Simulate another replica checking the same database.
        await refresh.drain(auth)
        assert branches == ["trunk"]
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            paths = ["work", "work-counts", "objects?kind=decision", "decision-counts", "anchors"]
            async with asyncio.timeout(3):
                *responses, context = await asyncio.gather(
                    *(client.get("/api/registry/" + path) for path in paths),
                    mcp.call_tool("get_context", {"work_id": work["id"]}, actor),
                )
            assert all(response.status_code == 200 for response in responses)
            assert context and not scan.done()
        auth.list_installation_repos.return_value[0]["default_branch"] = "next"
        await refresh.run_worker(refresh.discover, auth, False)
    finally:
        release.set()
        await scan
        set_registry(None)
        reg.db.close()
    assert branches == ["trunk", "next"]
    assert db.get_repo("example", "code").file_count_estimate == 2


def test_simultaneous_control_reads_keep_disabled_repos_hidden(db):
    from concurrent.futures import ThreadPoolExecutor

    from mira.core.repository_control import RepositoryKey

    key = RepositoryKey("github", "example", "private")
    with db.repository_transaction() as execute:
        db.write_repository_control(execute, key, False, 1)

    def read():
        for _ in range(100):
            assert key in db.disabled_repository_keys()

    with ThreadPoolExecutor(8) as pool:
        tasks = [pool.submit(read) for _ in range(8)]
        for task in tasks:
            task.result(timeout=10)


@pytest.mark.asyncio
async def test_periodic_check_recovers_missed_uninstall_only_once(db, auth, monkeypatch):
    from unittest.mock import patch

    monkeypatch.setattr(webhook, "_queue_initial_index", MagicMock())
    monkeypatch.setattr(refresh, "wake_counts", MagicMock())
    clock = [1_800_000_000]
    monkeypatch.setattr(refresh, "time", MagicMock(time=lambda: clock[0]))

    async def advance(seconds):
        assert seconds == 900
        clock[0] += seconds
        if auth.list_installations.await_count == 1:
            auth.list_installations.return_value = []
        elif auth.list_installations.await_count == 2:
            assert db.list_pending_uninstalls() == [(1, "example")]
            db.remove_pending_uninstall(1)
        else:
            raise asyncio.CancelledError

    monkeypatch.delenv("MIRA_GITHUB_SYNC_SECONDS", raising=False)
    with (
        patch.object(
            refresh,
            "asyncio",
            MagicMock(wraps=asyncio, sleep=advance, CancelledError=asyncio.CancelledError),
        ),
        pytest.raises(asyncio.CancelledError),
    ):
        await refresh.sync_installations(auth, webhook.backfill_missing_indexes)
    assert not db.list_pending_uninstalls()
    assert db.get_repo("example", "code").private


@pytest.mark.asyncio
async def test_batched_filter_matches_original_globs():
    import os
    from fnmatch import fnmatch

    from mira.core.file_types import is_indexable_path
    from mira.index.indexer import _SKIP_PATTERNS, indexable_paths

    paths = [f"src/{i}/module.py" for i in range(512)]
    paths += [
        "a/b/ignore.py",
        "a/sub/generated.py",
        "src/a.ts",
        "src/v1.js",
        "logo.png",
        "pkg/node_modules/main.js",
        "vendor/config.json",
        "foo.min.js",
        "a/b/Dockerfile",
    ]
    exclusions = ["ignore.py", "*/sub/*", "src/[ab].ts", "v?.js", "src/1*/*"]
    expected = [
        p
        for p in paths
        if is_indexable_path(os.path.basename(p))
        and not any(
            fnmatch(p, pat) or fnmatch(os.path.basename(p), pat)
            for pat in _SKIP_PATTERNS + exclusions
        )
    ]
    assert await indexable_paths(paths, exclusions) == expected


@pytest.mark.asyncio
async def test_restart_heals_interrupted_index_during_inventory_lease(db, auth, monkeypatch):
    db.register_repo("example", "code", 1)
    db.set_repo_status("example", "code", "indexing")
    db.set_setting(refresh._LEASE, str(refresh.time.time() + 900))
    enqueue = MagicMock()
    monkeypatch.setattr(webhook, "_queue_initial_index", enqueue)
    monkeypatch.setattr(refresh, "wake_counts", MagicMock())
    await webhook.backfill_missing_indexes(auth)
    auth.list_installations.assert_not_awaited()
    assert db.get_repo("example", "code").status == "pending"
    enqueue.assert_called_once_with(None)


@pytest.mark.asyncio
async def test_last_repo_removed_only_for_complete_active_installation(db, auth):
    db.register_repo("example", "gone", 1)
    db.register_repo("other", "keep", 2)
    db.add_pending_uninstall(2, "other")
    auth.list_installations.return_value.append({"id": 2})
    auth.list_installation_repos.return_value = []
    result = await refresh.discover(auth, scheduled=False)
    assert result == {"synced": 0, "removed": 1, "installations_reachable": True}
    assert db.get_repo("example", "gone") is None
    assert db.get_repo("other", "keep") is not None
    assert db.list_pending_uninstalls() == [(2, "other")]


@pytest.mark.asyncio
async def test_push_returns_while_initial_index_occupies_worker(auth, monkeypatch):
    release = threading.Event()
    occupied = threading.Event()

    async def initial():
        occupied.set()
        assert release.wait(5)

    push = AsyncMock()
    monkeypatch.setattr(webhook, "_push_index", push)
    job = asyncio.create_task(refresh.run_worker(initial, pool=refresh.index_worker))
    try:
        assert await asyncio.to_thread(occupied.wait, 2)
        await asyncio.wait_for(webhook.handle_push_index({}, auth, "bot"), timeout=1)
        push.assert_not_awaited()
        assert not job.done()
    finally:
        release.set()
        await asyncio.gather(job, *webhook._INDEX_TASKS)
    push.assert_awaited_once_with({}, auth)


@pytest.mark.asyncio
async def test_failed_push_survives_another_push_and_restarts_without_new_delivery(
    db, auth, monkeypatch
):
    db.register_repo("example", "code", 1)
    db.set_repo_status("example", "code", "ready")
    payload = {
        "repository": {"owner": {"login": "example"}, "name": "code"},
        "ref": "refs/heads/trunk",
        "installation": {"id": 1},
    }

    def pending():
        with db.repository_transaction() as execute:
            return execute("SELECT owner, repo, pushed_ref FROM github_pending_pushes").fetchall()

    mock = AsyncMock(side_effect=[RuntimeError("worker failed"), None])
    monkeypatch.setattr(webhook, "_push_index", mock)
    await webhook.handle_push_index(payload, auth, "bot")
    assert pending() == [("example", "code", "refs/heads/trunk")]
    with pytest.raises(RuntimeError, match="worker failed"):
        await asyncio.gather(*webhook._INDEX_TASKS)
    await webhook.handle_push_index(payload, auth, "bot")
    await asyncio.gather(*webhook._INDEX_TASKS)
    assert pending() == [("example", "code", "refs/heads/trunk")]
    enqueue = MagicMock()
    monkeypatch.setattr(webhook, "_queue_initial_index", enqueue)
    monkeypatch.setattr(refresh, "wake_counts", MagicMock())
    await webhook.backfill_missing_indexes(auth)
    assert not pending()
    assert db.get_repo("example", "code").status == "pending"
    enqueue.assert_called_once_with(None)


def test_push_recovery_preserves_disable_and_uninstall(db):
    from mira.core.repository_control import RepositoryKey

    for repo in ["disabled", "uninstalled"]:
        db.register_repo("example", repo, 1 if repo == "disabled" else 2)
        db.set_repo_status("example", repo, "ready")
        assert refresh.remember_push(
            {"repository": {"owner": {"login": "example"}, "name": repo}, "ref": "refs/heads/trunk"}
        )
    with db.repository_transaction() as execute:
        db.write_repository_control(
            execute, RepositoryKey("github", "example", "disabled"), False, 1
        )
    db.add_pending_uninstall(2, "example")
    refresh.recover_pushes(db)
    assert db.get_repo("example", "disabled").status == "ready"
    assert db.get_repo("example", "uninstalled").status == "ready"
    with db.repository_transaction() as execute:
        assert execute("SELECT repo FROM github_pending_pushes").fetchall() == [("uninstalled",)]
    db.remove_pending_uninstall(2)
    refresh.recover_pushes(db)
    assert db.get_repo("example", "uninstalled").status == "pending"


def test_restart_requeues_indexing_after_enable(db):
    from mira.core.repository_control import RepositoryKey

    db.register_repo("example", "code", 1)
    db.set_repo_status("example", "code", "indexing")
    assert refresh.remember_push({"repository": {"owner": {"login": "example"}, "name": "code"}})
    with db.repository_transaction() as execute:
        db.write_repository_control(execute, RepositoryKey("github", "example", "code"), True, 2)
    refresh.recover_pushes(db)
    assert db.get_repo("example", "code").status == "pending"


@pytest.mark.asyncio
async def test_truncated_tree_walks_complete_snapshot(monkeypatch):
    from mira.platforms.fetch import GitHubRepoFetcher

    pages = [
        {"truncated": True, "sha": "a" * 40, "tree": [{"type": "blob", "path": "partial.py"}]},
        {
            "tree": [
                {"type": "blob", "path": "a.py"},
                {"type": "tree", "path": "src", "sha": "b" * 40},
                {"type": "tree", "path": "lib", "sha": "b" * 40},
            ]
        },
        {"tree": [{"type": "blob", "path": "b.py"}]},
    ]

    async def get(client, url, **kwargs):
        assert url.rsplit("/", 1)[1] == ["b" * 40, "a" * 40, "main?recursive=1"][len(pages) - 1]
        return httpx.Response(200, request=httpx.Request("GET", url), json=pages.pop(0))

    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    assert await GitHubRepoFetcher("unused").repo_tree("example", "code", "main") == [
        "a.py",
        "lib/b.py",
        "src/b.py",
    ]
    assert not pages


@pytest.mark.asyncio
async def test_truncated_directory_keeps_estimate_until_a_new_push(db, auth, monkeypatch):
    from mira.platforms.fetch import IncompleteTreeError

    fetcher = AsyncMock()
    fetcher.repo_tree.side_effect = [IncompleteTreeError(), ["new.py"]]
    monkeypatch.setattr(webhook, "make_fetcher", lambda *a: fetcher)
    await refresh.discover(auth, False)
    db.set_repo_file_count("example", "code", 12)
    await refresh.drain(auth)
    await refresh.drain(auth)
    assert fetcher.repo_tree.await_count == 1
    assert db.get_repo("example", "code").file_count_estimate == 12
    auth.list_installation_repos.return_value[0]["pushed_at"] = "later"
    await refresh.discover(auth, False)
    await refresh.drain(auth)
    assert db.get_repo("example", "code").file_count_estimate == 1


@pytest.mark.asyncio
async def test_cancel_joins_active_worker():
    started, release, finished = threading.Event(), threading.Event(), threading.Event()

    async def job():
        started.set()
        assert release.wait(5)
        finished.set()

    task = asyncio.create_task(refresh.run_worker(job))
    try:
        assert await asyncio.to_thread(started.wait, 2)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert finished.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize("sha", [None, "../invalid", "a" * 40])
async def test_tree_fallback_rejects_invalid_sha_or_oversized_directory(monkeypatch, sha):
    from mira.platforms import fetch

    pages = [
        {"truncated": True, "sha": sha},
        {"tree": [{"type": "blob", "path": str(i)} for i in range(3)]},
    ]

    async def get(client, url, **kwargs):
        if len(pages) == 1:
            assert sha == "a" * 40
        return httpx.Response(200, request=httpx.Request("GET", url), json=pages.pop(0))

    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    monkeypatch.setattr(fetch, "_TREE_WALK_LIMIT", 2)
    with pytest.raises(fetch.IncompleteTreeError):
        await fetch.GitHubRepoFetcher("unused").repo_tree("example", "code", "main")
    assert len(pages) == (0 if sha == "a" * 40 else 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["before", "during", "network"])
async def test_tree_deadline_is_terminal_but_network_timeout_retries(monkeypatch, scenario):
    from mira.platforms import fetch

    async def get(client, url, **kwargs):
        if url.endswith("?recursive=1"):
            return httpx.Response(
                200, request=httpx.Request("GET", url), json={"truncated": True, "sha": "a" * 40}
            )
        assert scenario != "before"
        if scenario == "network":
            raise httpx.ReadTimeout("request timed out")
        return await asyncio.Event().wait()

    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    monkeypatch.setattr(
        fetch, "_TREE_WALK_SECONDS", {"before": 0, "during": 0.02, "network": 5}[scenario]
    )
    expected = httpx.ReadTimeout if scenario == "network" else fetch.IncompleteTreeError
    with pytest.raises(expected):
        await fetch.GitHubRepoFetcher("unused").repo_tree("example", "code", "main")
