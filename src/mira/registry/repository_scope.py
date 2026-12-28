"""Repository ownership for registry records and scoped reads."""

from __future__ import annotations

import sys
from collections.abc import Iterable, Mapping
from contextlib import contextmanager
from typing import Any

from mira.core.repository_control import RepositoryKey
from mira.registry.model import RegistryError

PLATFORMS = frozenset({"github", "gitlab", "forgejo"})
GITHUB_SOURCES = ("github", "agents_md_rule")
LEARNED_SOURCE = "mira_learned_rule"


# Every writer of a repository's records shares this lock, so a long import and
# an agent's registration never wait for each other. Only a repository switch
# excludes them all: it decides from the stored records who owns a repository.
# MySQL has no shared named lock, so writers there still take turns.
_OWNERSHIP_LOCK = 1282_5023
# Releases before the shared lock took this one, alone, for every write. An
# import on such a release can still be running after an upgrade. Writers ignore
# it, so they do not wait for that import; a switch takes it too.
_FORMER_OWNERSHIP_LOCK = 1282_5022


@contextmanager
def ownership_transaction(db):
    """A transaction that writes records, which no repository switch can overlap."""
    with db.transaction_holding("SELECT pg_advisory_xact_lock_shared(?)", (_OWNERSHIP_LOCK,)):
        yield


def try_ownership_lock(db) -> bool:
    """The lock of ``ownership_transaction`` for the open transaction, or False when it is held."""
    if not db.server:
        return True
    return bool(db.execute("SELECT pg_try_advisory_xact_lock_shared(?)", (_OWNERSHIP_LOCK,))[0][0])


@contextmanager
def try_exclude_writers(db):
    """A transaction with no record writer beside it. Yields False, at once, if there is one.

    It never queues: a waiting exclusive lock would stop every new writer.
    """
    with db.transaction():
        yield not db.server or all(
            db.execute("SELECT pg_try_advisory_xact_lock(?)", (key,))[0][0]
            for key in (_OWNERSHIP_LOCK, _FORMER_OWNERSHIP_LOCK)
        )


def app_db():
    # Offline registry commands can run without starting the dashboard.
    dashboard = sys.modules.get("mira.dashboard.api")
    return getattr(dashboard, "_app_db", None)


def provenance_platform(repo: str, source_system: str, source_id: str) -> str:
    if source_system in GITHUB_SOURCES:
        return "github"
    if source_system == LEARNED_SOURCE:
        platform, _, rest = source_id.lower().partition("/")
        if platform in PLATFORMS and rest.startswith(f"{repo.lower()}/"):
            return platform
    return ""


def disabled_repositories() -> frozenset[RepositoryKey]:
    db = app_db()
    if db is None:
        return frozenset()
    return frozenset(key for key, state in db.repository_controls().items() if not state.enabled)


def endpoint_visible_sql(alias: str = "", *, repo_column: str = "repo") -> tuple[str, list[Any]]:
    p = f"{alias}." if alias else ""
    clauses = []
    params: list[Any] = []
    for key in sorted(disabled_repositories()):
        clauses.append(f"(LOWER({p}{repo_column}) <> ? OR {p}repo_platform NOT IN ('', ?))")
        params.extend((key.slug, key.platform))
    return " AND ".join(clauses) or "1=1", params


def record_visible(obj: Mapping[str, Any], disabled: Iterable[RepositoryKey] | None = None) -> bool:
    if obj.get("scope") == "org" or not (slug := str(obj.get("repo") or "").lower()):
        return True
    platform = obj.get("repo_platform") or provenance_platform(
        slug, str(obj.get("source_system") or ""), str(obj.get("source_id") or "")
    )
    if disabled is None:
        disabled = disabled_repositories()
    return all(key.slug != slug or (platform and key.platform != platform) for key in disabled)


def visible_sql(alias: str = "") -> tuple[str, list[Any]]:
    disabled = sorted(disabled_repositories())
    if not disabled:
        return "1=1", []
    p = f"{alias}." if alias else ""
    conditions = []
    params: list[Any] = []
    for key in disabled:
        prefix = f"{key.platform}/{key.slug}/"
        keys = [f"{platform}/{key.slug}/" for platform in sorted(PLATFORMS)]
        learned = " OR ".join(f"SUBSTR(LOWER({p}source_id), 1, ?) = ?" for _ in keys)
        # A bound record or one with trustworthy writer provenance can be seen
        # when it belongs to an enabled twin. Unbound rows are checked at toggle.
        conditions.append(
            f"(LOWER({p}repo) <> ? OR CASE "
            f"WHEN {p}repo_platform <> '' THEN {p}repo_platform <> ? "
            f"WHEN {p}source_system IN (?, ?) THEN 'github' <> ? "
            f"WHEN {p}source_system = ? AND "
            f"SUBSTR(LOWER({p}source_id), 1, ?) = ? THEN 0=1 "
            f"WHEN {p}source_system = ? AND ({learned}) THEN 1=1 "
            "ELSE 0=1 END)"
        )
        params.extend(
            (
                key.slug,
                key.platform,
                *GITHUB_SOURCES,
                key.platform,
                LEARNED_SOURCE,
                len(prefix),
                prefix,
                LEARNED_SOURCE,
            )
        )
        for candidate in keys:
            params.extend((len(candidate), candidate))
    # Most records are in no such repository. One test clears them, however many
    # there are: LOWER is most of what counting a wide search's scope costs.
    slugs = sorted({key.slug for key in disabled})
    elsewhere = f"LOWER({p}repo) NOT IN ({', '.join('?' for _ in slugs)})"
    return (
        f"({p}scope = 'org' OR {elsewhere} OR (" + " AND ".join(conditions) + "))",
        [*slugs, *params],
    )


