"""Org-level cross-repo relationship detection.

Resolves external references from indexed repos into explicit edges,
and groups repos using content-aware heuristics: mutual edges, shared
dependencies, summary keyword overlap, and naming conventions.
"""

from __future__ import annotations

import logging
import os
import re
import sqlite3
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from mira.core.repository_control import PLATFORM_PREFERENCE, RepositoryKey
from mira.db.url import is_server
from mira.index.repository_identity import RepositoryIdentities
from mira.index.store import ExternalRef, IndexStore, _iter_repo_dbs

if TYPE_CHECKING:
    from mira.dashboard.db import AppDatabase

logger = logging.getLogger(__name__)


@dataclass
class RepoEdge:
    """A directed edge between two repos."""

    source_repo: str  # "owner/repo"
    target_repo: str  # "owner/repo"
    kind: str  # e.g. "docker_image", "go_import", etc.
    refs: list[ExternalRef] = field(default_factory=list)


@dataclass
class RepoGroup:
    """A cluster of related repos."""

    name: str
    repos: list[str] = field(default_factory=list)
    confidence: float = 0.0  # 0-1, how confident we are in this grouping
    evidence: list[str] = field(default_factory=list)  # reasons for grouping

    @property
    def reason(self) -> str:
        return "; ".join(self.evidence)


# Patterns for matching external refs to repos
_GITHUB_URL = re.compile(r"github\.com/([^/]+/[^/\s#?]+)")


def github_repo_mentions(text: str, *, limit: int = 20) -> list[str]:
    """Return owner/repo pairs mentioned as github.com URLs.

    The cap keeps one generated file from attaching an unbounded ref list.
    """
    if not text:
        return []
    found: list[str] = []
    seen: set[str] = set()
    for match in _GITHUB_URL.finditer(text):
        repo = match.group(1).rstrip("/").removesuffix(".git")
        if repo in seen:
            continue
        seen.add(repo)
        found.append(repo)
        if len(found) >= limit:
            break
    return found


# Words to ignore when comparing summaries for domain overlap
_STOP_WORDS = {
    "the",
    "a",
    "an",
    "and",
    "or",
    "is",
    "are",
    "was",
    "were",
    "be",
    "been",
    "for",
    "of",
    "in",
    "to",
    "with",
    "on",
    "at",
    "by",
    "from",
    "that",
    "this",
    "it",
    "its",
    "as",
    "not",
    "but",
    "if",
    "has",
    "have",
    "had",
    "do",
    "does",
    "did",
    "will",
    "would",
    "can",
    "could",
    "should",
    "may",
    "might",
    "file",
    "files",
    "code",
    "function",
    "functions",
    "class",
    "classes",
    "module",
    "modules",
    "package",
    "import",
    "imports",
    "export",
    "exports",
    "main",
    "entry",
    "point",
    "configuration",
    "config",
    "settings",
    "helper",
    "helpers",
    "utility",
    "utilities",
    "utils",
    "common",
    "shared",
    "handler",
    "handlers",
    "implements",
    "implementation",
    "defines",
    "provides",
    "manages",
    "handles",
    "contains",
    "includes",
    "using",
    "used",
}

# Component suffixes that suggest a repo is part of a larger system
_COMPONENT_SUFFIXES = {
    "service",
    "worker",
    "api",
    "web",
    "app",
    "frontend",
    "backend",
    "server",
    "client",
    "admin",
    "gateway",
    "proxy",
    "ingest",
    "consumer",
    "producer",
    "scheduler",
    "monitor",
    "dashboard",
    "cli",
    "sdk",
    "core",
    "lib",
    "common",
    "shared",
    "infra",
}


_OVERRIDES_SCHEMA = """
CREATE TABLE IF NOT EXISTS relationship_overrides (
    source_repo TEXT NOT NULL,
    target_repo TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'confirmed',
    created_at REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (source_repo, target_repo)
);

CREATE TABLE IF NOT EXISTS custom_edges (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_repo TEXT NOT NULL,
    target_repo TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL DEFAULT 0
);
"""


@dataclass
class RelationshipOverride:
    source_repo: str
    target_repo: str
    status: str  # "confirmed" or "denied"
    created_at: float = 0.0


