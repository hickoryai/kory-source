"""Dashboard routes for symbol anchors and index freshness."""

from __future__ import annotations

import logging
import os
from datetime import UTC, datetime

from fastapi import HTTPException, Request

from mira.core.repository_control import RepositoryControl, RepositoryKey, repository_work_allowed
from mira.dashboard.api import (
    AnchorModel,
    AnchorsResponse,
    RepoFreshnessModel,
    _get_index_dir,
    _require_admin,
    router,
)
from mira.dashboard.repository_scope import open_visible_store
from mira.db.url import is_server
from mira.index.anchors import confirm_anchor, retire_anchor
from mira.index.store import IndexStore, _iter_repo_dbs

logger = logging.getLogger(__name__)


def _iso(epoch: float) -> str | None:
    if not epoch:
        return None
    return datetime.fromtimestamp(epoch, tz=UTC).isoformat()


def _anchor_model(owner: str, repo: str, anchor) -> AnchorModel:
    return AnchorModel(
        id=anchor.id,
        owner=owner,
        repo=repo,
        symbol_kind=anchor.symbol_kind,
        qualified_name=anchor.qualified_name,
        path=anchor.path,
        resolution_status=anchor.resolution_status,
        last_resolved_commit=anchor.last_resolved_commit,
        proposal_path=anchor.proposal_path,
        proposal_qualified_name=anchor.proposal_qualified_name,
        proposal_score=anchor.proposal_score,
        proposal_reason=anchor.proposal_reason,
    )


@router.get("/api/anchors", response_model=AnchorsResponse)
def list_anchors() -> AnchorsResponse:
    """Index freshness for every repo, plus anchors that still need a person."""
    from mira.dashboard.api import _app_db

    controls = _app_db.repository_controls()
    records = {
        RepositoryKey(record.platform, record.owner, record.repo): record
        for record in _app_db.list_repos()
    }
    if is_server(os.environ.get("DATABASE_URL", "")):
        stores = [
            (record.platform, record.owner, record.repo, "")
            for record in records.values()
            if record.status == "ready"
        ]
    else:
        stores = _iter_repo_dbs(_get_index_dir())

    repos: list[RepoFreshnessModel] = []
    anchors: list[AnchorModel] = []
    seen: set[RepositoryKey] = set()
    for platform, owner, repo, path in stores:
        key = RepositoryKey(platform, owner, repo)
        if not controls.get(key, RepositoryControl()).enabled:
            continue
        try:
            store = IndexStore(path) if path else IndexStore.open(owner, repo, platform=platform)
        except Exception as exc:
            logger.warning("Unable to read anchors for %s: %s", key.qualified, exc)
            continue
        try:
            seen.add(key)
            repos.append(_freshness(owner, repo, store, records.get(key)))
            for anchor in store.list_anchors():
                if anchor.resolution_status in ("pending", "dangling"):
                    anchors.append(_anchor_model(owner, repo, anchor))
        finally:
            store.close()
    for key, record in sorted(records.items()):
        if key in seen or not controls.get(key, RepositoryControl()).enabled:
            continue
        repos.append(
            RepoFreshnessModel(
                owner=record.owner,
                repo=record.repo,
                last_indexed=_iso(record.last_indexed_at),
                file_count=record.files_indexed,
            )
        )
    repos.sort(key=lambda item: (item.owner, item.repo))
    anchors.sort(key=lambda item: (item.resolution_status, item.owner, item.repo, item.path))
    return AnchorsResponse(repos=repos, anchors=anchors)


def _freshness(owner: str, repo: str, store: IndexStore, record) -> RepoFreshnessModel:
    run = store.get_index_run()
    pending = 0
    dangling = 0
    for anchor in store.list_anchors():
        if anchor.resolution_status == "pending":
            pending += 1
        elif anchor.resolution_status == "dangling":
            dangling += 1
    indexed_at = (
        run.indexed_at if run and run.indexed_at else (record.last_indexed_at if record else 0)
    )
    return RepoFreshnessModel(
        owner=owner,
        repo=repo,
        last_indexed=_iso(indexed_at),
        commit=(run.commit if run else "") or "",
        file_count=run.file_count
        if run
        else (record.files_indexed if record else len(store.all_paths())),
        symbol_count=run.symbol_count if run else store.count_symbols(),
        pending_count=pending,
        dangling_count=dangling,
    )


def _mutate(owner: str, repo: str, anchor_id: str, action) -> AnchorModel:
    try:
        with open_visible_store(owner, repo) as store:
            return _apply(owner, repo, store, anchor_id, action)
    except HTTPException as exc:
        if exc.status_code != 404:
            raise
        if not repository_work_allowed(RepositoryKey("github", owner, repo)):
            raise
    store = IndexStore.open(owner, repo)
    try:
        if store.get_anchor(anchor_id) is None and not store.all_paths():
            raise HTTPException(status_code=404, detail=f"Repo {owner}/{repo} not found") from None
        return _apply(owner, repo, store, anchor_id, action)
    finally:
        store.close()


def _apply(owner: str, repo: str, store: IndexStore, anchor_id: str, action) -> AnchorModel:
    anchor = store.get_anchor(anchor_id)
    if anchor is None:
        raise HTTPException(status_code=404, detail="Anchor not found")
    try:
        action(anchor)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    store.save_anchor(anchor)
    return _anchor_model(owner, repo, anchor)


@router.post("/api/anchors/{owner}/{repo}/{anchor_id}/confirm", response_model=AnchorModel)
def confirm_anchor_route(owner: str, repo: str, anchor_id: str, request: Request) -> AnchorModel:
    _require_admin(request)
    return _mutate(owner, repo, anchor_id, confirm_anchor)


@router.post("/api/anchors/{owner}/{repo}/{anchor_id}/retire", response_model=AnchorModel)
def retire_anchor_route(owner: str, repo: str, anchor_id: str, request: Request) -> AnchorModel:
    _require_admin(request)
    return _mutate(owner, repo, anchor_id, retire_anchor)
