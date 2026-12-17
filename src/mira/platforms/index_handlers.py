"""Platform-neutral indexing handlers (incremental push indexing)."""

from __future__ import annotations

import logging
import time
from typing import Any

from mira.config import load_config
from mira.core.repository_control import RepositoryKey, repository_work_allowed
from mira.index.indexer import IndexingCancelled, index_diff, index_repo
from mira.index.store import IndexStore
from mira.llm import create_llm
from mira.llm.kory import refuse_unrequested_seat
from mira.platforms.repository_work import webhook_work_allowed

logger = logging.getLogger(__name__)

_INCREMENTAL_FILE_CAP = 50  # Above this, queue a full re-index instead


def _get_app_db():
    """Get the app database instance. Lazy import to avoid circular deps."""
    from mira.dashboard.api import _app_db

    return _app_db


async def run_incremental_index(
    owner: str,
    repo: str,
    fetcher: Any,
    changed_paths: list[str],
    removed_paths: list[str],
    default_branch: str,
    platform: str = "github",
) -> None:
    """Platform-neutral push-indexing core, shared by GitHub and GitLab.

    Re-indexes changed files (or a full re-index past the file cap) using the
    given ``RepoFetcher`` and bumps the repo's last-indexed timestamp.
    """
    app_db = _get_app_db()
    key = RepositoryKey(platform, owner, repo)
    started = time.time()

    def cancelled() -> bool:
        return not webhook_work_allowed() or not repository_work_allowed(
            key, started_at=started, controls=app_db
        )

    if cancelled():
        return
    config = load_config()
    from mira.dashboard.models_config import llm_config_for

    # No requester owns a kory seat for push indexing.
    try:
        refuse_unrequested_seat(config.llm, "push indexing")
    except Exception as exc:
        logger.warning("Skipping incremental index for %s/%s: %s", owner, repo, exc)
        return

    llm = create_llm(llm_config_for("indexing", config.llm))
    store = IndexStore.open(owner, repo, platform=platform)

    total_affected = len(changed_paths) + len(removed_paths)
    try:
        if total_affected > _INCREMENTAL_FILE_CAP:
            count = await index_repo(
                owner=owner,
                repo=repo,
                config=config,
                store=store,
                llm=llm,
                branch=default_branch,
                fetcher=fetcher,
                cancel_check=cancelled,
                platform=platform,
            )
        else:
            count = await index_diff(
                owner=owner,
                repo=repo,
                config=config,
                store=store,
                llm=llm,
                changed_paths=changed_paths,
                removed_paths=removed_paths,
                branch=default_branch,
                fetcher=fetcher,
                cancel_check=cancelled,
                platform=platform,
            )
        total_files = len(store.all_paths())
    except IndexingCancelled:
        return
    finally:
        store.close()

    if count > 0 and not cancelled():
        try:
            app_db.set_repo_status(
                owner,
                repo,
                "ready",
                files_indexed=total_files,
                bump_last_indexed=True,
                platform=platform,
            )
        except Exception as exc:
            logger.warning("Failed to update repo status after push: %s", exc)

    logger.info("Incremental index for %s/%s: %d files", owner, repo, count)