@dataclass
class CustomEdge:
    id: int
    source_repo: str
    target_repo: str
    reason: str
    created_at: float = 0.0


_imported: set[tuple[int, str]] = set()


def _import_local_overrides(app_db: AppDatabase, path: str) -> None:
    """Copy a local ``_relationships.db`` into the database once.

    Runs on first use with a server database. Rows are copied only while the
    database's override and custom-edge tables are both empty, so a deployment
    moving to a server keeps what it had and a later start copies nothing.
    The file is read only and never changed or deleted.
    """
    key = (id(app_db), os.path.abspath(path))
    if key in _imported:
        return
    if not os.path.isfile(path):
        _imported.add(key)
        return
    try:
        local = sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro", uri=True)
        try:
            overrides = local.execute(
                "SELECT source_repo, target_repo, status, created_at FROM relationship_overrides "
                "ORDER BY source_repo, target_repo"
            ).fetchall()
            edges = local.execute(
                "SELECT source_repo, target_repo, reason, created_at FROM custom_edges ORDER BY id"
            ).fetchall()
        finally:
            local.close()
    except sqlite3.OperationalError as exc:
        # Locked, unreadable or briefly unavailable: the next store tries again.
        logger.warning("Could not read relationship overrides from %s: %s", path, exc)
        return
    except sqlite3.Error as exc:
        # Not a database, or corrupt: reading it again would not help.
        logger.warning("Could not read relationship overrides from %s: %s", path, exc)
        _imported.add(key)
        return
    try:
        copied = app_db.import_relationships(overrides, edges)
    except Exception as exc:
        # Left unmarked, so the next store tries again.
        logger.warning("Could not copy relationship overrides from %s: %s", path, exc)
        return
    if copied:
        logger.info(
            "Copied %d relationship overrides and %d custom edges from %s into the database",
            len(overrides),
            len(edges),
            path,
        )
    _imported.add(key)