def bind_record(obj: dict[str, Any]) -> None:
    slug = str(obj.get("repo") or "")
    owner, _, repo = slug.rpartition("/")
    if not owner or not repo or obj.get("scope") == "org":
        obj["repo_platform"] = ""
        return
    proven = provenance_platform(slug, obj.get("source_system", ""), obj.get("source_id", ""))
    explicit = obj.get("repo_platform", "")
    if explicit and (explicit not in PLATFORMS or (proven and explicit != proven)):
        raise RegistryError("repository platform conflicts with record provenance")
    if proven or explicit:
        obj["repo_platform"] = proven or explicit
        return
    candidates = repository_platforms(slug)
    if len(candidates) > 1:
        raise RegistryError(f"repository {slug} needs a platform ({', '.join(sorted(candidates))})")
    if candidates:
        obj["repo_platform"] = candidates.pop()


def repository_platforms(slug: str) -> set[str]:
    owner, sep, repo = slug.rpartition("/")
    db = app_db()
    if not sep or db is None:
        return set()
    candidates = {key.platform for key in db.repository_controls() if key.slug == slug.lower()}
    candidates.update(row.platform for row in db.get_repo_any_platform(owner, repo))
    return candidates


def bind_endpoint(repo: str, platform: str = "") -> str:
    record = {"scope": "repo", "repo": repo, "repo_platform": platform}
    bind_record(record)
    return record["repo_platform"]


class AmbiguousRepository(RegistryError):
    def __init__(self, source: str, row: str, candidates: Iterable[str], reason: str) -> None:
        self.source = source
        self.row = row
        self.candidates = sorted(set(candidates))
        self.reason = reason
        super().__init__(
            f"{source} record {row}: {reason}. Candidate platforms: " + ", ".join(self.candidates)
        )


def verify_repository_ownership(db, key: RepositoryKey, platforms: set[str]) -> None:
    """Bind relevant legacy ownership while the registry write transaction is held."""
    from mira.registry.tables import TABLES

    sources = (
        ("registry_objects", "id", "repo", "scope <> 'org'"),
        *((table, "id", "repo", "scope <> 'org'") for table in TABLES.values()),
        ("registry_source_revisions", "evidence_id", "repository", "1=1"),
    )
    affected = []
    bindings = {}
    for table, identifier, repo_column, scope in sources:
        rows = db.execute(
            f"SELECT {identifier}, repo_platform, source_system, source_id FROM {table} "
            f"WHERE LOWER({repo_column}) = ? AND {scope}",
            (key.slug,),
        )
        for row, stored, system, source_id in rows:
            proven = provenance_platform(key.slug, system, source_id)
            if stored and proven and stored != proven:
                raise AmbiguousRepository(
                    table, row, [stored, proven], "stored platform conflicts with source provenance"
                )
            owner = stored or proven
            if owner:
                platforms.add(owner)
                bindings[row] = owner
            affected.append((table, identifier, row, stored, owner))

    def resolve(table: str, row: str, owner: str) -> str:
        if owner:
            return owner
        if len(platforms) == 1:
            return next(iter(platforms))
        raise AmbiguousRepository(
            table, row, platforms, "repository slug has no conclusive platform provenance"
        )

    for table, identifier, row, stored, owner in affected:
        if not stored:
            if not owner and table != "registry_source_revisions":
                linked = db.execute(
                    "SELECT r.repo_platform, r.source_system, r.source_id "
                    "FROM registry_decision_evidence e JOIN registry_source_revisions r "
                    "ON e.evidence_id = r.evidence_id WHERE e.object_id = ? "
                    "AND LOWER(r.repository) = ?",
                    (row, key.slug),
                )
                linked_platforms = {
                    platform
                    for stored_platform, system, source_id in linked
                    if (
                        platform := stored_platform
                        or provenance_platform(key.slug, system, source_id)
                    )
                }
                if len(linked_platforms) > 1:
                    raise AmbiguousRepository(
                        table, row, linked_platforms, "linked revisions disagree on the platform"
                    )
                owner = next(iter(linked_platforms), "")
            owner = resolve(table, row, owner)
            db.execute(f"UPDATE {table} SET repo_platform = ? WHERE {identifier} = ?", (owner, row))
            bindings[row] = owner

    for row, stored in db.execute(
        "SELECT id, repo_platform FROM registry_agent_sessions WHERE LOWER(repo) = ?", (key.slug,)
    ):
        if not stored:
            owner = resolve("registry_agent_sessions", row, "")
            db.execute(
                "UPDATE registry_agent_sessions SET repo_platform = ? WHERE id = ?", (owner, row)
            )
    for row, path, name, stored in db.execute(
        "SELECT object_id, path, qualified_name, repo_platform "
        "FROM registry_anchors WHERE LOWER(repo) = ?",
        (key.slug,),
    ):
        if not stored:
            owner = resolve("registry_anchors", f"{row}/{path}/{name}", bindings.get(row, ""))
            db.execute(
                "UPDATE registry_anchors SET repo_platform = ? WHERE object_id = ? "
                "AND LOWER(repo) = ? AND path = ? AND qualified_name = ?",
                (owner, row, key.slug, path, name),
            )
