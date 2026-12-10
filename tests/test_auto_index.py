"""Every connected repository indexes on its own: new installations and
added repos start a first index, and repos left pending start one at server
start. Ready and already-indexing repos never get a second index."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from mira.dashboard import api
from mira.dashboard.db import AppDatabase
from mira.platforms.github import webhook


@pytest.fixture
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AppDatabase:
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    db = AppDatabase(url="", admin_password="admin")
    monkeypatch.setattr(api, "_app_db", db)
    return db


@pytest.fixture
def index_repo() -> Iterator[AsyncMock]:
    """Replace the LLM-backed indexer; everything else is the real job path."""

    async def _index(**_: Any) -> int:
        await asyncio.sleep(0)  # let overlapping runs interleave
        return 1

    mock = AsyncMock(side_effect=_index)
    with (
        patch("mira.index.indexer.index_repo", new=mock),
        patch("mira.config.load_config", return_value=MagicMock()),
        patch("mira.dashboard.models_config.llm_config_for", return_value=MagicMock()),
        patch("mira.llm.create_llm", return_value=MagicMock()),
        patch("mira.platforms.fetch.make_fetcher", return_value=MagicMock()),
        patch("mira.outbound_webhooks.dispatch_event", new=AsyncMock()),
    ):
        yield mock


async def _drain() -> None:
    while webhook._INDEX_TASKS:
        await asyncio.gather(*list(webhook._INDEX_TASKS))


def _no_side_tasks() -> Any:
    return patch.multiple(
        webhook,
        _count_files_for_repos=AsyncMock(),
        _schedule_contributor_backfill=MagicMock(),
    )


def _indexed(mock: AsyncMock) -> list[tuple[str, str]]:
    return [(c.kwargs["owner"], c.kwargs["repo"]) for c in mock.await_args_list]


@pytest.mark.asyncio
async def test_new_installation_queues_indexing(db: AppDatabase, index_repo: AsyncMock) -> None:
    payload = {
        "installation": {"id": 7},
        "repositories": [{"full_name": "acme/web", "private": True}],
    }
    with _no_side_tasks():
        await webhook.handle_installation(payload, MagicMock(), "bot")
        await _drain()

    assert _indexed(index_repo) == [("acme", "web")]
    record = db.get_repo("acme", "web")
    assert record is not None and record.status == "ready"


@pytest.mark.asyncio
async def test_repos_added_queues_indexing(db: AppDatabase, index_repo: AsyncMock) -> None:
    payload = {
        "installation": {"id": 7},
        "repositories_added": [{"full_name": "acme/api", "private": False}],
    }
    with _no_side_tasks():
        await webhook.handle_repos_added(payload, MagicMock(), "bot")
        await _drain()

    assert _indexed(index_repo) == [("acme", "api")]


@pytest.mark.asyncio
async def test_installation_only_indexes_its_own_repos(
    db: AppDatabase, index_repo: AsyncMock
) -> None:
    # A repo the admin opted out of in setup stays out, and an unrelated
    # pending repo waits for the startup pass rather than riding along.
    db.register_repo("acme", "skipped", installation_id=7)
    db.set_repo_index_mode("acme", "skipped", "none")
    db.register_repo("other", "repo", installation_id=8)
    payload = {
        "installation": {"id": 7},
        "repositories": [{"full_name": "acme/web"}, {"full_name": "acme/skipped"}],
    }
    with _no_side_tasks():
        await webhook.handle_installation(payload, MagicMock(), "bot")
        await _drain()

    assert _indexed(index_repo) == [("acme", "web")]


@pytest.mark.asyncio
async def test_startup_indexes_pending_repo_once_and_skips_ready(
    db: AppDatabase, index_repo: AsyncMock
) -> None:
    db.register_repo("acme", "waiting", installation_id=7)
    db.register_repo("acme", "done", installation_id=7)
    db.set_repo_status("acme", "done", "ready", files_indexed=3)

    auth = AsyncMock()
    auth.list_installations.return_value = [{"id": 7}]
    auth.list_installation_repos.return_value = [
        {"full_name": "acme/waiting", "private": False},
        {"full_name": "acme/done", "private": False},
    ]
    with _no_side_tasks():
        await webhook.backfill_missing_indexes(auth)
        await _drain()

    assert _indexed(index_repo) == [("acme", "waiting")]
    done = db.get_repo("acme", "done")
    assert done is not None and done.status == "ready" and done.files_indexed == 3


@pytest.mark.asyncio
async def test_startup_heals_crashed_indexing_then_reindexes(
    db: AppDatabase, index_repo: AsyncMock
) -> None:
    # A row left 'indexing' by a crash with an empty store is demoted to
    # pending by the heal, then gets exactly one new index.
    db.register_repo("acme", "crashed", installation_id=7)
    db.set_repo_status("acme", "crashed", "indexing")

    auth = AsyncMock()
    auth.list_installations.return_value = []
    with _no_side_tasks():
        await webhook.backfill_missing_indexes(auth)
        await _drain()

    assert _indexed(index_repo) == [("acme", "crashed")]


@pytest.mark.asyncio
async def test_overlapping_runs_index_a_repo_once(db: AppDatabase, index_repo: AsyncMock) -> None:
    # Startup pass and an installation webhook racing on the same repo.
    db.register_repo("acme", "web", installation_id=7)
    db.register_repo("acme", "api", installation_id=7)

    await asyncio.gather(
        api._run_initial_indexing("full"),
        api._run_initial_indexing("full", only={("github", "acme", "web")}),
    )

    assert sorted(_indexed(index_repo)) == [("acme", "api"), ("acme", "web")]


@pytest.mark.asyncio
async def test_repo_indexing_from_index_button_is_not_restarted(
    db: AppDatabase, index_repo: AsyncMock
) -> None:
    from mira.index.status import tracker

    db.register_repo("acme", "busy", installation_id=7)
    tracker.start("acme/busy")
    try:
        await api._run_initial_indexing("full")
    finally:
        tracker.complete("acme/busy", 0)

    assert index_repo.await_count == 0


@pytest.mark.asyncio
async def test_github_token_resolved_per_installation(
    db: AppDatabase, index_repo: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("GITHUB_TOKEN")
    monkeypatch.setenv("MIRA_GITHUB_APP_ID", "1")
    monkeypatch.setenv("MIRA_GITHUB_PRIVATE_KEY", "key")
    db.register_repo("acme", "web", installation_id=7)
    db.register_repo("other", "lib", installation_id=8)

    auth = AsyncMock()
    auth.get_installation_token.side_effect = lambda inst: f"tok-{inst}"
    with (
        patch("mira.platforms.github.auth.GitHubAppAuth", return_value=auth),
        patch("mira.platforms.fetch.make_fetcher") as make_fetcher,
    ):
        await api._run_initial_indexing("full")

    tokens = sorted(c.args[1] for c in make_fetcher.call_args_list)
    assert tokens == ["tok-7", "tok-8"]


@pytest.mark.asyncio
async def test_github_token_requested_per_repo_so_expiry_is_honored(
    db: AppDatabase, index_repo: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    # GitHubAppAuth caches tokens with their expiry; the run must ask it for
    # each repo, so a long batch never reuses a token that has expired, and
    # one failed mint does not skip the installation's other repos.
    monkeypatch.delenv("GITHUB_TOKEN")
    monkeypatch.setenv("MIRA_GITHUB_APP_ID", "1")
    monkeypatch.setenv("MIRA_GITHUB_PRIVATE_KEY", "key")
    db.register_repo("acme", "a", installation_id=7)
    db.register_repo("acme", "b", installation_id=7)
    db.register_repo("acme", "c", installation_id=7)

    auth = AsyncMock()
    auth.get_installation_token.side_effect = [RuntimeError("transient"), "tok-2", "tok-3"]
    with (
        patch("mira.platforms.github.auth.GitHubAppAuth", return_value=auth),
        patch("mira.platforms.fetch.make_fetcher") as make_fetcher,
    ):
        await api._run_initial_indexing("full")

    assert auth.get_installation_token.await_count == 3
    assert [c.args[1] for c in make_fetcher.call_args_list] == ["tok-2", "tok-3"]
