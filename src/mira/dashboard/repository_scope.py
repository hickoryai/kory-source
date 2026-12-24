"""Dashboard repository selection and authorization of direct reads."""

import sqlite3
from contextlib import closing, contextmanager, nullcontext
from pathlib import Path

from fastapi import HTTPException

from mira.core.repository_control import RepositoryControl, RepositoryKey
from mira.index.repository_identity import RepositoryIdentities
from mira.index.store import IndexStore, _iter_repo_dbs
from mira.registry.repository_scope import (
    AmbiguousRepository,
    try_exclude_writers,
    verify_repository_ownership,
)

_GITHUB_HISTORY = ("contributions", "pull_requests", "pr_reviewers")
_PLATFORM_HISTORY = (
    "repos",
    "repository_controls",
    "pr_review_progress",
    "auto_review_requests",
    "review_api_jobs",
)
_INDEX_HISTORY = (
    "files",
    "index_runs",
    "review_events",
    "package_manifests",
    "vulnerabilities",
    "learned_rules",
)


def resolve_visible_repo(owner: str, repo: str, platform: str = ""):
    from mira.dashboard import api

    controls = api._app_db.repository_controls()
    records = [
        record
        for record in api._app_db.get_repo_any_platform(owner, repo)
        if (not platform or record.platform == platform)
        and controls.get(
            RepositoryKey(record.platform, record.owner, record.repo), RepositoryControl()
        ).enabled
    ]
    if not records:
        raise HTTPException(status_code=404, detail="Repository not found")
    return api._pick_platform_record(records)


@contextmanager
def open_visible_store(owner: str, repo: str, platform: str = ""):
    record = resolve_visible_repo(owner, repo, platform)
    store = IndexStore.open(record.owner, record.repo, platform=record.platform)
    try:
        yield store
    finally:
        store.close()


def external_reference_filter(app):
    controls = app.repository_controls()
    disabled = {key for key, state in controls.items() if not state.enabled}
    if not disabled:
        return lambda _target: True
    keys = set(controls)
    keys.update(RepositoryKey(r.platform, r.owner, r.repo) for r in app.list_repos())
    identities = RepositoryIdentities(keys)
    return lambda target: not identities.candidates(target, external=True) & disabled


