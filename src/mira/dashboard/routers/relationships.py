"""Dashboard relationships routes"""

from __future__ import annotations

import time
from contextlib import contextmanager

from fastapi import HTTPException

from mira.dashboard import api as _api
from mira.dashboard.api import (
    CustomEdgeModel,
    CustomEdgeRequest,
    OverrideModel,
    OverrideRequest,
    RelatedRepoModel,
    RelationshipsResponse,
    RepoEdgeModel,
    RepoGroupModel,
    _open_relationships,
    router,
)


@router.get("/api/relationships", response_model=RelationshipsResponse)
def get_relationships() -> RelationshipsResponse:
    """Get all cross-repo edges and groups."""
    with _open_relationships() as rs:
        edges = rs.resolve_edges()
        groups = rs.group_repos(rs.repos)

        return RelationshipsResponse(
            edges=[
                RepoEdgeModel(
                    source_repo=e.source_repo,
                    target_repo=e.target_repo,
                    kind=e.kind,
                    ref_count=len(e.refs),
                )
                for e in edges
            ],
            groups=[
                RepoGroupModel(
                    name=g.name,
                    repos=g.repos,
                    confidence=g.confidence,
                    evidence=g.evidence,
                )
                for g in groups
            ],
        )


@router.get("/api/relationships/{owner:path}/{repo}", response_model=list[RelatedRepoModel])
def get_related_repos(owner: str, repo: str, platform: str = "") -> list[RelatedRepoModel]:
    """Get repos related to a specific repo."""
    with _open_relationships() as rs:
        full_name = rs.repo_label(owner, repo, platform)
        if full_name not in rs.repos:
            raise HTTPException(status_code=404, detail=f"Repo {full_name} not found in index")

        related = rs.get_related_repos(owner, repo, platform)

        return [
            RelatedRepoModel(
                repo=repo_name,
                relationship_type=rel_type,
                edge_count=len(edges),
            )
            for repo_name, rel_type, edges in related
        ]


@contextmanager
def _edge_write(source: str, target: str):
    with _open_relationships() as rs, _api._app_db.repository_transaction() as execute:
        try:
            qualified = rs.qualified_endpoints(execute, source, target)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        yield rs, execute, qualified


def _matching_overrides(rs, execute, source: str, target: str):
    expected = rs.visible_endpoints(source, target)
    for left, right in execute(
        "SELECT source_repo, target_repo FROM relationship_overrides"
    ).fetchall():
        if expected is not None and rs.visible_endpoints(left, right) == expected:
            yield left, right


@router.get("/api/relationships/overrides", response_model=list[OverrideModel])
def list_overrides() -> list[OverrideModel]:
    with _open_relationships() as rs:
        return [
            OverrideModel(
                source_repo=ends[0],
                target_repo=ends[1],
                status=o.status,
                created_at=o.created_at,
            )
            for o in rs.list_overrides()
            if (ends := rs.visible_endpoints(o.source_repo, o.target_repo)) is not None
        ]


@router.post("/api/relationships/overrides", response_model=OverrideModel)
def set_override(body: OverrideRequest) -> OverrideModel:
    if body.status not in ("confirmed", "denied"):
        raise HTTPException(status_code=400, detail="Status must be 'confirmed' or 'denied'")
    now = time.time()
    with _edge_write(body.source_repo, body.target_repo) as (rs, execute, (source, target)):
        for pair in _matching_overrides(rs, execute, source, target):
            execute(
                "DELETE FROM relationship_overrides WHERE source_repo=? AND target_repo=?", pair
            )
        execute(
            "INSERT INTO relationship_overrides (source_repo, target_repo, status, created_at) "
            "VALUES (?, ?, ?, ?) ON CONFLICT (source_repo, target_repo) DO UPDATE SET "
            "status=excluded.status, created_at=excluded.created_at",
            (source, target, body.status, now),
        )
        visible = rs.visible_endpoints(source, target) or (source, target)
    return OverrideModel(
        source_repo=visible[0], target_repo=visible[1], status=body.status, created_at=now
    )


@router.delete("/api/relationships/overrides")
def delete_override(source_repo: str, target_repo: str) -> dict:
    with _edge_write(source_repo, target_repo) as (rs, execute, (source, target)):
        for pair in _matching_overrides(rs, execute, source, target):
            execute(
                "DELETE FROM relationship_overrides WHERE source_repo=? AND target_repo=?", pair
            )
        execute(
            "DELETE FROM relationship_overrides WHERE source_repo=? AND target_repo=?",
            (source, target),
        )
    return {"ok": True}


@router.get("/api/relationships/custom", response_model=list[CustomEdgeModel])
def list_custom_edges() -> list[CustomEdgeModel]:
    with _open_relationships() as rs:
        return [
            CustomEdgeModel(
                id=e.id,
                source_repo=ends[0],
                target_repo=ends[1],
                reason=e.reason,
                created_at=e.created_at,
            )
            for e in rs.list_custom_edges()
            if (ends := rs.visible_endpoints(e.source_repo, e.target_repo)) is not None
        ]


@router.post("/api/relationships/custom", response_model=CustomEdgeModel)
def add_custom_edge(body: CustomEdgeRequest) -> CustomEdgeModel:
    now = time.time()
    with _edge_write(body.source_repo, body.target_repo) as (rs, execute, (source, target)):
        sql = "INSERT INTO custom_edges (source_repo, target_repo, reason, created_at) VALUES (?, ?, ?, ?)"
        values = (source, target, body.reason, now)
        if _api._app_db._backend == "sqlite":
            edge_id = execute(sql, values).lastrowid
        else:
            edge_id = execute(sql + " RETURNING id", values).fetchone()[0]
        visible = rs.visible_endpoints(source, target) or (source, target)
    return CustomEdgeModel(
        id=edge_id,
        source_repo=visible[0],
        target_repo=visible[1],
        reason=body.reason,
        created_at=now,
    )


@router.delete("/api/relationships/custom/{edge_id}")
def delete_custom_edge(edge_id: int) -> dict:
    with _open_relationships() as rs, _api._app_db.repository_transaction() as execute:
        row = execute(
            "SELECT source_repo, target_repo FROM custom_edges WHERE id=?", (edge_id,)
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Relationship not found")
        try:
            rs.qualified_endpoints(execute, *row)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except LookupError as exc:
            raise HTTPException(status_code=404, detail="Relationship not found") from exc
        execute("DELETE FROM custom_edges WHERE id=?", (edge_id,))
    return {"ok": True}
