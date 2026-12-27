"""Dashboard vulnerabilities routes"""

from __future__ import annotations

import os

from pydantic import BaseModel

from mira.dashboard import api as _api
from mira.dashboard.api import (
    OrgVulnerabilityModel,
    PackageSearchHit,
    VulnerabilityModel,
    VulnerabilitySummary,
    router,
)
from mira.dashboard.repository_scope import open_visible_store
from mira.db.url import is_server


class PackageSearchPage(BaseModel):
    """The first packages of a search, with the true totals of the whole search."""

    hits: list[PackageSearchHit]
    total: int
    repositories: int


@router.get(
    "/api/repos/{owner:path}/{repo}/vulnerabilities",
    response_model=list[VulnerabilityModel],
)
def get_repo_vulnerabilities(owner: str, repo: str, platform: str = "") -> list[VulnerabilityModel]:
    """All open vulnerabilities for a single repo (across all of its packages)."""
    with open_visible_store(owner, repo, platform) as store:
        rows = store.list_vulnerabilities()
        return [
            VulnerabilityModel(
                package_name=r.package_name,
                ecosystem=r.ecosystem,
                package_version=r.package_version,
                cve_id=r.cve_id,
                summary=r.summary,
                severity=r.severity,
                advisory_url=r.advisory_url,
                fixed_in=r.fixed_in,
                last_seen_at=r.last_seen_at,
            )
            for r in rows
        ]


@router.get("/api/vulnerabilities/summary", response_model=VulnerabilitySummary)
def get_vulnerabilities_summary() -> VulnerabilitySummary:
    """Org-wide vulnerability count by severity, for the dashboard widget."""
    db_url = os.environ.get("DATABASE_URL", "")
    excluded = _api._app_db.disabled_repository_keys()
    if is_server(db_url):
        from mira.index.pg_store import count_vulnerabilities_org_wide

        counts = count_vulnerabilities_org_wide(db_url, excluded=excluded)
    else:
        from mira.index.store import count_vulnerabilities_org_wide_sqlite

        counts = count_vulnerabilities_org_wide_sqlite(excluded=excluded)
    return VulnerabilitySummary(
        total=sum(counts.values()),
        critical=counts.get("critical", 0),
        high=counts.get("high", 0),
        moderate=counts.get("moderate", 0),
        low=counts.get("low", 0),
        unknown=counts.get("unknown", 0),
    )


@router.get("/api/vulnerabilities", response_model=list[OrgVulnerabilityModel])
def list_org_vulnerabilities() -> list[OrgVulnerabilityModel]:
    """List every open vulnerability across the org."""
    db_url = os.environ.get("DATABASE_URL", "")
    excluded = _api._app_db.disabled_repository_keys()
    if is_server(db_url):
        from mira.index.pg_store import list_vulnerabilities_org_wide

        rows = list_vulnerabilities_org_wide(db_url, limit=None, excluded=excluded)
    else:
        from mira.index.store import list_vulnerabilities_org_wide_sqlite

        rows = list_vulnerabilities_org_wide_sqlite(limit=None, excluded=excluded)
    return [
        OrgVulnerabilityModel(
            platform=r.get("platform", "github"),
            owner=r["owner"],
            repo=r["repo"],
            package_name=r["package_name"],
            ecosystem=r["ecosystem"],
            package_version=r["package_version"],
            cve_id=r["cve_id"],
            summary=r["summary"],
            severity=r["severity"],
            advisory_url=r["advisory_url"],
            fixed_in=r["fixed_in"],
            last_seen_at=r.get("last_seen_at") or 0.0,
        )
        for r in rows
    ]


@router.get("/api/packages/search", response_model=PackageSearchPage | list[PackageSearchHit])
def search_packages(
    name: str | None = None,
    version: str | None = None,
    kind: str | None = None,
    is_dev: bool | None = None,
    limit: int = 500,
    totals: bool = False,
) -> PackageSearchPage | list[PackageSearchHit]:
    """Find every occurrence of a package/version across the org. Most
    valuable for security incident response ("which repos use lodash@4.17.20
    after this CVE?") and upgrade audits.

    Dedupes by ``(owner, repo, kind, name)`` preferring lockfile rows over
    manifest rows so the same package isn't shown twice (e.g. ``click 8.3.1``
    from ``uv.lock`` plus ``click >=8.1`` from ``pyproject.toml``).

    ``limit`` cuts only the returned ``hits``. ``total`` and ``repositories``
    count every match, so the dedupe runs over all rows before the cut.
    """
    from mira.index.manifests import _is_lockfile_path

    db_url = os.environ.get("DATABASE_URL", "")
    capped_limit = max(1, min(limit, 2000))
    excluded = _api._app_db.disabled_repository_keys()
    if is_server(db_url):
        from mira.index.pg_store import search_packages_org_wide

        rows = search_packages_org_wide(
            db_url,
            name=name,
            version=version,
            kind=kind,
            is_dev=is_dev,
            limit=None,
            excluded=excluded,
        )
    else:
        from mira.index.store import search_packages_org_wide_sqlite

        rows = search_packages_org_wide_sqlite(
            name=name,
            version=version,
            kind=kind,
            is_dev=is_dev,
            limit=None,
            excluded=excluded,
        )

    deduped: dict[tuple[str, str, str, str, str], dict] = {}
    for r in rows:
        # Case-insensitive on name — PyPI normalises `PyJWT`/`pyjwt` to the
        # same package; without this the dropdown shows both spellings.
        key = (r.get("platform", "github"), r["owner"], r["repo"], r["kind"], r["name"].lower())
        existing = deduped.get(key)
        if existing is None or (
            _is_lockfile_path(r.get("file_path", ""))
            and not _is_lockfile_path(existing.get("file_path", ""))
        ):
            deduped[key] = r
    matches = list(deduped.values())
    hits = [PackageSearchHit(**r) for r in matches[:capped_limit]]
    if not totals:
        return hits
    return PackageSearchPage(
        hits=hits,
        total=len(matches),
        repositories=len({(platform, owner, repo) for platform, owner, repo, _, _ in deduped}),
    )