def _database_tables(execute, backend: str) -> set[str]:
    if backend == "sqlite":
        return {
            row[0]
            for row in execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
    schema = "DATABASE()" if backend == "mysql" else "current_schema()"
    return {
        row[0]
        for row in execute(
            f"SELECT table_name FROM information_schema.tables WHERE table_schema = {schema}"
        ).fetchall()
    }


def _external_refs(execute) -> list[tuple[str, str, str, str, str]]:
    return execute(
        "SELECT DISTINCT owner, repo, file_path, kind, target FROM external_refs"
    ).fetchall()


def _catalog_snapshot(execute, backend: str, index_dir: str):
    tables = _database_tables(execute, backend)
    keys = {
        RepositoryKey(platform, owner, repo)
        for table in _PLATFORM_HISTORY
        if table in tables
        for platform, owner, repo in execute(
            f"SELECT DISTINCT platform, owner, repo FROM {table}"
        ).fetchall()
    }
    keys.update(
        RepositoryKey("github", owner, repo)
        for table in _GITHUB_HISTORY
        if table in tables
        for owner, repo in execute(f"SELECT DISTINCT owner, repo FROM {table}").fetchall()
    )
    references = []
    if backend != "sqlite":
        keys.update(
            RepositoryKey.from_storage(owner, repo)
            for table in _INDEX_HISTORY
            if table in tables
            for owner, repo in execute(f"SELECT DISTINCT owner, repo FROM {table}").fetchall()
        )
        if "external_refs" in tables:
            references.extend(
                (RepositoryKey.from_storage(owner, repo), path, kind, target)
                for owner, repo, path, kind, target in _external_refs(execute)
            )
    for platform, owner, repo, path in _iter_repo_dbs(index_dir):
        key = RepositoryKey(platform, owner, repo)
        keys.add(key)
        with closing(sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro", uri=True)) as conn:
            if "external_refs" in _database_tables(conn.execute, "sqlite"):
                references.extend(
                    (key, file, kind, target)
                    for file, kind, target in conn.execute(
                        "SELECT file_path, kind, target FROM external_refs"
                    )
                )
    keys.update(ref[0] for ref in references)
    return keys, references


def _check_graph(execute, index_dir: str, key: RepositoryKey, known, references) -> None:
    identities = RepositoryIdentities(known)

    for source, path, kind, target in references:
        candidates = identities.candidates(target, external=True)
        if (source == key or key in candidates) and len(candidates) > 1:
            raise AmbiguousRepository(
                "external_refs",
                f"{source.qualified}/{path} ({kind})",
                [candidate.qualified for candidate in candidates],
                f"endpoint {target!r} has no conclusive repository identity",
            )

    def check_edges(query, tables) -> None:
        for table in ("relationship_overrides", "custom_edges"):
            if table not in tables:
                continue
            for source, target in query(f"SELECT source_repo, target_repo FROM {table}").fetchall():
                row = f"{source} → {target}"
                source_keys = identities.candidates(source)
                target_keys = identities.candidates(target)
                if key not in source_keys | target_keys:
                    continue
                for endpoint, value, candidates in (
                    ("source", source, source_keys),
                    ("target", target, target_keys),
                ):
                    if len(candidates) != 1:
                        raise AmbiguousRepository(
                            table,
                            f"{row} ({endpoint})",
                            [candidate.qualified for candidate in candidates],
                            f"endpoint {value!r} has no conclusive repository identity",
                        )

    check_edges(execute, {"relationship_overrides", "custom_edges"})
    local = Path(index_dir, "_relationships.db")
    if local.is_file():
        with closing(sqlite3.connect(f"{local.resolve().as_uri()}?mode=ro", uri=True)) as conn:
            check_edges(conn.execute, _database_tables(conn.execute, "sqlite"))


def _stop_repository_jobs(execute, backend: str, key: RepositoryKey, at: float) -> None:
    tables = _database_tables(execute, backend)
    scope = (
        "WHERE LOWER(platform)=? AND LOWER(owner)=? AND LOWER(repo)=? "
        "AND state IN ('queued', 'running') AND created_at <= ?"
    )
    values = (at, at, key.platform, key.owner, key.repo, at)
    common = (
        "error_code='repository_disabled', error_message='The repository was disabled.', "
        "lease_owner='', lease_expires_at=0, finished_at=?, updated_at=? "
    )
    if "auto_review_requests" in tables:
        execute(
            f"UPDATE auto_review_requests SET state='skipped', retry_at=0, retry_result_json='', "
            f"{common}{scope} AND posted_review_id=''",
            values,
        )
    if "review_api_jobs" in tables:
        execute(
            f"UPDATE review_api_jobs SET state='interrupted', {common}{scope}",
            values,
        )


def change_repository_control(
    app, key: RepositoryKey, enabled: bool, index_dir: str
) -> RepositoryControl | None:
    """Check the affected ownership before committing a catalog state change.

    None when a registry write is under way: nothing changed and nothing is
    held, so ask again shortly.
    """
    from mira.registry import get_registry

    with app.repository_transaction() as execute:
        if (
            execute(
                "SELECT 1 FROM repos WHERE LOWER(platform)=? AND LOWER(owner)=? AND LOWER(repo)=?",
                (key.platform, key.owner, key.repo),
            ).fetchone()
            is None
        ):
            raise HTTPException(status_code=404, detail="Repository not found")
        current = app.repository_control(key)
        if current.enabled == enabled:
            return current
        registry = get_registry(create=False)
        with try_exclude_writers(registry.db) if registry else nullcontext(True) as alone:
            if not alone:
                return None
            known, references = _catalog_snapshot(execute, app._backend, index_dir)
            if registry:
                platforms = {repo.platform for repo in known if repo.slug == key.slug}
                verify_repository_ownership(registry.db, key, platforms)
                known.update(RepositoryKey(platform, key.owner, key.repo) for platform in platforms)
            _check_graph(execute, index_dir, key, known, references)
            control = app.write_repository_control(execute, key, enabled, current.generation + 1)
            if not enabled:
                _stop_repository_jobs(execute, app._backend, key, control.changed_at)
                execute(
                    "UPDATE repos SET status = CASE WHEN files_indexed > 0 THEN 'ready' ELSE 'pending' END "
                    "WHERE LOWER(platform)=? AND LOWER(owner)=? AND LOWER(repo)=? AND status='indexing'",
                    (key.platform, key.owner, key.repo),
                )
            return control
