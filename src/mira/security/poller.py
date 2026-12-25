"""Background OSV.dev vulnerability poller.

Reads ``package_manifests`` across the org once an hour, batch-queries OSV.dev
for each `(ecosystem, name, version)` tuple, and writes results into the
``vulnerabilities`` table. Designed to be cheap: typical orgs fit in 1-2 batch
requests per cycle.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from collections import defaultdict
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from typing import Any, TypeVar

from mira.core.repository_control import RepositoryKey, repository_work_allowed
from mira.db import naming
from mira.db.url import is_server
from mira.index.manifests import _is_lockfile_path
from mira.security.osv import (
    PackageQuery,
    osv_ecosystem,
    query_batch,
)
from mira.tracing import datadog

_T = TypeVar("_T")


def _prefer_resolved(rows: list[dict]) -> list[dict]:
    """Prefer lockfile rows per package, keeping distinct resolved npm versions.

    Manifests record version *constraints* like ``>=1.30`` — sending those
    to OSV produces false positives because OSV interprets them as concrete
    versions and matches against everything in that range. Lockfiles record
    the *resolved* version, which is what we actually want to scan against.
    """
    by_key: dict[tuple[str, str, str, str], list[dict]] = {}
    for r in rows:
        # Case-insensitive on name — PyPI normalises `PyJWT`/`pyjwt`/`PyJwt`
        # to the same package, so a manifest row spelled `PyJWT` should
        # collapse with the lockfile row spelled `pyjwt`.
        key = (r["owner"], r["repo"], r["kind"], r["name"].lower())
        existing = by_key.get(key)
        if existing is None:
            by_key[key] = [r]
            continue
        if r["kind"] == "npm":
            if _is_lockfile_path(r.get("file_path", "")):
                if not _is_lockfile_path(existing[0].get("file_path", "")):
                    by_key[key] = [r]
                elif all(prior["version"] != r["version"] for prior in existing):
                    existing.append(r)
            continue
        # Prefer the row coming from a lockfile path. If both or neither are
        # lockfile rows, keep the first one.
        if _is_lockfile_path(r.get("file_path", "")) and not _is_lockfile_path(
            existing[0].get("file_path", "")
        ):
            by_key[key] = [r]
    return [r for group in by_key.values() for r in group]


logger = logging.getLogger(__name__)

POLL_INTERVAL_SECONDS = int(os.environ.get("MIRA_VULN_POLL_INTERVAL", "3600"))

# Keep each scan's write stages serial, including when its async caller is
# cancelled. Concurrent replacements can interleave their DELETE and INSERT.
_write_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="vuln-poll-write")

# Fixed span names for the poller. Each scan is one ``POLL_SPAN`` (resource
# ``org`` or ``repo``); each stage under it is one ``STAGE_SPAN`` tagged with
# ``mira.stage``. Database stages run on a worker thread so a slow database
# never stalls the HTTP event loop; the OSV queries stay on the loop.
POLL_SPAN = "mira.security.vuln_poll"
STAGE_SPAN = "mira.security.vuln_poll_stage"


def _vuln_dicts(vulns: Iterable) -> list[dict]:
    return [
        {
            "cve_id": v.cve_id,
            "summary": v.summary,
            "severity": v.severity,
            "advisory_url": v.advisory_url,
            "fixed_in": v.fixed_in,
        }
        for v in vulns
        if v.cve_id
    ]


async def _stage(stage: str, fn: Callable[..., _T], *args: Any) -> _T:
    """Run blocking stage ``fn`` on a worker thread inside its stage span."""
    with datadog.span(STAGE_SPAN, resource=stage, tags={"mira.stage": stage}):
        if stage in {"prune", "persist"}:
            loop = asyncio.get_running_loop()
            return await loop.run_in_executor(_write_executor, copy_context().run, fn, *args)
        return await asyncio.to_thread(fn, *args)


def _outcome(poll_span: Any, outcome: str) -> None:
    datadog.set_tags(poll_span, {"mira.outcome": outcome})


async def poll_org_wide() -> dict[str, int]:
    """Run a full vulnerability scan across every indexed repo.

    Returns severity counts (e.g. ``{"high": 3, "critical": 1}``) for logging.
    Server databases only (Postgres or MySQL): SQLite per-repo stores cannot be enumerated globally.
    """
    db_url = os.environ.get("DATABASE_URL", "")
    if not is_server(db_url):
        logger.debug("Skipping vuln poll: DATABASE_URL is not a Postgres or MySQL server")
        return {}
    with datadog.span(POLL_SPAN, resource="org", tags={"mira.kind": "org"}) as poll_span:
        counts = await _poll_org_wide(db_url)
        if counts is None:
            _outcome(poll_span, "empty")
            return {}
        _outcome(poll_span, "found" if counts else "clean")
        return counts


async def _poll_org_wide(db_url: str) -> dict[str, int] | None:
    """The body of ``poll_org_wide``. Returns None when there was nothing to scan."""
    from mira.dashboard.api import _app_db
    from mira.index.pg_store import (
        PgIndexStore,
        list_packages_org_wide,
    )

    started = time.time()
    # One store per repository for the whole scan. A store holds only its
    # owner, repo and URL; every call uses the current shared connection.
    stores: dict[tuple[str, str], Any] = {}

    def store_for(owner: str, repo: str) -> Any:
        store = stores.get((owner, repo))
        if store is None:
            store = stores[(owner, repo)] = PgIndexStore(owner, repo, db_url)
        return store

    def allowed(owner: str, repo: str) -> bool:
        return repository_work_allowed(
            RepositoryKey.from_storage(owner, repo), started_at=started, controls=_app_db
        )

    def list_packages() -> list[dict]:
        controls = _app_db.repository_controls()
        rows = [
            row
            for row in list_packages_org_wide(db_url)
            if (state := controls.get(RepositoryKey.from_storage(row["owner"], row["repo"])))
            is None
            or state.enabled
        ]
        # Per (owner, repo, ecosystem, name), prefer the lockfile entry
        # (resolved version) over the manifest entry (constraint like
        # ">=1.30") so OSV gets accurate concrete versions to match against.
        return _prefer_resolved(rows)

    rows = await _stage("list", list_packages)
    if not rows:
        logger.debug("Vuln poller: no packages to scan")
        return None

    # Build OSV queries — dedupe by (ecosystem, name, version) so we don't
    # hit the API multiple times for the same tuple appearing in many repos.
    unique_packages: dict[tuple[str, str, str], list[tuple[str, str]]] = defaultdict(list)
    for r in rows:
        if not osv_ecosystem(r["kind"]):
            continue
        key = (r["kind"], r["name"], r["version"])
        unique_packages[key].append((r["owner"], r["repo"]))

    if not unique_packages:
        return None

    # Build the set of (name, ecosystem, version) tuples each repo currently
    # depends on, so stale rows from previous package versions can be GC'd.
    active_per_repo: dict[tuple[str, str], set[tuple[str, str, str]]] = defaultdict(set)
    for key, repos in unique_packages.items():
        kind, name, version = key
        eco = osv_ecosystem(kind)
        if not eco:
            continue
        for owner, repo in repos:
            active_per_repo[(owner, repo)].add((name, eco, version))

    def prune() -> None:
        for (owner, repo), active in active_per_repo.items():
            if not allowed(owner, repo):
                continue
            try:
                store_for(owner, repo).prune_stale_vulnerabilities(active)
            except Exception as exc:
                logger.warning("Failed to prune stale vulns for %s/%s: %s", owner, repo, exc)

    await _stage("prune", prune)

    queries = [PackageQuery(ecosystem=k[0], name=k[1], version=k[2]) for k in unique_packages]

    logger.info(
        "Vuln poll: querying OSV.dev for %d unique packages across %d repos",
        len(queries),
        len({rr for refs in unique_packages.values() for rr in refs}),
    )

    # OSV's batch endpoint accepts up to 1000 queries; chunk to be safe.
    all_results: dict[tuple[str, str, str], list] = {}
    with datadog.span(STAGE_SPAN, resource="query", tags={"mira.stage": "query"}):
        for batch in _chunk(queries, 1000):
            results = await query_batch(batch)
            all_results.update(results)

    # Persist per-(repo, package) so each repo's vulnerabilities row stays
    # accurate even if the same package version appears in multiple repos.
    def persist() -> tuple[dict[str, int], int]:
        severity_counts: dict[str, int] = defaultdict(int)
        repos_processed: set[tuple[str, str]] = set()
        for key, repos in unique_packages.items():
            ecosystem, name, version = key
            vuln_dicts = _vuln_dicts(all_results.get(key, []))
            for owner, repo in repos:
                if not allowed(owner, repo):
                    continue
                store_for(owner, repo).replace_vulnerabilities_for_package(
                    name, ecosystem, version, vuln_dicts
                )
                repos_processed.add((owner, repo))
                for v in vuln_dicts:
                    severity_counts[v["severity"]] += 1
        return dict(severity_counts), len(repos_processed)

    counts, repo_count = await _stage("persist", persist)
    if counts:
        logger.info(
            "Vuln poll: found %s across %d repos",
            ", ".join(f"{n} {sev}" for sev, n in sorted(counts.items())),
            repo_count,
        )
    else:
        logger.info("Vuln poll: no open vulnerabilities found")

    return counts


async def poll_repo(
    owner: str, repo: str, platform: str = "github", *, queued_at: float | None = None
) -> dict[str, int]:
    """Scan a single repo's packages immediately. Called after a successful
    indexing run so freshly-added packages get a vuln check without waiting
    for the next hourly tick."""
    db_url = os.environ.get("DATABASE_URL", "")
    if not is_server(db_url):
        return {}
    with datadog.span(POLL_SPAN, resource="repo", tags={"mira.kind": "repo"}) as poll_span:
        outcome, counts = await _poll_repo(owner, repo, platform, queued_at, db_url)
        _outcome(poll_span, outcome)
        return counts


async def _poll_repo(
    owner: str, repo: str, platform: str, queued_at: float | None, db_url: str
) -> tuple[str, dict[str, int]]:
    """The body of ``poll_repo``: an outcome for the span, and the counts."""
    from mira.index.pg_store import PgIndexStore

    repo_key = RepositoryKey(platform, owner, repo)
    started = time.time() if queued_at is None else queued_at
    storage_owner = owner if platform == "github" else f"_{platform}/{owner}"

    def list_packages() -> tuple[Any, list[dict]] | None:
        if not repository_work_allowed(repo_key, started_at=started):
            return None
        store = PgIndexStore(storage_owner, repo, db_url)
        pkgs = store.list_manifest_packages()
        # Prefer the lockfile entry over the manifest entry for the same
        # package (see _prefer_resolved comment for why).
        deduped = _prefer_resolved(
            [
                {
                    "owner": owner,
                    "repo": repo,
                    "kind": p.kind,
                    "name": p.name,
                    "version": p.version,
                    "file_path": p.file_path,
                }
                for p in pkgs
            ]
        )
        return store, deduped

    listed = await _stage("list", list_packages)
    if listed is None:
        return "disabled", {}
    store, deduped = listed

    queries = [
        PackageQuery(ecosystem=r["kind"], name=r["name"], version=r["version"])
        for r in deduped
        if osv_ecosystem(r["kind"])
    ]
    if not queries:
        return "empty", {}

    # GC vulnerability rows whose (name, ecosystem, version) is no longer in
    # this repo's dep set — covers the manifest→lockfile transition.
    active = {
        (r["name"], osv_ecosystem(r["kind"]) or "", r["version"])
        for r in deduped
        if osv_ecosystem(r["kind"])
    }

    def prune() -> bool:
        if not repository_work_allowed(repo_key, started_at=started):
            return False
        store.prune_stale_vulnerabilities(active)
        return True

    if not await _stage("prune", prune):
        return "disabled", {}

    with datadog.span(STAGE_SPAN, resource="query", tags={"mira.stage": "query"}):
        results = await query_batch(queries)

    def persist() -> tuple[str, dict[str, int]]:
        severity_counts: dict[str, int] = defaultdict(int)
        for r in deduped:
            if not osv_ecosystem(r["kind"]):
                continue
            vuln_dicts = _vuln_dicts(results.get((r["kind"], r["name"], r["version"]), []))
            # A control change can arrive while the worker writes a package.
            # Compare against the original start even if the repo is enabled again.
            if not repository_work_allowed(repo_key, started_at=started):
                return "disabled", dict(severity_counts)
            store.replace_vulnerabilities_for_package(
                r["name"], r["kind"], r["version"], vuln_dicts
            )
            for v in vuln_dicts:
                severity_counts[v["severity"]] += 1
        return ("found" if severity_counts else "clean"), dict(severity_counts)

    return await _stage("persist", persist)


def _chunk(items: Iterable, size: int) -> list[list]:
    items_list = list(items)
    return [items_list[i : i + size] for i in range(0, len(items_list), size)]


# ── Background loop ──


@naming.as_job("vuln-poller")
async def run_forever() -> None:
    """Run poll_org_wide() forever on a fixed interval. Started by the
    FastAPI lifespan in webhooks.py."""
    while True:
        try:
            await poll_org_wide()
        except Exception:
            logger.exception("Vuln poll cycle failed; will retry on next interval")
        await asyncio.sleep(POLL_INTERVAL_SECONDS)