class RelationshipStore:
    """Manages cross-repo relationships across an org's indexed repos.

    Overrides and custom edges live in the application database when
    ``DATABASE_URL`` names a server (or ``app_db`` is given), so every replica
    sees the same ones and nothing is written beside the indexes. An existing
    ``<index dir>/_relationships.db`` is copied in once, while the database
    tables are empty, and left in place. Without a server they stay in that
    file.
    """

    def __init__(self, index_dir: str | None = None, *, app_db: AppDatabase | None = None) -> None:
        self._index_dir = index_dir or os.environ.get("MIRA_INDEX_DIR", "/data/indexes")
        self._stores: dict[str, IndexStore] = {}
        os.makedirs(self._index_dir, exist_ok=True)
        if app_db is None and is_server(os.environ.get("DATABASE_URL", "")):
            from mira.dashboard.api import _app_db

            app_db = _app_db
        self._app_db = app_db
        self._overrides_db: sqlite3.Connection | None = None
        if app_db is not None:
            _import_local_overrides(app_db, os.path.join(self._index_dir, "_relationships.db"))
        if app_db is None:
            self._overrides_db = sqlite3.connect(os.path.join(self._index_dir, "_relationships.db"))
            self._overrides_db.execute("PRAGMA journal_mode=WAL")
            self._overrides_db.executescript(_OVERRIDES_SCHEMA)
            self._overrides_db.commit()
        self._scan_repos()

    def _scan_repos(self) -> None:
        """Open visible indexes and retain all identities for reference resolution."""
        server = is_server(os.environ.get("DATABASE_URL", ""))
        records = self._app_db.list_repos() if self._app_db else []
        controls = self._app_db.repository_controls() if self._app_db else {}
        keys = {RepositoryKey(r.platform, r.owner, r.repo) for r in records} | controls.keys()
        if server:
            stores = [(r.platform, r.owner, r.repo, "") for r in records if r.status == "ready"]
        else:
            stores = _iter_repo_dbs(self._index_dir)
        keys.update(RepositoryKey(p, o, r) for p, o, r, _ in stores)
        self._identities = RepositoryIdentities(keys)
        self._disabled = {key for key, state in controls.items() if not state.enabled}
        self._labels = {
            key: key.qualified if len(self._identities.by_slug[key.slug]) > 1 else key.slug
            for key in keys - self._disabled
        }
        self._keys_by_label = {label: key for key, label in self._labels.items()}
        for platform, owner, repo, path in stores:
            label = self._labels.get(RepositoryKey(platform, owner, repo))
            if not label or label in self._stores:
                continue
            try:
                self._stores[label] = (
                    IndexStore(path) if path else IndexStore.open(owner, repo, platform=platform)
                )
            except Exception as exc:
                logger.warning("Failed to open index for %s: %s", label, exc)

    def repo_key(self, label: str) -> RepositoryKey | None:
        return self._keys_by_label.get(label)

    def repo_label(self, owner: str, repo: str, platform: str = "") -> str:
        identity = f"{platform}:{owner}/{repo}" if platform else f"{owner}/{repo}"
        candidates = self._identities.candidates(identity)
        visible = [key for key in candidates if key in self._labels]
        if not visible:
            return ""
        selected = min(visible, key=lambda key: (PLATFORM_PREFERENCE.get(key.platform, 99), key))
        return self._labels[selected]

    def _resolved_label(self, reference: str, *, external: bool = False) -> str:
        candidates = self._identities.candidates(reference, external=external)
        if len(candidates) != 1:
            return ""
        return self._labels.get(next(iter(candidates)), "")

    def visible_endpoints(self, source: str, target: str) -> tuple[str, str] | None:
        left, right = self._resolved_label(source), self._resolved_label(target)
        return (left, right) if left and right else None

    def qualified_endpoints(self, execute, source: str, target: str) -> tuple[str, str]:
        """Validate both endpoints under the repository-catalog write lock."""
        controls = execute(
            "SELECT platform, owner, repo, enabled FROM repository_controls"
        ).fetchall()
        keys = {
            RepositoryKey(platform, owner, repo)
            for platform, owner, repo in execute(
                "SELECT platform, owner, repo FROM repos"
            ).fetchall()
        }
        keys.update(RepositoryKey(p, o, r) for p, o, r, _ in controls)
        keys.update(key for group in self._identities.by_slug.values() for key in group)
        disabled = {RepositoryKey(p, o, r) for p, o, r, enabled in controls if not enabled}
        identities = RepositoryIdentities(keys)
        endpoints = []
        for value in (source, target):
            candidates = identities.candidates(value)
            if len(candidates) > 1:
                raise ValueError(f"Repository {value!r} needs a platform")
            if not candidates or (key := next(iter(candidates))) in disabled:
                raise LookupError("Repository not found")
            endpoints.append(key.qualified)
        return endpoints[0], endpoints[1]

    @property
    def repos(self) -> list[str]:
        """All known indexed repos."""
        return sorted(self._stores.keys())

    def resolve_edges(
        self, *, batch_refs: bool = False, target_repo: str | None = None
    ) -> list[RepoEdge]:
        """Resolve external_refs into edges between known indexed repos.

        Respects overrides (denied edges are excluded) and includes custom edges.
        Stats can batch refs because it only uses counts and ref kinds. Review
        callers can scope resolution to a target while keeping the existing ref
        order when selecting samples for prompts.
        """
        if target_repo is not None and target_repo not in self._stores:
            return []

        denied = {
            (self._resolved_label(o.source_repo), self._resolved_label(o.target_repo))
            for o in self.list_overrides()
            if o.status == "denied"
        }

        edges: dict[tuple[str, str, str], RepoEdge] = {}

        for source_repo, store in self._stores.items():
            if target_repo is not None and (
                source_repo == target_repo or (source_repo, target_repo) in denied
            ):
                continue
            if batch_refs:
                refs_by_target = store.get_external_refs_by_target()
            else:
                refs_by_target = {
                    target: []
                    for target in store.get_all_external_targets()
                    if target_repo is None
                    or self._resolved_label(target, external=True) == target_repo
                }
                if target_repo is None:
                    paths = list(store.all_paths())
                else:
                    candidates: set[str] = set()
                    for target in refs_by_target:
                        candidates.update(store.get_external_ref_paths(target))
                    # Keep the legacy path traversal and per-path ref order.
                    # all_paths also excludes orphan refs in older indexes.
                    paths = (
                        [path for path in store.all_paths() if path in candidates]
                        if candidates
                        else []
                    )
                for ref in store.get_external_refs_for_paths(paths):
                    if ref.target in refs_by_target:
                        refs_by_target[ref.target].append(ref)

            for target_str, refs in refs_by_target.items():
                matched_repo = self._resolved_label(target_str, external=True)
                if target_repo is not None and matched_repo != target_repo:
                    continue
                if matched_repo in self._stores and matched_repo != source_repo:
                    if (source_repo, matched_repo) in denied:
                        continue
                    key = (source_repo, matched_repo, "external_ref")
                    if key not in edges:
                        edges[key] = RepoEdge(
                            source_repo=source_repo,
                            target_repo=matched_repo,
                            kind="external_ref",
                        )
                    edges[key].refs.extend(refs)

        for ce in self.list_custom_edges():
            source = self._resolved_label(ce.source_repo)
            target = self._resolved_label(ce.target_repo)
            if target_repo is not None and target != target_repo:
                continue
            if source not in self._stores or target not in self._stores or source == target:
                continue
            key = (source, target, "custom")
            if key not in edges and (source, target) not in denied:
                edges[key] = RepoEdge(source_repo=source, target_repo=target, kind="custom")

        return sorted(edges.values(), key=lambda e: (e.source_repo, e.target_repo))

    def get_related_repos(
        self, owner: str, repo: str, platform: str = ""
    ) -> list[tuple[str, str, list[RepoEdge]]]:
        """Get repos related to the given repo.

        Returns list of (repo_name, relationship_type, edges) tuples.
        relationship_type is "dependent", "dependency", or "same_group".
        """
        full_name = self.repo_label(owner, repo, platform)
        edges = self.resolve_edges()
        result: dict[str, tuple[str, list[RepoEdge]]] = {}

        for edge in edges:
            if edge.source_repo == full_name:
                key = edge.target_repo
                if key not in result:
                    result[key] = ("dependency", [])
                result[key][1].append(edge)
            elif edge.target_repo == full_name:
                key = edge.source_repo
                if key not in result:
                    result[key] = ("dependent", [])
                result[key][1].append(edge)

        groups = self.group_repos(self.repos)
        for group in groups:
            if full_name in group.repos:
                for repo_name in group.repos:
                    if repo_name != full_name and repo_name not in result:
                        result[repo_name] = ("same_group", [])

        return [(k, v[0], v[1]) for k, v in sorted(result.items())]

    def group_repos(
        self, repo_names: list[str], *, edges: list[RepoEdge] | None = None
    ) -> list[RepoGroup]:
        """Group repos using multiple content-aware signals.

        Combines four signals to determine groups:
        1. Mutual edges — repos that reference each other directly
        2. Shared dependencies — repos importing the same internal libraries
        3. Content similarity — overlapping domain keywords in file summaries
        4. Naming convention — prefix/suffix patterns (weakest signal, needs confirmation)

        Each candidate group needs at least 2 signals or 1 strong signal
        (mutual edges) to be accepted.
        """
        if edges is None:
            edges = self.resolve_edges()

        # Utility repos can't bridge unrelated groups: shared-lib being a
        # common dependency doesn't make its dependents related to each other.
        repo_deps: dict[str, set[str]] = {}
        for e in edges:
            repo_deps.setdefault(e.source_repo, set()).add(e.target_repo)
        utility_repos = self._detect_utility_repos(repo_names, repo_deps)

        pair_evidence: dict[frozenset[str], list[str]] = {}
        pair_scores: dict[frozenset[str], float] = {}

        def _add(pair: frozenset[str], evidence: str, score: float) -> None:
            pair_evidence.setdefault(pair, []).append(evidence)
            pair_scores[pair] = pair_scores.get(pair, 0.0) + score

        edge_pairs: dict[frozenset[str], list[str]] = {}
        for e in edges:
            if e.source_repo in utility_repos or e.target_repo in utility_repos:
                continue
            pair = frozenset([e.source_repo, e.target_repo])
            ref_kinds = {r.kind for r in e.refs}
            edge_pairs.setdefault(pair, []).extend(ref_kinds)

        for pair, kinds in edge_pairs.items():
            repos = sorted(pair)
            kind_str = ", ".join(sorted(set(kinds)))
            _add(pair, f"direct dependency ({kind_str})", 0.4)

            has_forward = any(
                e.source_repo == repos[0] and e.target_repo == repos[1]
                for e in edges
                if e.source_repo not in utility_repos and e.target_repo not in utility_repos
            )
            has_reverse = any(
                e.source_repo == repos[1] and e.target_repo == repos[0]
                for e in edges
                if e.source_repo not in utility_repos and e.target_repo not in utility_repos
            )
            if has_forward and has_reverse:
                _add(pair, "mutual references (A↔B)", 0.2)

        repo_list = [r for r in repo_names if r in self._stores]
        for i, repo_a in enumerate(repo_list):
            for repo_b in repo_list[i + 1 :]:
                deps_a = repo_deps.get(repo_a, set())
                deps_b = repo_deps.get(repo_b, set())
                shared = (deps_a & deps_b) - {repo_a, repo_b} - utility_repos
                if shared:
                    pair = frozenset([repo_a, repo_b])
                    shared_names = ", ".join(s.split("/")[-1] for s in sorted(shared))
                    _add(pair, f"shared dependencies: {shared_names}", 0.3)

        repo_keywords = self._extract_repo_keywords()
        for i, repo_a in enumerate(repo_list):
            for repo_b in repo_list[i + 1 :]:
                kw_a = repo_keywords.get(repo_a, set())
                kw_b = repo_keywords.get(repo_b, set())
                if kw_a and kw_b:
                    overlap = kw_a & kw_b
                    merged = kw_a | kw_b
                    if merged:
                        jaccard = len(overlap) / len(merged)
                        if jaccard >= 0.20 and len(overlap) >= 3:
                            pair = frozenset([repo_a, repo_b])
                            top_shared = sorted(overlap)[:5]
                            _add(
                                pair,
                                f"content overlap: {', '.join(top_shared)}",
                                min(jaccard * 1.5, 0.3),
                            )

        short_names: dict[str, str] = {}
        for full in repo_names:
            parts = full.split("/")
            short_names[parts[-1] if len(parts) >= 2 else full] = full

        name_groups: dict[str, list[str]] = {}
        for short, full in short_names.items():
            prefix = self._extract_group_prefix(short)
            if prefix:
                name_groups.setdefault(prefix, []).append(full)

        for prefix, members in name_groups.items():
            if len(members) >= 2:
                for i, a in enumerate(members):
                    for b in members[i + 1 :]:
                        pair = frozenset([a, b])
                        _add(pair, f"naming pattern: '{prefix}-*'", 0.15)

        MIN_SCORE = 0.3  # Need more than just a name match
        qualified_pairs = {pair for pair, score in pair_scores.items() if score >= MIN_SCORE}

        parent: dict[str, str] = {}

        def find(x: str) -> str:
            while parent.get(x, x) != x:
                parent[x] = parent.get(parent[x], parent[x])
                x = parent[x]
            return x

        def union(a: str, b: str) -> None:
            ra, rb = find(a), find(b)
            if ra != rb:
                parent[ra] = rb

        for pair in qualified_pairs:
            repos = list(pair)
            if len(repos) == 2:
                union(repos[0], repos[1])

        clusters: dict[str, list[str]] = {}
        all_in_pairs: set[str] = set()
        for pair in qualified_pairs:
            all_in_pairs.update(pair)
        for repo in all_in_pairs:
            root = find(repo)
            clusters.setdefault(root, []).append(repo)

        result: list[RepoGroup] = []
        for members in clusters.values():
            if len(members) < 2:
                continue

            members = sorted(members)

            all_evidence: list[str] = []
            total_score = 0.0
            for i, a in enumerate(members):
                for b in members[i + 1 :]:
                    pair = frozenset([a, b])
                    if pair in pair_evidence:
                        all_evidence.extend(pair_evidence[pair])
                    total_score = max(total_score, pair_scores.get(pair, 0.0))

            seen: set[str] = set()
            unique_evidence: list[str] = []
            for evidence in all_evidence:
                if evidence not in seen:
                    seen.add(evidence)
                    unique_evidence.append(evidence)

            group_name = self._derive_group_name(members, repo_keywords)

            result.append(
                RepoGroup(
                    name=group_name,
                    repos=members,
                    confidence=min(total_score, 1.0),
                    evidence=unique_evidence,
                )
            )

        return sorted(result, key=lambda g: (-g.confidence, g.name))

    def _detect_utility_repos(
        self, repo_names: list[str], repo_deps: dict[str, set[str]]
    ) -> set[str]:
        """Identify repos that are general utilities/shared libraries.

        A utility repo is one that:
        - Has a name suggesting shared/common/lib/infra purpose, OR
        - Is depended on by many repos (>= 3) but depends on few itself
        """
        utility_names = {"shared", "common", "lib", "core", "infra", "utils", "tools", "platform"}
        utility_repos: set[str] = set()

        dependents_count: dict[str, int] = {}
        for _source, targets in repo_deps.items():
            for t in targets:
                dependents_count[t] = dependents_count.get(t, 0) + 1

        for full_name in repo_names:
            short = full_name.split("/")[-1].lower()

            name_parts = re.split(r"[-._]", short)
            if any(part in utility_names for part in name_parts):
                utility_repos.add(full_name)
                continue

            # Topology heuristic: many dependents, few dependencies.
            n_dependents = dependents_count.get(full_name, 0)
            n_deps = len(repo_deps.get(full_name, set()))
            if n_dependents >= 3 and n_deps <= 1:
                utility_repos.add(full_name)

        return utility_repos

    def _extract_repo_keywords(self) -> dict[str, set[str]]:
        """Extract domain keywords from each repo's file summaries."""
        keywords: dict[str, set[str]] = {}

        for repo_name, store in self._stores.items():
            words: set[str] = set()
            for is_symbol, text in store.get_relationship_text():
                if is_symbol:
                    text = re.sub(r"([A-Z])", r" \1", text)
                words.update(re.findall(r"[a-z]{4,}", text.lower()))
            keywords[repo_name] = words - _STOP_WORDS

        return keywords

    def _derive_group_name(self, members: list[str], repo_keywords: dict[str, set[str]]) -> str:
        """Derive a meaningful group name from member repos.

        Preference order:
        1. Naming prefix (e.g. 'payments' from payments-service, payments-worker)
        2. Longest common prefix of repo names
        3. Shared domain keyword from summaries (filtered to avoid adjectives)
        """
        short_names = [m.split("/")[-1] for m in members]

        prefixes: Counter[str] = Counter()
        for short in short_names:
            prefix = self._extract_group_prefix(short)
            if prefix:
                prefixes[prefix] += 1

        if prefixes:
            best_prefix, count = prefixes.most_common(1)[0]
            if count >= 2:
                return best_prefix

        if len(short_names) >= 2:
            common = _longest_common_prefix(short_names)
            common = common.rstrip("-._")
            if len(common) >= 3:
                return common

        # Fall back to a shared domain keyword, filtered for marketing fluff.
        _FILLER_WORDS = {
            "comprehensive",
            "modern",
            "simple",
            "advanced",
            "complete",
            "lightweight",
            "robust",
            "flexible",
            "powerful",
            "fast",
            "small",
            "tiny",
            "minimal",
            "clean",
            "elegant",
            "beautiful",
            "generic",
            "basic",
            "standard",
            "default",
            "custom",
            "provides",
            "includes",
            "offers",
            "contains",
            "supports",
            "application",
            "project",
            "repository",
            "codebase",
        }
        if members:
            shared = set.intersection(*(repo_keywords.get(m, set()) for m in members))
            shared = {w for w in shared if w not in _FILLER_WORDS and len(w) >= 4}
            if shared:
                ranked = sorted(shared, key=lambda w: (-len(w), w))
                return ranked[0]

        return "+".join(short_names[:2])

    @staticmethod
    def _extract_group_prefix(name: str) -> str | None:
        """Extract a group prefix from a repo name.

        Splits on '-', '.', '_' and returns the prefix if the remainder
        looks like a component suffix.
        """
        for sep in ("-", ".", "_"):
            parts = name.split(sep)
            if len(parts) >= 2:
                suffix = parts[-1].lower()
                if suffix in _COMPONENT_SUFFIXES:
                    return sep.join(parts[:-1])

        return None

    def set_override(self, source_repo: str, target_repo: str, status: str) -> RelationshipOverride:
        """Confirm or deny an edge. Status must be 'confirmed' or 'denied'."""
        now = time.time()
        if self._app_db is not None:
            self._app_db.set_relationship_override(source_repo, target_repo, status, now)
        else:
            assert self._overrides_db is not None
            self._overrides_db.execute(
                "INSERT INTO relationship_overrides (source_repo, target_repo, status, created_at) "
                "VALUES (?, ?, ?, ?) ON CONFLICT(source_repo, target_repo) DO UPDATE SET status=?, created_at=?",
                (source_repo, target_repo, status, now, status, now),
            )
            self._overrides_db.commit()
        return RelationshipOverride(
            source_repo=source_repo, target_repo=target_repo, status=status, created_at=now
        )

    def delete_override(self, source_repo: str, target_repo: str) -> None:
        if self._app_db is not None:
            self._app_db.delete_relationship_override(source_repo, target_repo)
            return
        assert self._overrides_db is not None
        self._overrides_db.execute(
            "DELETE FROM relationship_overrides WHERE source_repo = ? AND target_repo = ?",
            (source_repo, target_repo),
        )
        self._overrides_db.commit()

    def list_overrides(self) -> list[RelationshipOverride]:
        if self._app_db is not None:
            rows = self._app_db.list_relationship_overrides()
        else:
            assert self._overrides_db is not None
            rows = self._overrides_db.execute(
                "SELECT source_repo, target_repo, status, created_at FROM relationship_overrides"
            ).fetchall()
        return [
            RelationshipOverride(source_repo=r[0], target_repo=r[1], status=r[2], created_at=r[3])
            for r in rows
        ]

    def add_custom_edge(self, source_repo: str, target_repo: str, reason: str) -> CustomEdge:
        now = time.time()
        if self._app_db is not None:
            row_id = self._app_db.add_custom_edge(source_repo, target_repo, reason, now)
        else:
            assert self._overrides_db is not None
            cur = self._overrides_db.execute(
                "INSERT INTO custom_edges (source_repo, target_repo, reason, created_at) VALUES (?, ?, ?, ?)",
                (source_repo, target_repo, reason, now),
            )
            self._overrides_db.commit()
            row_id = int(cur.lastrowid or 0)
        return CustomEdge(
            id=row_id,
            source_repo=source_repo,
            target_repo=target_repo,
            reason=reason,
            created_at=now,
        )

    def delete_custom_edge(self, edge_id: int) -> None:
        if self._app_db is not None:
            self._app_db.delete_custom_edge(edge_id)
            return
        assert self._overrides_db is not None
        self._overrides_db.execute("DELETE FROM custom_edges WHERE id = ?", (edge_id,))
        self._overrides_db.commit()

    def list_custom_edges(self) -> list[CustomEdge]:
        if self._app_db is not None:
            rows = self._app_db.list_custom_edges()
        else:
            assert self._overrides_db is not None
            rows = self._overrides_db.execute(
                "SELECT id, source_repo, target_repo, reason, created_at FROM custom_edges"
            ).fetchall()
        return [
            CustomEdge(id=r[0], source_repo=r[1], target_repo=r[2], reason=r[3], created_at=r[4])
            for r in rows
        ]

    def close(self) -> None:
        """Close all open stores."""
        for store in self._stores.values():
            store.close()
        self._stores.clear()
        if self._overrides_db is not None:
            self._overrides_db.close()


def _longest_common_prefix(strings: list[str]) -> str:
    """Find the longest common prefix among a list of strings."""
    if not strings:
        return ""
    prefix = strings[0]
    for s in strings[1:]:
        while not s.startswith(prefix):
            prefix = prefix[:-1]
            if not prefix:
                return ""
    return prefix
