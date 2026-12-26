"""Application database for auth (users, sessions).

Supports PostgreSQL via DATABASE_URL or SQLite fallback for local dev.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from mira.core.repository_control import RepositoryControl, RepositoryKey
from mira.db.url import backend
from mira.db.write_log import write_transaction

logger = logging.getLogger(__name__)

_RULE_SOURCE_NUMBERS = frozenset(
    {"synced_at", "checked_at", "attempt_at", "error_since", "pending_since", "cutover_at"}
)

_REPOSITORY_CONTROLS_SCHEMA = """
CREATE TABLE IF NOT EXISTS github_pending_pushes (
    push_id TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    repo TEXT NOT NULL,
    pushed_ref TEXT NOT NULL,
    queued_at DOUBLE PRECISION NOT NULL
);
CREATE TABLE IF NOT EXISTS github_file_counts (
    owner TEXT NOT NULL,
    repo TEXT NOT NULL,
    wanted TEXT NOT NULL,
    completed TEXT NOT NULL DEFAULT '',
    branch TEXT NOT NULL,
    lease_until DOUBLE PRECISION NOT NULL DEFAULT 0,
    PRIMARY KEY (owner, repo)
);
CREATE TABLE IF NOT EXISTS repository_controls (
    platform TEXT NOT NULL,
    owner TEXT NOT NULL,
    repo TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    generation BIGINT NOT NULL DEFAULT 0,
    changed_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    PRIMARY KEY (platform, owner, repo)
);
"""


def _visible_github_repo(table: str) -> str:
    # These tables are written by GitHub's webhook and backfill only.
    return (
        "NOT EXISTS (SELECT 1 FROM repository_controls rc WHERE rc.platform='github' "
        f"AND rc.owner=LOWER({table}.owner) AND rc.repo=LOWER({table}.repo) AND rc.enabled=0)"
    )


_SQLITE_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT UNIQUE NOT NULL,
    password_hash TEXT NOT NULL,
    is_admin INTEGER NOT NULL DEFAULT 0,
    theme TEXT NOT NULL DEFAULT 'dark',
    created_at REAL NOT NULL DEFAULT 0,
    last_login_at REAL NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS sessions (
    token TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at REAL NOT NULL DEFAULT 0,
    expires_at REAL NOT NULL DEFAULT 0
);

-- Every email a Google account has presented through IAP. The first account
-- keeps it. Claimed before the user exists, so keyed by Google account ID.
CREATE TABLE IF NOT EXISTS google_emails (
    email TEXT PRIMARY KEY,
    google_sub TEXT NOT NULL
);

-- Spent Google sign-in nonces (SHA-256 hashes), kept until they expire.
CREATE TABLE IF NOT EXISTS google_nonces (
    nonce_hash TEXT PRIMARY KEY,
    expires_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS repos (
    -- Code-hosting platform ('github' / 'gitlab'). Part of the key so the same
    -- owner/repo can exist on more than one platform.
    platform TEXT NOT NULL DEFAULT 'github',
    owner TEXT NOT NULL,
    repo TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    index_mode TEXT NOT NULL DEFAULT 'full',
    files_indexed INTEGER NOT NULL DEFAULT 0,
    file_count_estimate INTEGER NOT NULL DEFAULT 0,
    error TEXT NOT NULL DEFAULT '',
    installation_id INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL DEFAULT 0,
    -- Distinct from updated_at: only set when a real indexing run finishes.
    -- Container restarts and reconciliation passes touch updated_at without
    -- last_indexed_at, so the dashboard's "Indexed N ago" reflects actual
    -- indexing, not housekeeping.
    last_indexed_at REAL NOT NULL DEFAULT 0,
    -- Team coding conventions extracted from CONTRIBUTING.md / AGENTS.md /
    -- etc. at indexing time; injected into review prompts so Mira flags
    -- team-specific violations (not just generic best-practices).
    conventions TEXT NOT NULL DEFAULT '',
    -- Repo visibility; keeps private repo names out of the blast-radius
    -- section of a public repo's review. NULL = not yet known (treated as
    -- private until a sync/PR/install event records the real value).
    private INTEGER,
    PRIMARY KEY (platform, owner, repo)
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS pending_uninstalls (
    installation_id INTEGER PRIMARY KEY,
    owner TEXT NOT NULL,
    created_at REAL NOT NULL DEFAULT 0
);

-- One snapshot of each repository's Git rules at its default-branch head.
-- See mira.registry.repo_rules.mirror. cutover_revision is set once, when every active
-- dashboard rule has a verified Git equivalent, and never cleared.
CREATE TABLE IF NOT EXISTS repository_rule_sources (
    platform TEXT NOT NULL DEFAULT 'github',
    owner TEXT NOT NULL,
    repo TEXT NOT NULL,
    revision TEXT NOT NULL DEFAULT '',
    synced_at REAL NOT NULL DEFAULT 0,
    checked_at REAL NOT NULL DEFAULT 0,
    attempt_at REAL NOT NULL DEFAULT 0,
    error TEXT NOT NULL DEFAULT '',
    error_since REAL NOT NULL DEFAULT 0,
    pending_revision TEXT NOT NULL DEFAULT '',
    pending_since REAL NOT NULL DEFAULT 0,
    ruleset TEXT NOT NULL DEFAULT '',
    files TEXT NOT NULL DEFAULT '',
    inventory TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    cutover_revision TEXT NOT NULL DEFAULT '',
    cutover_at REAL NOT NULL DEFAULT 0,
    read_id TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (platform, owner, repo)
);

CREATE TABLE IF NOT EXISTS global_rules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    content TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at REAL NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS pr_review_progress (
    platform TEXT NOT NULL DEFAULT 'github',
    owner TEXT NOT NULL,
    repo TEXT NOT NULL,
    pr_number INTEGER NOT NULL,
    total_paths TEXT NOT NULL DEFAULT '[]',     -- JSON array of all paths in PR
    reviewed_paths TEXT NOT NULL DEFAULT '[]',  -- JSON array of paths reviewed so far
    skipped_paths TEXT NOT NULL DEFAULT '[]',   -- JSON array of paths intentionally skipped (low priority)
    chunk_index INTEGER NOT NULL DEFAULT 0,
    -- Head SHA of the most recent review on this PR. Round 2+ uses this
    -- as the base for an incremental diff so unchanged files aren't
    -- re-flagged after a new push.
    last_reviewed_sha TEXT NOT NULL DEFAULT '',
    updated_at REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (platform, owner, repo, pr_number)
);

-- ── Contributor analytics ──
-- People who contribute to indexed repos, keyed provider-agnostically so a
-- future non-GitHub provider slots in without a schema change.
CREATE TABLE IF NOT EXISTS contributors (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    provider TEXT NOT NULL DEFAULT 'github',
    external_login TEXT NOT NULL,
    -- Stable numeric id from the provider (GitHub user id). Survives a login
    -- rename, so a later migration can merge two logins that share an id.
    external_id INTEGER NOT NULL DEFAULT 0,
    display_name TEXT NOT NULL DEFAULT '',
    avatar_url TEXT NOT NULL DEFAULT '',
    is_bot INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL DEFAULT 0,
    UNIQUE (provider, external_login)
);

-- One row per atomic contribution event (PR opened/merged, commit, review).
-- The UNIQUE key makes both backfill and live webhooks idempotent: a re-run
-- or an overlapping webhook updates the row instead of double-counting.
CREATE TABLE IF NOT EXISTS contributions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    contributor_id INTEGER NOT NULL REFERENCES contributors(id) ON DELETE CASCADE,
    owner TEXT NOT NULL,
    repo TEXT NOT NULL,
    kind TEXT NOT NULL,            -- 'pr_opened' | 'pr_merged' | 'commit' | 'review'
    external_key TEXT NOT NULL,    -- 'pr:123' | 'prm:123' | 'commit:<sha>' | 'review:<id>'
    pr_number INTEGER NOT NULL DEFAULT 0,
    title TEXT NOT NULL DEFAULT '',
    additions INTEGER NOT NULL DEFAULT 0,
    deletions INTEGER NOT NULL DEFAULT 0,
    changed_files INTEGER NOT NULL DEFAULT 0,
    merged INTEGER NOT NULL DEFAULT 0,
    -- Epoch of when the event actually happened (authored/merged/committed),
    -- NOT ingest time — the heatmap buckets on this.
    event_at REAL NOT NULL DEFAULT 0,
    event_day TEXT NOT NULL DEFAULT '',  -- 'YYYY-MM-DD' UTC, denormalized from event_at
    created_at REAL NOT NULL DEFAULT 0,
    UNIQUE (owner, repo, kind, external_key)
);
CREATE INDEX IF NOT EXISTS idx_contrib_contributor ON contributions(contributor_id, event_at);
CREATE INDEX IF NOT EXISTS idx_contrib_repo ON contributions(owner, repo, event_at);

-- Pre-aggregated per-contributor/day rollup so the 365-day heatmap is one
-- indexed range scan rather than a GROUP BY over every commit row. Maintained
-- incrementally — only bumped when a contributions row is genuinely inserted.
CREATE TABLE IF NOT EXISTS contribution_days (
    contributor_id INTEGER NOT NULL REFERENCES contributors(id) ON DELETE CASCADE,
    day TEXT NOT NULL,            -- 'YYYY-MM-DD' UTC
    commits INTEGER NOT NULL DEFAULT 0,
    prs_opened INTEGER NOT NULL DEFAULT 0,
    prs_merged INTEGER NOT NULL DEFAULT 0,
    reviews INTEGER NOT NULL DEFAULT 0,
    total INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (contributor_id, day)
);

-- ── Review insights ──
-- One row per PR, tracking its review lifecycle for stale/throughput insights.
CREATE TABLE IF NOT EXISTS pull_requests (
    owner TEXT NOT NULL,
    repo TEXT NOT NULL,
    number INTEGER NOT NULL,
    author TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL DEFAULT 'open',   -- open | closed | merged
    draft INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL DEFAULT 0,   -- last activity; drives "stale"
    first_review_at REAL NOT NULL DEFAULT 0,  -- 0 = not yet reviewed
    merged_at REAL NOT NULL DEFAULT 0,
    closed_at REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (owner, repo, number)
);
CREATE INDEX IF NOT EXISTS idx_pr_state ON pull_requests(state);

-- One row per (PR, reviewer): when they were asked, when they first responded,
-- and their latest review state. Powers reviewer responsiveness + waiting-on.
CREATE TABLE IF NOT EXISTS pr_reviewers (
    owner TEXT NOT NULL,
    repo TEXT NOT NULL,
    pr_number INTEGER NOT NULL,
    reviewer TEXT NOT NULL,
    requested_at REAL NOT NULL DEFAULT 0,   -- 0 = not formally requested
    responded_at REAL NOT NULL DEFAULT 0,   -- 0 = hasn't reviewed yet
    state TEXT NOT NULL DEFAULT '',          -- approved | changes_requested | commented
    -- 1 = "rubber-stamp": an approval with no substantive body or inline comments
    bare_approval INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (owner, repo, pr_number, reviewer)
);

-- Cross-repo relationship overrides (confirm or deny an inferred edge) and
-- edges added by hand.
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

_PG_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id SERIAL PRIMARY KEY,
    username TEXT UNIQUE NOT NULL,
    password_hash TEXT NOT NULL,
    is_admin BOOLEAN NOT NULL DEFAULT FALSE,
    theme TEXT NOT NULL DEFAULT 'dark',
    created_at TIMESTAMPTZ DEFAULT NOW(),
    last_login_at DOUBLE PRECISION NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS sessions (
    token TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at TIMESTAMPTZ DEFAULT NOW(),
    expires_at TIMESTAMPTZ NOT NULL
);

CREATE TABLE IF NOT EXISTS google_emails (
    email TEXT PRIMARY KEY,
    google_sub TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS google_nonces (
    nonce_hash TEXT PRIMARY KEY,
    expires_at DOUBLE PRECISION NOT NULL
);

CREATE TABLE IF NOT EXISTS repos (
    platform TEXT NOT NULL DEFAULT 'github',
    owner TEXT NOT NULL,
    repo TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    index_mode TEXT NOT NULL DEFAULT 'full',
    files_indexed INTEGER NOT NULL DEFAULT 0,
    file_count_estimate INTEGER NOT NULL DEFAULT 0,
    error TEXT NOT NULL DEFAULT '',
    installation_id INTEGER NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ DEFAULT NOW(),
    updated_at TIMESTAMPTZ DEFAULT NOW(),
    -- Distinct from updated_at: only set when a real indexing run finishes.
    last_indexed_at TIMESTAMPTZ,
    -- Team coding conventions extracted at indexing time.
    conventions TEXT NOT NULL DEFAULT '',
    -- Repo visibility; keeps private repo names out of a public review.
    -- NULL = not yet known (treated as private until a sync records it).
    private BOOLEAN,
    PRIMARY KEY (platform, owner, repo)
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS pending_uninstalls (
    installation_id INTEGER PRIMARY KEY,
    owner TEXT NOT NULL,
    created_at TIMESTAMPTZ DEFAULT NOW()
);

-- One snapshot of each repository's Git rules at its default-branch head.
-- See mira.registry.repo_rules.mirror. cutover_revision is set once, when every active
-- dashboard rule has a verified Git equivalent, and never cleared.
CREATE TABLE IF NOT EXISTS repository_rule_sources (
    platform TEXT NOT NULL DEFAULT 'github',
    owner TEXT NOT NULL,
    repo TEXT NOT NULL,
    revision TEXT NOT NULL DEFAULT '',
    synced_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    checked_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    attempt_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    error TEXT NOT NULL DEFAULT '',
    error_since DOUBLE PRECISION NOT NULL DEFAULT 0,
    pending_revision TEXT NOT NULL DEFAULT '',
    pending_since DOUBLE PRECISION NOT NULL DEFAULT 0,
    ruleset TEXT NOT NULL DEFAULT '',
    files TEXT NOT NULL DEFAULT '',
    inventory TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    cutover_revision TEXT NOT NULL DEFAULT '',
    cutover_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    read_id TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (platform, owner, repo)
);

CREATE TABLE IF NOT EXISTS global_rules (
    id SERIAL PRIMARY KEY,
    title TEXT NOT NULL,
    content TEXT NOT NULL DEFAULT '',
    enabled BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ DEFAULT NOW(),
    updated_at TIMESTAMPTZ DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS pr_review_progress (
    platform TEXT NOT NULL DEFAULT 'github',
    owner TEXT NOT NULL,
    repo TEXT NOT NULL,
    pr_number INTEGER NOT NULL,
    total_paths TEXT NOT NULL DEFAULT '[]',
    reviewed_paths TEXT NOT NULL DEFAULT '[]',
    skipped_paths TEXT NOT NULL DEFAULT '[]',
    chunk_index INTEGER NOT NULL DEFAULT 0,
    last_reviewed_sha TEXT NOT NULL DEFAULT '',
    updated_at TIMESTAMPTZ DEFAULT NOW(),
    PRIMARY KEY (platform, owner, repo, pr_number)
);

-- ── Contributor analytics ── (see SQLite schema above for column rationale)
CREATE TABLE IF NOT EXISTS contributors (
    id SERIAL PRIMARY KEY,
    provider TEXT NOT NULL DEFAULT 'github',
    external_login TEXT NOT NULL,
    external_id BIGINT NOT NULL DEFAULT 0,
    display_name TEXT NOT NULL DEFAULT '',
    avatar_url TEXT NOT NULL DEFAULT '',
    is_bot BOOLEAN NOT NULL DEFAULT FALSE,
    created_at REAL NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL DEFAULT 0,
    UNIQUE (provider, external_login)
);

CREATE TABLE IF NOT EXISTS contributions (
    id SERIAL PRIMARY KEY,
    contributor_id INTEGER NOT NULL REFERENCES contributors(id) ON DELETE CASCADE,
    owner TEXT NOT NULL,
    repo TEXT NOT NULL,
    kind TEXT NOT NULL,
    external_key TEXT NOT NULL,
    pr_number INTEGER NOT NULL DEFAULT 0,
    title TEXT NOT NULL DEFAULT '',
    additions INTEGER NOT NULL DEFAULT 0,
    deletions INTEGER NOT NULL DEFAULT 0,
    changed_files INTEGER NOT NULL DEFAULT 0,
    merged BOOLEAN NOT NULL DEFAULT FALSE,
    event_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    event_day TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL DEFAULT 0,
    UNIQUE (owner, repo, kind, external_key)
);
CREATE INDEX IF NOT EXISTS idx_contrib_contributor ON contributions(contributor_id, event_at);
CREATE INDEX IF NOT EXISTS idx_contrib_repo ON contributions(owner, repo, event_at);

CREATE TABLE IF NOT EXISTS contribution_days (
    contributor_id INTEGER NOT NULL REFERENCES contributors(id) ON DELETE CASCADE,
    day TEXT NOT NULL,
    commits INTEGER NOT NULL DEFAULT 0,
    prs_opened INTEGER NOT NULL DEFAULT 0,
    prs_merged INTEGER NOT NULL DEFAULT 0,
    reviews INTEGER NOT NULL DEFAULT 0,
    total INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (contributor_id, day)
);

-- ── Review insights ── (see SQLite schema above for column rationale)
CREATE TABLE IF NOT EXISTS pull_requests (
    owner TEXT NOT NULL,
    repo TEXT NOT NULL,
    number INTEGER NOT NULL,
    author TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL DEFAULT 'open',
    draft INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL DEFAULT 0,
    first_review_at REAL NOT NULL DEFAULT 0,
    merged_at REAL NOT NULL DEFAULT 0,
    closed_at REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (owner, repo, number)
);
CREATE INDEX IF NOT EXISTS idx_pr_state ON pull_requests(state);

CREATE TABLE IF NOT EXISTS pr_reviewers (
    owner TEXT NOT NULL,
    repo TEXT NOT NULL,
    pr_number INTEGER NOT NULL,
    reviewer TEXT NOT NULL,
    requested_at REAL NOT NULL DEFAULT 0,
    responded_at REAL NOT NULL DEFAULT 0,
    state TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (owner, repo, pr_number, reviewer)
);

CREATE TABLE IF NOT EXISTS relationship_overrides (
    source_repo TEXT NOT NULL,
    target_repo TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'confirmed',
    created_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    PRIMARY KEY (source_repo, target_repo)
);

CREATE TABLE IF NOT EXISTS custom_edges (
    id SERIAL PRIMARY KEY,
    source_repo TEXT NOT NULL,
    target_repo TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    created_at DOUBLE PRECISION NOT NULL DEFAULT 0
);
"""

# Settings key recording that a local _relationships.db was copied in.
_RELATIONSHIPS_IMPORTED = "relationships_imported"

SESSION_DURATION = 86400 * 7  # 7 days
# How often an IAP user's last sign-in time is rewritten. IAP verifies every
# request, so this bounds the writes to one per user per interval.
IAP_SEEN_SECONDS = 600


@dataclass
class User:
    id: int
    username: str
    is_admin: bool = False
    theme: str = "dark"
    created_at: float = 0.0
    last_login_at: float = 0.0


@dataclass
class GlobalRule:
    """A global custom rule that applies to all repos in the org."""

    id: int
    title: str
    content: str
    enabled: bool = True
    created_at: float = 0.0
    updated_at: float = 0.0


@dataclass
class PRReviewProgress:
    """Tracks which files in a large PR have been reviewed across one or more
    review passes. Powers `@miracodeai review-rest` and (eventually) the
    auto-advance progressive flow."""

    owner: str
    repo: str
    pr_number: int
    total_paths: list[str]  # all paths in PR diff at last review
    reviewed_paths: list[str]  # paths reviewed so far
    skipped_paths: list[str]  # paths intentionally not reviewed (low priority)
    chunk_index: int = 0  # how many review passes have run for this PR
    updated_at: float = 0.0

    @property
    def is_complete(self) -> bool:
        return set(self.total_paths) <= set(self.reviewed_paths) | set(self.skipped_paths)

    @property
    def remaining_paths(self) -> list[str]:
        done = set(self.reviewed_paths) | set(self.skipped_paths)
        return [p for p in self.total_paths if p not in done]

    def within_total(self) -> PRReviewProgress:
        """Keep only reviewed and skipped paths that are in ``total_paths``.

        Reviewed and skipped paths accumulate across passes while
        ``total_paths`` is the latest diff, so a file a later push dropped must
        not leave the progress incomplete with nothing left to review. A row
        with no total is returned unchanged.
        """
        if not self.total_paths:
            return self
        current = set(self.total_paths)
        return replace(
            self,
            reviewed_paths=[p for p in self.reviewed_paths if p in current],
            skipped_paths=[p for p in self.skipped_paths if p in current],
        )


@dataclass
class RepoRecord:
    owner: str
    repo: str
    platform: str = "github"
    status: str = "pending"  # pending, indexing, ready, failed
    index_mode: str = "full"  # full, light, none
    files_indexed: int = 0
    file_count_estimate: int = 0
    error: str = ""
    installation_id: int = 0
    created_at: float = 0.0
    updated_at: float = 0.0
    last_indexed_at: float = 0.0  # 0.0 means never
    conventions: str = ""
    private: bool | None = None  # None = visibility not yet known


@dataclass
class Contributor:
    """A person who contributes to indexed repos, keyed by (provider, login)."""

    id: int
    provider: str
    external_login: str
    external_id: int = 0
    display_name: str = ""
    avatar_url: str = ""
    is_bot: bool = False
    created_at: float = 0.0
    updated_at: float = 0.0


@dataclass
class ContributionDay:
    """One day's contribution counts for a contributor (heatmap cell)."""

    day: str  # 'YYYY-MM-DD' in the zone the caller asked for
    commits: int = 0
    prs_opened: int = 0
    prs_merged: int = 0
    reviews: int = 0
    total: int = 0


# Valid contribution kinds and the contribution_days column each one rolls up.
_CONTRIB_KIND_COLUMNS = {
    "commit": "commits",
    "pr_opened": "prs_opened",
    "pr_merged": "prs_merged",
    "review": "reviews",
}


_DAY_SLOT_SECONDS = 900


def _epoch_to_day(event_at: float) -> str:
    """UTC 'YYYY-MM-DD' for an epoch timestamp — the stored ``event_day``."""
    return datetime.fromtimestamp(event_at, tz=UTC).strftime("%Y-%m-%d")


_PBKDF2_ITERATIONS = 600_000


def _hash_password(password: str) -> str:
    """PBKDF2-HMAC-SHA256 with a per-user random salt: 'pbkdf2$iterations$salt$hash'."""
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), _PBKDF2_ITERATIONS)
    return f"pbkdf2${_PBKDF2_ITERATIONS}${salt}${dk.hex()}"


def _verify_password(password: str, stored: str) -> bool:
    if stored.startswith("pbkdf2$"):
        _, iterations, salt, expected = stored.split("$")
        dk = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), int(iterations))
        return hmac.compare_digest(dk.hex(), expected)
    # Legacy static-salt SHA-256 (pre-0.7.1); upgraded on next successful login.
    legacy = hashlib.sha256(f"mira_salt_v1:{password}".encode()).hexdigest()
    return hmac.compare_digest(legacy, stored)


class AppDatabase:
    """Application database for users and sessions."""

    def __init__(self, url: str = "", admin_password: str = "") -> None:
        self._url = url
        self._admin_password = admin_password
        self._pg_conn = None
        self._pg_lock = threading.Lock()
        self._sqlite_conn: sqlite3.Connection | None = None
        self._sqlite_lock = threading.Lock()
        self._repository_lock = threading.RLock()
        self._deployment_secrets: dict[str, bytes] = {}

        kind = backend(url)
        if kind == "sqlite":
            self._init_sqlite(url)
        else:
            self._init_server(url, kind)

        self._ensure_default_admin()

    @contextmanager
    def worker_connection(self) -> Iterator[AppDatabase]:
        """Use an independent connection without rerunning migrations or seeding users."""
        from copy import copy

        if self._backend == "sqlite" and self._sqlite_path == ":memory:":
            yield self
            return
        worker = copy(self)
        worker._pg_lock = threading.Lock()
        worker._sqlite_lock = threading.Lock()
        worker._repository_lock = threading.RLock()
        if self._backend == "sqlite":
            worker._sqlite_conn = sqlite3.connect(self._sqlite_path)
            worker._sqlite_conn.execute("PRAGMA foreign_keys=ON")
        else:
            worker._pg_conn = None  # _live_pg_conn connects lazily
        try:
            yield worker
        finally:
            worker.close()

    def _init_sqlite(self, url: str) -> None:
        self._backend = "sqlite"
        if url.startswith("sqlite:///"):
            db_path = url[len("sqlite:///") :]
        elif url:
            db_path = url
        else:
            index_dir = os.environ.get("MIRA_INDEX_DIR", "./data/indexes")
            db_path = os.path.join(index_dir, "_app.db")
        parent = os.path.dirname(db_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._sqlite_path = db_path
        # Python 3.12+ can reuse a cached statement across simultaneous cursors
        # on this shared connection, returning empty tuples for control reads.
        self._sqlite_conn = sqlite3.connect(db_path, check_same_thread=False, cached_statements=0)
        self._sqlite_conn.execute("PRAGMA journal_mode=WAL")
        self._sqlite_conn.execute("PRAGMA foreign_keys=ON")
        self._sqlite_conn.executescript(_SQLITE_SCHEMA + _REPOSITORY_CONTROLS_SCHEMA)
        # Lightweight migrations for columns added after the original schema.
        # SQLite has no "IF NOT EXISTS" on ALTER, so we probe pragma_table_info.
        user_cols = {r[1] for r in self._sqlite_conn.execute("PRAGMA table_info(users)").fetchall()}
        if "last_login_at" not in user_cols:
            self._sqlite_conn.execute(
                "ALTER TABLE users ADD COLUMN last_login_at REAL NOT NULL DEFAULT 0"
            )
        if "google_sub" not in user_cols:
            self._sqlite_conn.execute("ALTER TABLE users ADD COLUMN google_sub TEXT")
        self._sqlite_conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_users_google_sub ON users(google_sub)"
        )
        cols = {r[1] for r in self._sqlite_conn.execute("PRAGMA table_info(repos)").fetchall()}
        if "last_indexed_at" not in cols:
            self._sqlite_conn.execute(
                "ALTER TABLE repos ADD COLUMN last_indexed_at REAL NOT NULL DEFAULT 0"
            )
        if "conventions" not in cols:
            self._sqlite_conn.execute(
                "ALTER TABLE repos ADD COLUMN conventions TEXT NOT NULL DEFAULT ''"
            )
        if "private" not in cols:
            # Nullable, no default — existing rows become NULL ("unknown"),
            # which the blast-radius filter treats as private until a sync
            # records the real visibility.
            self._sqlite_conn.execute("ALTER TABLE repos ADD COLUMN private INTEGER")
        progress_cols = {
            r[1]
            for r in self._sqlite_conn.execute("PRAGMA table_info(pr_review_progress)").fetchall()
        }
        if "last_reviewed_sha" not in progress_cols:
            self._sqlite_conn.execute(
                "ALTER TABLE pr_review_progress ADD COLUMN last_reviewed_sha TEXT NOT NULL DEFAULT ''"
            )
        # bare_approval (rubber-stamp flag) added to pr_reviewers post-launch.
        reviewer_cols = {
            r[1] for r in self._sqlite_conn.execute("PRAGMA table_info(pr_reviewers)").fetchall()
        }
        if reviewer_cols and "bare_approval" not in reviewer_cols:
            self._sqlite_conn.execute(
                "ALTER TABLE pr_reviewers ADD COLUMN bare_approval INTEGER NOT NULL DEFAULT 0"
            )
        # Adding `platform` to the primary key requires a table rebuild (SQLite
        # can't alter a PK in place). Rename the old table, recreate it from the
        # current schema, and copy rows in as 'github'.
        repos_needs_platform = "platform" not in cols
        progress_needs_platform = "platform" not in progress_cols
        if repos_needs_platform:
            self._sqlite_conn.execute("ALTER TABLE repos RENAME TO repos_old")
        if progress_needs_platform:
            self._sqlite_conn.execute(
                "ALTER TABLE pr_review_progress RENAME TO pr_review_progress_old"
            )
        if repos_needs_platform or progress_needs_platform:
            self._sqlite_conn.executescript(_SQLITE_SCHEMA)  # recreates the renamed tables
        if repos_needs_platform:
            self._sqlite_conn.execute(
                "INSERT INTO repos (platform, owner, repo, status, index_mode, files_indexed, "
                "file_count_estimate, error, installation_id, created_at, updated_at, "
                "last_indexed_at, conventions, private) "
                "SELECT 'github', owner, repo, status, index_mode, files_indexed, "
                "file_count_estimate, error, installation_id, created_at, updated_at, "
                "last_indexed_at, conventions, private FROM repos_old"
            )
            self._sqlite_conn.execute("DROP TABLE repos_old")
        if progress_needs_platform:
            self._sqlite_conn.execute(
                "INSERT INTO pr_review_progress (platform, owner, repo, pr_number, total_paths, "
                "reviewed_paths, skipped_paths, chunk_index, last_reviewed_sha, updated_at) "
                "SELECT 'github', owner, repo, pr_number, total_paths, reviewed_paths, "
                "skipped_paths, chunk_index, last_reviewed_sha, updated_at FROM pr_review_progress_old"
            )
            self._sqlite_conn.execute("DROP TABLE pr_review_progress_old")
        self._sqlite_conn.commit()
        logger.info("App database: SQLite at %s", db_path)

    def _init_server(self, url: str, kind: str) -> None:
        """Postgres or MySQL. MySQL runs this same SQL through ``mira.db.mysql``."""
        self._backend = kind
        label = "PostgreSQL" if kind == "postgres" else "MySQL"
        try:
            from mira.db.postgres import connect

            conn = connect(url)
            self._pg_conn = conn
            with conn.cursor() as cur:
                cur.execute(_PG_SCHEMA + _REPOSITORY_CONTROLS_SCHEMA)
                # Lightweight migration for columns added after launch.
                cur.execute(
                    "ALTER TABLE users ADD COLUMN IF NOT EXISTS "
                    "last_login_at DOUBLE PRECISION NOT NULL DEFAULT 0"
                )
                cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS google_sub TEXT")
                cur.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS idx_users_google_sub ON users(google_sub)"
                )
                cur.execute(
                    "ALTER TABLE repos ADD COLUMN IF NOT EXISTS last_indexed_at TIMESTAMPTZ"
                )
                cur.execute(
                    "ALTER TABLE repos ADD COLUMN IF NOT EXISTS conventions TEXT NOT NULL DEFAULT ''"
                )
                cur.execute("ALTER TABLE repos ADD COLUMN IF NOT EXISTS private BOOLEAN")
                cur.execute(
                    "ALTER TABLE pr_review_progress ADD COLUMN IF NOT EXISTS "
                    "last_reviewed_sha TEXT NOT NULL DEFAULT ''"
                )
                cur.execute(
                    "ALTER TABLE pr_reviewers ADD COLUMN IF NOT EXISTS "
                    "bare_approval INTEGER NOT NULL DEFAULT 0"
                )
                # Add `platform` to the key on existing DBs. Postgres can swap
                # the PK in place; guard so it only rebuilds when needed.
                cur.execute(
                    "ALTER TABLE repos ADD COLUMN IF NOT EXISTS "
                    "platform TEXT NOT NULL DEFAULT 'github'"
                )
                cur.execute(
                    "ALTER TABLE pr_review_progress ADD COLUMN IF NOT EXISTS "
                    "platform TEXT NOT NULL DEFAULT 'github'"
                )
                if kind == "mysql":
                    # No MySQL database predates the platform key; the base
                    # schema above already has it.
                    logger.info("App database: MySQL")
                    return
                # float4 rounds current epoch seconds by up to a minute, sometimes
                # moving a contribution across local midnight. Widen old tables once.
                cur.execute(
                    "DO $$ BEGIN IF EXISTS (SELECT 1 FROM pg_attribute "
                    "WHERE attrelid = 'contributions'::regclass AND attname = 'event_at' "
                    "AND atttypid = 'real'::regtype) THEN "
                    "ALTER TABLE contributions ALTER COLUMN event_at TYPE DOUBLE PRECISION; "
                    "END IF; END $$"
                )
                cur.execute(
                    "DO $$ BEGIN "
                    "IF NOT EXISTS (SELECT 1 FROM information_schema.key_column_usage "
                    "WHERE table_name='repos' AND column_name='platform' "
                    "AND constraint_name='repos_pkey') THEN "
                    "ALTER TABLE repos DROP CONSTRAINT IF EXISTS repos_pkey; "
                    "ALTER TABLE repos ADD CONSTRAINT repos_pkey PRIMARY KEY (platform, owner, repo); "
                    "END IF; END $$;"
                )
                cur.execute(
                    "DO $$ BEGIN "
                    "IF NOT EXISTS (SELECT 1 FROM information_schema.key_column_usage "
                    "WHERE table_name='pr_review_progress' AND column_name='platform' "
                    "AND constraint_name='pr_review_progress_pkey') THEN "
                    "ALTER TABLE pr_review_progress DROP CONSTRAINT IF EXISTS pr_review_progress_pkey; "
                    "ALTER TABLE pr_review_progress ADD CONSTRAINT pr_review_progress_pkey "
                    "PRIMARY KEY (platform, owner, repo, pr_number); END IF; END $$;"
                )
            logger.info("App database: PostgreSQL")
        except ImportError:
            install = (
                "pip install 'psycopg[binary]>=3.1'"
                if kind == "postgres"
                else "pip install 'mira-reviewer[mysql]'"
            )
            logger.warning(
                "%s driver not installed, falling back to SQLite. Install with: %s",
                label,
                install,
            )
            self._init_sqlite("")
        except Exception as exc:
            logger.warning("%s connection failed (%s), falling back to SQLite", label, exc)
            self._init_sqlite("")

    def _live_pg_conn(self) -> Any:
        """The server connection, reopened if it is missing or already closed.

        psycopg marks a connection closed once its socket breaks, and from
        then on ``cursor()`` raises before any statement runs, so the
        statement-level retry never gets a chance. A closed handle has no
        transaction left to protect. The caller holds ``_pg_lock``.
        """
        from mira.db.postgres import connect, reconnect

        if self._pg_conn is None:
            self._pg_conn = connect(self._url)
        elif self._pg_conn.closed:
            self._pg_conn = reconnect(self._url, self._pg_conn)
        return self._pg_conn

    @contextmanager
    def _pg_cursor(self) -> Iterator[Any]:
        """Yield a server (Postgres or MySQL) cursor that reconnects once on a lost connection."""
        from mira.db.postgres import ReconnectingCursor, reconnect

        def refresh() -> Any:
            with self._pg_lock:
                self._pg_conn = reconnect(self._url, self._pg_conn)
                return self._pg_conn

        with self._pg_lock:
            conn = self._live_pg_conn()
        with ReconnectingCursor(conn.cursor(), on_reconnect=refresh) as cur:
            yield cur

    def _pg_commit(self) -> None:
        with self._pg_lock:
            if self._pg_conn is not None:
                self._pg_conn.commit()

    def _ensure_default_admin(self) -> None:
        """Create the initial admin user if none exists. Never uses a fixed default
        password: takes the configured one, or generates a random one and writes it
        to a 0600 file (never to logs, which may be shipped to long-lived stores)."""
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            row = self._sqlite_conn.execute(
                "SELECT COUNT(*) FROM users WHERE is_admin = 1"
            ).fetchone()
            has_admin = row[0] > 0
        else:
            with self._pg_cursor() as cur:
                cur.execute("SELECT COUNT(*) FROM users WHERE is_admin = TRUE")
                row = cur.fetchone()
                has_admin = bool(row and row[0])
        if has_admin:
            self._warn_if_default_password()
            return
        if self._admin_password:
            self.create_user("admin", self._admin_password, is_admin=True)
            logger.info("Created admin user (password from ADMIN_PASSWORD)")
        else:
            password = secrets.token_urlsafe(16)
            # Written before create_user: if the write fails, startup fails and
            # no admin exists, so the next start retries cleanly.
            secrets_dir = os.environ.get("MIRA_INDEX_DIR", "./data/indexes")
            os.makedirs(secrets_dir, exist_ok=True)
            path = os.path.join(secrets_dir, "initial_admin_password")
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as f:
                f.write(password + "\n")
            self.create_user("admin", password, is_admin=True)
            logger.warning(
                "No ADMIN_PASSWORD set — created admin user with a generated password, "
                "written to %s (log in, change it, then delete the file)",
                path,
            )

    def _warn_if_default_password(self) -> None:
        """Flag deployments still carrying admin/admin (or the old .env.example value)."""
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            row = self._sqlite_conn.execute(
                "SELECT password_hash FROM users WHERE username = 'admin'"
            ).fetchone()
        else:
            with self._pg_cursor() as cur:
                cur.execute("SELECT password_hash FROM users WHERE username = 'admin'")
                row = cur.fetchone()
        if row and any(_verify_password(p, row[0]) for p in ("admin", "changeme")):
            logger.warning(
                "The 'admin' user has a well-known default password — change it immediately"
            )

    def create_user(self, username: str, password: str, is_admin: bool = False) -> User:
        pw_hash = _hash_password(password)
        now = time.time()
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            self._sqlite_conn.execute(
                "INSERT INTO users (username, password_hash, is_admin, created_at) VALUES (?, ?, ?, ?)",
                (username, pw_hash, int(is_admin), now),
            )
            self._sqlite_conn.commit()
            row_id = self._sqlite_conn.execute("SELECT last_insert_rowid()").fetchone()[0]
            return User(id=row_id, username=username, is_admin=is_admin, created_at=now)
        with self._pg_cursor() as cur:
            cur.execute(
                "INSERT INTO users (username, password_hash, is_admin) VALUES (%s, %s, %s) RETURNING id",
                (username, pw_hash, is_admin),
            )
            row = cur.fetchone()
            return User(id=row[0], username=username, is_admin=is_admin, created_at=now)

    def google_user(
        self, subject: str, email: str, is_admin: bool, *, claim_email: bool = False
    ) -> User | None:
        """Return the account bound to a Google subject, binding it on first sign-in.

        The first Google sign-in records the subject on the account whose
        username is the verified email (creating it if needed). Later sign-ins
        resolve by subject alone, so an address reassigned to a different Google
        account, or a password account already bound to another subject, is not
        taken over: the result is ``None``.

        An email claimed by another Google account is refused, whichever account
        presents it. ``claim_email`` also claims an unclaimed one.
        """
        for _ in range(2):
            try:
                return self._google_user(subject, email, is_admin, claim_email)
            except Exception as exc:
                from mira.registry.db import is_unique_violation

                # A concurrent first sign-in won the insert; resolve again.
                if not is_unique_violation(exc):
                    raise
        return None

    def iap_user(self, subject: str, email: str, is_admin: bool) -> User | None:
        """Resolve an IAP-verified Google account on each request.

        IAP's Google account ID is the Google ``sub``, so it binds and resolves
        as :meth:`google_user` does. Admin access follows the email, so each
        email an account presents is also claimed for it: a renamed account
        keeps its old and new addresses, and no other account can use either.
        An account whose email is claimed, whose admin flag is current and
        whose last sign-in was recorded within ``IAP_SEEN_SECONDS`` is read
        without writing.
        """
        sql = (
            "SELECT u.id, u.username, u.is_admin, u.theme, u.last_login_at "
            "FROM users u JOIN google_emails e ON e.google_sub = u.google_sub "
            "WHERE u.google_sub = ? AND e.email = ?"
        )
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            row = self._sqlite_conn.execute(sql, (subject, email)).fetchone()
        else:
            with self._pg_cursor() as cur:
                cur.execute(sql.replace("?", "%s"), (subject, email))
                row = cur.fetchone()
        if (
            row is not None
            and bool(row[2]) == is_admin
            and time.time() - float(row[4] or 0) < IAP_SEEN_SECONDS
        ):
            return User(
                id=row[0],
                username=row[1],
                is_admin=is_admin,
                theme=row[3],
                last_login_at=float(row[4] or 0),
            )
        return self.google_user(subject, email, is_admin, claim_email=True)

    def _google_user(
        self, subject: str, email: str, is_admin: bool, claim_email: bool
    ) -> User | None:
        now = time.time()

        def resolve(cur: Any, placeholder: str) -> User | None:
            def execute(sql: str, params: tuple) -> Any:
                cur.execute(sql.replace("?", placeholder), params)
                return cur

            def find_subject() -> Any:
                return execute(
                    "SELECT id, username, theme FROM users WHERE google_sub = ?", (subject,)
                ).fetchone()

            if claim_email:
                # Accounts older than google_emails own the email they are named by.
                named = execute(
                    "SELECT google_sub FROM users WHERE username = ?", (email,)
                ).fetchone()
                if named is None or named[0] in (None, subject):
                    execute(
                        "INSERT INTO google_emails (email, google_sub) VALUES (?, ?) "
                        "ON CONFLICT(email) DO NOTHING",
                        (email, subject),
                    )
            # Settle who owns the email before changing any user, so that a
            # refused account leaves nothing behind.
            owner = execute(
                "SELECT google_sub FROM google_emails WHERE email = ?", (email,)
            ).fetchone()
            if owner[0] != subject if owner else claim_email:
                return None
            row = find_subject()
            if row is None:
                existing = execute(
                    "SELECT google_sub FROM users WHERE username = ?", (email,)
                ).fetchone()
                if existing is None:
                    execute(
                        "INSERT INTO users (username, password_hash, google_sub, is_admin) "
                        "VALUES (?, '!', ?, ?)",
                        (email, subject, is_admin),
                    )
                elif existing[0] is None:
                    # Bind an unbound account only; never replace another subject.
                    execute(
                        "UPDATE users SET google_sub = ? WHERE username = ? AND google_sub IS NULL",
                        (subject, email),
                    )
                row = find_subject()
                if row is None:
                    return None
            execute(
                "UPDATE users SET is_admin = ?, last_login_at = ? WHERE id = ?",
                (is_admin, now, row[0]),
            )
            return User(
                id=row[0], username=row[1], theme=row[2], is_admin=is_admin, last_login_at=now
            )

        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            # First sign-ins arrive in parallel threads, and they share one connection:
            # without the lock, one that fails rolls back another's account.
            with self._sqlite_lock, self._sqlite_conn:
                return resolve(self._sqlite_conn.cursor(), "?")
        with self._pg_cursor() as cur:
            return resolve(cur, "%s")

    _GOOGLE_NONCE_SECRET_KEY = "google_nonce_secret"

    def deployment_secret(self, name: str) -> bytes:
        """The HMAC key stored as ``name``: one random value per deployment.

        Created on first use and shared through the settings table, so every
        replica and restart accepts what another one signed.
        """
        if (known := self._deployment_secrets.get(name)) is not None:
            return known
        sql = "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO NOTHING"
        params = (name, secrets.token_urlsafe(32))
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            with self._sqlite_conn:
                self._sqlite_conn.execute(sql, params)
        else:
            with self._pg_cursor() as cur:
                cur.execute(sql.replace("?", "%s"), params)
        # Read back so concurrent first uses all settle on the stored value.
        value = self.get_setting(name)
        if not value:
            raise RuntimeError(f"deployment secret {name} is missing")
        self._deployment_secrets[name] = value.encode()
        return self._deployment_secrets[name]

    def _google_nonce_mac(self, payload: str) -> str:
        digest = hmac.new(
            self.deployment_secret(self._GOOGLE_NONCE_SECRET_KEY),
            f"google-nonce.{payload}".encode(),
            hashlib.sha256,
        ).digest()
        return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()

    def issue_google_nonce(self, lifetime: float) -> str:
        """Return a signed one-time sign-in nonce. Writes nothing to the database.

        The nonce is ``<expiry>.<random>.<HMAC>``, so redemption can check it
        without any stored state for nonces that were never used.
        """
        payload = f"{int(time.time() + lifetime)}.{secrets.token_urlsafe(24)}"
        return f"{payload}.{self._google_nonce_mac(payload)}"

    def consume_google_nonce(self, nonce: str) -> bool:
        """Spend a nonce. True only for the first use of an unexpired nonce we signed.

        A spent nonce is recorded until it expires, so it cannot be used again.
        """
        expiry_text, _, rest = nonce.partition(".")
        random_part, _, mac = rest.partition(".")
        if not (expiry_text.isdigit() and random_part and mac):
            return False
        payload = f"{expiry_text}.{random_part}"
        if not hmac.compare_digest(mac.encode(), self._google_nonce_mac(payload).encode()):
            return False
        now = time.time()
        expires_at = float(expiry_text)
        if expires_at <= now:
            return False
        nonce_hash = hashlib.sha256(nonce.encode()).hexdigest()
        purge = "DELETE FROM google_nonces WHERE expires_at <= ?"
        spend = (
            "INSERT INTO google_nonces (nonce_hash, expires_at) VALUES (?, ?) "
            "ON CONFLICT(nonce_hash) DO NOTHING"
        )
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            with self._sqlite_conn:
                self._sqlite_conn.execute(purge, (now,))
                return self._sqlite_conn.execute(spend, (nonce_hash, expires_at)).rowcount == 1
        with self._pg_cursor() as cur:
            cur.execute(purge.replace("?", "%s"), (now,))
            cur.execute(spend.replace("?", "%s"), (nonce_hash, expires_at))
            return cur.rowcount == 1

    def authenticate(self, username: str, password: str) -> User | None:
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            row = self._sqlite_conn.execute(
                "SELECT id, username, is_admin, theme, created_at, password_hash "
                "FROM users WHERE username = ?",
                (username,),
            ).fetchone()
            if not row or not _verify_password(password, row[5]):
                return None
            user = User(
                id=row[0],
                username=row[1],
                is_admin=bool(row[2]),
                theme=row[3],
                created_at=row[4],
            )
            stored = row[5]
        else:
            with self._pg_cursor() as cur:
                cur.execute(
                    "SELECT id, username, is_admin, theme, password_hash "
                    "FROM users WHERE username = %s",
                    (username,),
                )
                row = cur.fetchone()
            if not row or not _verify_password(password, row[4]):
                return None
            user = User(id=row[0], username=row[1], is_admin=bool(row[2]), theme=row[3])
            stored = row[4]
        if not stored.startswith("pbkdf2$"):
            # Transparent upgrade of legacy SHA-256 hashes.
            self.update_password(user.id, password)
        return user

    def create_session(self, user_id: int, *, google: bool = False) -> str:
        token = secrets.token_urlsafe(32)
        if google:
            token = "google." + token
        now = time.time()
        expires = now + SESSION_DURATION
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            self._sqlite_conn.execute(
                "INSERT INTO sessions (token, user_id, created_at, expires_at) VALUES (?, ?, ?, ?)",
                (token, user_id, now, expires),
            )
            self._sqlite_conn.commit()
        else:
            with self._pg_cursor() as cur:
                cur.execute(
                    "INSERT INTO sessions (token, user_id, expires_at) VALUES (%s, %s, to_timestamp(%s))",
                    (token, user_id, expires),
                )
        return token

    def validate_session(self, token: str) -> User | None:
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            row = self._sqlite_conn.execute(
                "SELECT u.id, u.username, u.is_admin, u.theme, u.created_at FROM sessions s "
                "JOIN users u ON s.user_id = u.id "
                "WHERE s.token = ? AND s.expires_at > ?",
                (token, time.time()),
            ).fetchone()
            if row:
                return User(
                    id=row[0],
                    username=row[1],
                    is_admin=bool(row[2]),
                    theme=row[3],
                    created_at=row[4],
                )
            return None
        with self._pg_cursor() as cur:
            cur.execute(
                "SELECT u.id, u.username, u.is_admin, u.theme FROM sessions s "
                "JOIN users u ON s.user_id = u.id "
                "WHERE s.token = %s AND s.expires_at > NOW()",
                (token,),
            )
            row = cur.fetchone()
            if row:
                return User(id=row[0], username=row[1], is_admin=bool(row[2]), theme=row[3])
            return None

    def set_user_theme(self, user_id: int, theme: str) -> None:
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            self._sqlite_conn.execute("UPDATE users SET theme = ? WHERE id = ?", (theme, user_id))
            self._sqlite_conn.commit()
        else:
            with self._pg_cursor() as cur:
                cur.execute("UPDATE users SET theme = %s WHERE id = %s", (theme, user_id))

    def update_password(self, user_id: int, new_password: str) -> None:
        """Set a user's password to a new value (already-verified by caller)."""
        pw_hash = _hash_password(new_password)
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            self._sqlite_conn.execute(
                "UPDATE users SET password_hash = ? WHERE id = ?", (pw_hash, user_id)
            )
            self._sqlite_conn.commit()
        else:
            with self._pg_cursor() as cur:
                cur.execute("UPDATE users SET password_hash = %s WHERE id = %s", (pw_hash, user_id))
            # autocommit today, but this keeps the write safe if that changes.
            self._pg_commit()

    def record_login(self, user_id: int) -> None:
        """Stamp a user's last-login time (called on each successful login)."""
        now = time.time()
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            self._sqlite_conn.execute(
                "UPDATE users SET last_login_at = ? WHERE id = ?", (now, user_id)
            )
            self._sqlite_conn.commit()
        else:
            with self._pg_cursor() as cur:
                cur.execute("UPDATE users SET last_login_at = %s WHERE id = %s", (now, user_id))
            # autocommit today, but this keeps the write safe if that changes.
            self._pg_commit()

    def list_users(self) -> list[User]:
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            rows = self._sqlite_conn.execute(
                "SELECT id, username, is_admin, created_at, last_login_at FROM users ORDER BY id"
            ).fetchall()
            return [
                User(
                    id=r[0],
                    username=r[1],
                    is_admin=bool(r[2]),
                    created_at=r[3],
                    last_login_at=r[4],
                )
                for r in rows
            ]
        with self._pg_cursor() as cur:
            cur.execute("SELECT id, username, is_admin, last_login_at FROM users ORDER BY id")
            return [
                User(id=r[0], username=r[1], is_admin=bool(r[2]), last_login_at=r[3])
                for r in cur.fetchall()
            ]

    def delete_user(self, user_id: int) -> None:
        """Delete a user and release the emails its Google account claimed, or do neither."""
        emails = (
            "DELETE FROM google_emails "
            "WHERE google_sub = (SELECT google_sub FROM users WHERE id = ?)"
        )
        user = "DELETE FROM users WHERE id = ?"
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            with self._sqlite_conn:
                self._sqlite_conn.execute(emails, (user_id,))
                self._sqlite_conn.execute(user, (user_id,))
            return
        from mira.db.postgres import connect

        # Its own connection: other threads share the main one, and a reconnect
        # there could release the emails without deleting the user.
        with closing(connect(self._url)) as conn, write_transaction(conn):
            conn.execute(emails.replace("?", "%s"), (user_id,))
            conn.execute(user.replace("?", "%s"), (user_id,))

    def delete_session(self, token: str) -> None:
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            self._sqlite_conn.execute("DELETE FROM sessions WHERE token = ?", (token,))
            self._sqlite_conn.commit()
        else:
            with self._pg_cursor() as cur:
                cur.execute("DELETE FROM sessions WHERE token = %s", (token,))

    # ── Repos ──

    def repository_controls(self) -> dict[RepositoryKey, RepositoryControl]:
        sql = (
            "SELECT platform, owner, repo, enabled, generation, changed_at FROM repository_controls"
        )
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            rows = self._sqlite_conn.execute(sql).fetchall()
        else:
            with self._pg_cursor() as cur:
                cur.execute(sql)
                rows = cur.fetchall()
        return {
            RepositoryKey(platform, owner, repo): RepositoryControl(bool(enabled), generation, at)
            for platform, owner, repo, enabled, generation, at in rows
        }

    def repository_control(self, key: RepositoryKey) -> RepositoryControl:
        sql = (
            "SELECT enabled, generation, changed_at FROM repository_controls "
            "WHERE platform=? AND owner=? AND repo=?"
        )
        values = (key.platform, key.owner, key.repo)
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            row = self._sqlite_conn.execute(sql, values).fetchone()
        else:
            with self._pg_cursor() as cur:
                cur.execute(sql.replace("?", "%s"), values)
                row = cur.fetchone()
        return RepositoryControl(bool(row[0]), row[1], row[2]) if row else RepositoryControl()

    def list_visible_repos(self) -> list[RepoRecord]:
        disabled = self.disabled_repository_keys()
        return [
            record
            for record in self.list_repos()
            if RepositoryKey(record.platform, record.owner, record.repo) not in disabled
        ]

    def disabled_repository_keys(self) -> frozenset[RepositoryKey]:
        return frozenset(
            key for key, state in self.repository_controls().items() if not state.enabled
        )

    @contextmanager
    def repository_transaction(self) -> Iterator[Callable]:
        """Serialize catalog and control changes across workers."""
        from contextlib import closing, nullcontext

        with self._repository_lock:
            if self._backend == "sqlite":
                assert self._sqlite_conn is not None
                connection = (
                    nullcontext(self._sqlite_conn)
                    if self._sqlite_path == ":memory:"
                    else closing(sqlite3.connect(self._sqlite_path))
                )
                with connection as conn, conn:
                    conn.execute("BEGIN IMMEDIATE")
                    yield conn.execute
                return

            from mira.db.postgres import connect

            # connect() uses the MySQL adapter when appropriate. The adapter
            # translates the advisory lock and releases it with the transaction.
            with closing(connect(self._url)) as conn, write_transaction(conn), conn.cursor() as cur:
                cur.execute("SELECT pg_advisory_xact_lock(hashtext('repository_controls'))")

                def execute(sql: str, values: tuple = ()) -> Any:
                    cur.execute(sql.replace("?", "%s"), values)
                    return cur

                yield execute

    @staticmethod
    def write_repository_control(
        execute: Callable, key: RepositoryKey, enabled: bool, generation: int
    ) -> RepositoryControl:
        now = time.time()
        execute(
            "INSERT INTO repository_controls (platform, owner, repo, enabled, generation, changed_at) "
            "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(platform, owner, repo) DO UPDATE SET "
            "enabled=excluded.enabled, generation=excluded.generation, changed_at=excluded.changed_at",
            (key.platform, key.owner, key.repo, int(enabled), generation, now),
        )
        return RepositoryControl(enabled, generation, now)

    def register_repo(
        self, owner: str, repo: str, installation_id: int = 0, platform: str = "github"
    ) -> RepoRecord:
        now = time.time()
        with self.repository_transaction() as execute:
            if self._backend == "sqlite":
                execute(
                    "INSERT INTO repos (platform, owner, repo, installation_id, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(platform, owner, repo) DO UPDATE SET "
                    "installation_id=excluded.installation_id, updated_at=excluded.updated_at",
                    (platform, owner, repo, installation_id, now, now),
                )
            else:
                execute(
                    "INSERT INTO repos (platform, owner, repo, installation_id) VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(platform, owner, repo) DO UPDATE SET "
                    "installation_id=EXCLUDED.installation_id, updated_at=NOW()",
                    (platform, owner, repo, installation_id),
                )
        return RepoRecord(
            owner=owner,
            repo=repo,
            platform=platform,
            installation_id=installation_id,
            created_at=now,
            updated_at=now,
        )

    def set_repo_status(
        self,
        owner: str,
        repo: str,
        status: str,
        files_indexed: int = 0,
        error: str = "",
        bump_last_indexed: bool = False,
        platform: str = "github",
    ) -> None:
        """Update a repo's status row.

        ``bump_last_indexed=True`` is reserved for callers that just
        completed a real indexing run — it sets ``last_indexed_at=NOW()``,
        which the dashboard surfaces as "Indexed N ago". Status-only
        updates (reconciliation, in-progress flips, error states) leave
        that timestamp untouched so the UI doesn't lie.
        """
        now = time.time()
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            if bump_last_indexed:
                self._sqlite_conn.execute(
                    "UPDATE repos SET status=?, files_indexed=?, error=?, "
                    "updated_at=?, last_indexed_at=? WHERE platform=? AND owner=? AND repo=?",
                    (status, files_indexed, error, now, now, platform, owner, repo),
                )
            else:
                self._sqlite_conn.execute(
                    "UPDATE repos SET status=?, files_indexed=?, error=?, "
                    "updated_at=? WHERE platform=? AND owner=? AND repo=?",
                    (status, files_indexed, error, now, platform, owner, repo),
                )
            self._sqlite_conn.commit()
        else:
            with self._pg_cursor() as cur:
                if bump_last_indexed:
                    cur.execute(
                        "UPDATE repos SET status=%s, files_indexed=%s, error=%s, "
                        "updated_at=NOW(), last_indexed_at=NOW() "
                        "WHERE platform=%s AND owner=%s AND repo=%s",
                        (status, files_indexed, error, platform, owner, repo),
                    )
                else:
                    cur.execute(
                        "UPDATE repos SET status=%s, files_indexed=%s, error=%s, "
                        "updated_at=NOW() WHERE platform=%s AND owner=%s AND repo=%s",
                        (status, files_indexed, error, platform, owner, repo),
                    )

    # ── Pending uninstalls ──

    def add_pending_uninstall(self, installation_id: int, owner: str) -> None:
        now = time.time()
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            self._sqlite_conn.execute(
                "INSERT INTO pending_uninstalls (installation_id, owner, created_at) VALUES (?, ?, ?) "
                "ON CONFLICT(installation_id) DO NOTHING",
                (installation_id, owner, now),
            )
            self._sqlite_conn.commit()
        else:
            with self._pg_cursor() as cur:
                cur.execute(
                    "INSERT INTO pending_uninstalls (installation_id, owner) VALUES (%s, %s) "
                    "ON CONFLICT(installation_id) DO NOTHING",
                    (installation_id, owner),
                )

    def list_pending_uninstalls(self) -> list[tuple[int, str]]:
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            rows = self._sqlite_conn.execute(
                "SELECT installation_id, owner FROM pending_uninstalls"
            ).fetchall()
            return [(r[0], r[1]) for r in rows]
        with self._pg_cursor() as cur:
            cur.execute("SELECT installation_id, owner FROM pending_uninstalls")
            return [(r[0], r[1]) for r in cur.fetchall()]

    def remove_pending_uninstall(self, installation_id: int) -> None:
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            self._sqlite_conn.execute(
                "DELETE FROM pending_uninstalls WHERE installation_id=?",
                (installation_id,),
            )
            self._sqlite_conn.commit()
        else:
            with self._pg_cursor() as cur:
                cur.execute(
                    "DELETE FROM pending_uninstalls WHERE installation_id=%s",
                    (installation_id,),
                )

    def delete_repos_by_installation(self, installation_id: int) -> int:
        with self.repository_transaction() as execute:
            return self._remove_repos(execute, "installation_id=?", (installation_id,))

    def delete_repo(self, owner: str, repo: str, platform: str = "github") -> None:
        with self.repository_transaction() as execute:
            self._remove_repos(
                execute,
                "platform=? AND owner=? AND repo=?",
                (platform, owner, repo),
            )

    @staticmethod
    def _remove_repos(execute: Callable, where: str, values: tuple) -> int:
        rows = execute(f"SELECT platform, owner, repo FROM repos WHERE {where}", values).fetchall()
        for platform, owner, repo in rows:
            if platform == "github":
                execute("DELETE FROM github_file_counts WHERE owner=? AND repo=?", (owner, repo))
                execute("DELETE FROM github_pending_pushes WHERE owner=? AND repo=?", (owner, repo))
            key = RepositoryKey(platform, owner, repo)
            execute(
                "INSERT INTO repository_controls (platform, owner, repo) VALUES (?, ?, ?) "
                "ON CONFLICT(platform, owner, repo) DO NOTHING",
                (key.platform, key.owner, key.repo),
            )
        return execute(f"DELETE FROM repos WHERE {where}", values).rowcount

    def set_repo_file_count(
        self, owner: str, repo: str, count: int, platform: str = "github"
    ) -> None:
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            self._sqlite_conn.execute(
                "UPDATE repos SET file_count_estimate=? WHERE platform=? AND owner=? AND repo=?",
                (count, platform, owner, repo),
            )
            self._sqlite_conn.commit()
        else:
            with self._pg_cursor() as cur:
                cur.execute(
                    "UPDATE repos SET file_count_estimate=%s WHERE platform=%s AND owner=%s AND repo=%s",
                    (count, platform, owner, repo),
                )

    def set_repo_index_mode(
        self, owner: str, repo: str, mode: str, platform: str = "github"
    ) -> None:
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            self._sqlite_conn.execute(
                "UPDATE repos SET index_mode=? WHERE platform=? AND owner=? AND repo=?",
                (mode, platform, owner, repo),
            )
            self._sqlite_conn.commit()
        else:
            with self._pg_cursor() as cur:
                cur.execute(
                    "UPDATE repos SET index_mode=%s WHERE platform=%s AND owner=%s AND repo=%s",
                    (mode, platform, owner, repo),
                )

    @staticmethod
    def _sqlite_row_to_repo(row) -> RepoRecord:
        """Map a SELECT row (sqlite backend) to a RepoRecord."""
        return RepoRecord(
            owner=row[0],
            repo=row[1],
            status=row[2],
            index_mode=row[3],
            files_indexed=row[4],
            file_count_estimate=row[5],
            error=row[6],
            installation_id=row[7],
            created_at=row[8],
            updated_at=row[9],
            last_indexed_at=row[10] or 0.0,
            conventions=row[11] or "",
            private=(None if row[12] is None else bool(row[12])),
            platform=row[13],
        )

    @staticmethod
    def _pg_row_to_repo(row) -> RepoRecord:
        """Map a SELECT row (postgres backend) to a RepoRecord.

        Postgres returns timestamptz as datetime; downstream code
        expects epoch float. Coerce here.
        """
        return RepoRecord(
            owner=row[0],
            repo=row[1],
            status=row[2],
            index_mode=row[3],
            files_indexed=row[4],
            file_count_estimate=row[5],
            error=row[6],
            installation_id=row[7],
            created_at=row[8].timestamp() if row[8] else 0.0,
            updated_at=row[9].timestamp() if row[9] else 0.0,
            last_indexed_at=row[10].timestamp() if row[10] else 0.0,
            conventions=row[11] or "",
            private=(None if row[12] is None else bool(row[12])),
            platform=row[13],
        )

    def list_repos(self) -> list[RepoRecord]:
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            rows = self._sqlite_conn.execute(
                "SELECT owner, repo, status, index_mode, files_indexed, file_count_estimate, "
                "error, installation_id, created_at, updated_at, last_indexed_at, conventions, private, "
                "platform FROM repos ORDER BY owner, repo"
            ).fetchall()
            return [self._sqlite_row_to_repo(r) for r in rows]
        with self._pg_cursor() as cur:
            cur.execute(
                "SELECT owner, repo, status, index_mode, files_indexed, file_count_estimate, "
                "error, installation_id, created_at, updated_at, last_indexed_at, conventions, private, "
                "platform FROM repos ORDER BY owner, repo"
            )
            return [self._pg_row_to_repo(r) for r in cur.fetchall()]

    def get_repo(self, owner: str, repo: str, platform: str = "github") -> RepoRecord | None:
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            row = self._sqlite_conn.execute(
                "SELECT owner, repo, status, index_mode, files_indexed, file_count_estimate, "
                "error, installation_id, created_at, updated_at, last_indexed_at, conventions, private, "
                "platform FROM repos WHERE platform=? AND owner=? AND repo=?",
                (platform, owner, repo),
            ).fetchone()
            if row:
                return self._sqlite_row_to_repo(row)
            return None
        with self._pg_cursor() as cur:
            cur.execute(
                "SELECT owner, repo, status, index_mode, files_indexed, file_count_estimate, "
                "error, installation_id, created_at, updated_at, last_indexed_at, conventions, private, "
                "platform FROM repos WHERE platform=%s AND owner=%s AND repo=%s",
                (platform, owner, repo),
            )
            row = cur.fetchone()
            if row:
                return self._pg_row_to_repo(row)
            return None

    def get_repo_any_platform(self, owner: str, repo: str) -> list[RepoRecord]:
        """Look up every repo matching (owner, repo) across all platforms.

        Returns one ``RepoRecord`` per platform that hosts the given
        owner/repo (typically 0 or 1 entries; at most one per platform).
        When more than one is returned the caller decides how to
        disambiguate — see ``_platform_pref`` callers in the dashboard
        routers, which prefer github → gitlab → forgejo.

        Single query replacing the former triple ``get_repo`` fallback
        (github → gitlab → forgejo). That pattern made 3 sequential SQLite
        calls on a threadpool worker, and the widened window collided with
        event-loop-thread access — producing ``InterfaceError`` on Forgejo
        repos (which always miss the github lookup and hit all three).
        """
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            rows = self._sqlite_conn.execute(
                "SELECT owner, repo, status, index_mode, files_indexed, file_count_estimate, "
                "error, installation_id, created_at, updated_at, last_indexed_at, conventions, private, "
                "platform FROM repos WHERE owner=? AND repo=?",
                (owner, repo),
            ).fetchall()
            return [self._sqlite_row_to_repo(r) for r in rows]
        with self._pg_cursor() as cur:
            cur.execute(
                "SELECT owner, repo, status, index_mode, files_indexed, file_count_estimate, "
                "error, installation_id, created_at, updated_at, last_indexed_at, conventions, private, "
                "platform FROM repos WHERE owner=%s AND repo=%s",
                (owner, repo),
            )
            return [self._pg_row_to_repo(r) for r in cur.fetchall()]

    def set_repo_conventions(
        self, owner: str, repo: str, conventions: str, platform: str = "github"
    ) -> None:
        """Store the team-conventions string for a repo. Called by the
        indexer after extracting from CONTRIBUTING.md / AGENTS.md / etc."""
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            self._sqlite_conn.execute(
                "UPDATE repos SET conventions=? WHERE platform=? AND owner=? AND repo=?",
                (conventions, platform, owner, repo),
            )
            self._sqlite_conn.commit()
        else:
            with self._pg_cursor() as cur:
                cur.execute(
                    "UPDATE repos SET conventions=%s WHERE platform=%s AND owner=%s AND repo=%s",
                    (conventions, platform, owner, repo),
                )

    def set_repo_visibility(
        self, owner: str, repo: str, private: bool, platform: str = "github"
    ) -> None:
        """Record a repo's visibility. Updates the existing row only;
        no-op if the repo isn't registered yet (it'll be set on next sync)."""
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            self._sqlite_conn.execute(
                "UPDATE repos SET private=? WHERE platform=? AND owner=? AND repo=?",
                (1 if private else 0, platform, owner, repo),
            )
            self._sqlite_conn.commit()
        else:
            with self._pg_cursor() as cur:
                cur.execute(
                    "UPDATE repos SET private=%s WHERE platform=%s AND owner=%s AND repo=%s",
                    (private, platform, owner, repo),
                )
            # Explicit commit mirrors set_last_reviewed_sha — the connection is
            # autocommit today, but this keeps the write safe if that changes.
            self._pg_commit()

    # ── Settings ──

    def get_setting(self, key: str) -> str | None:
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            row = self._sqlite_conn.execute(
                "SELECT value FROM settings WHERE key=?", (key,)
            ).fetchone()
            return row[0] if row else None
        with self._pg_cursor() as cur:
            cur.execute("SELECT value FROM settings WHERE key=%s", (key,))
            row = cur.fetchone()
            return row[0] if row else None

    def set_setting(self, key: str, value: str) -> None:
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            self._sqlite_conn.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )
            self._sqlite_conn.commit()
        else:
            with self._pg_cursor() as cur:
                cur.execute(
                    "INSERT INTO settings (key, value) VALUES (%s, %s) ON CONFLICT(key) DO UPDATE SET value=EXCLUDED.value",
                    (key, value),
                )

    @property
    def setup_complete(self) -> bool:
        return self.get_setting("setup_complete") == "true"

    # JSON-blobbed under one settings row — schema doesn't churn when
    # ReviewConfig / FilterConfig grow new fields.
    _GLOBAL_OVERRIDES_KEY = "global_review_overrides"

    def get_global_review_overrides(self) -> dict[str, Any]:
        """Return the admin-set runtime overrides, or {} if none."""
        raw = self.get_setting(self._GLOBAL_OVERRIDES_KEY)
        if not raw:
            return {}
        try:
            data = json.loads(raw)
            return data if isinstance(data, dict) else {}
        except json.JSONDecodeError:
            return {}

    def set_global_review_overrides(self, overrides: dict[str, Any]) -> None:
        """Replace the admin-set runtime overrides. Pass `{}` to clear."""
        self.set_setting(self._GLOBAL_OVERRIDES_KEY, json.dumps(overrides))

    # Outbound webhooks live in their own settings row (not in the review
    # overrides blob) so their secret URLs never leak into the effective-config
    # dump returned by GET /api/admin/settings.
    _WEBHOOKS_KEY = "webhooks"

    def get_webhooks(self) -> list[dict[str, Any]]:
        """Return the configured outbound webhooks, or [] if none."""
        raw = self.get_setting(self._WEBHOOKS_KEY)
        if not raw:
            return []
        try:
            data = json.loads(raw)
            return data if isinstance(data, list) else []
        except json.JSONDecodeError:
            return []

    def set_webhooks(self, webhooks: list[dict[str, Any]]) -> None:
        """Replace the configured outbound webhooks. Pass `[]` to clear."""
        self.set_setting(self._WEBHOOKS_KEY, json.dumps(webhooks))

    def mark_setup_complete(self) -> None:
        self.set_setting("setup_complete", "true")

    # ── Global rules ──

    def list_global_rules(self) -> list[GlobalRule]:
        """List all global rules."""
        if self._backend == "sqlite":
            rows = self._sqlite_conn.execute(
                "SELECT id, title, content, enabled, created_at, updated_at "
                "FROM global_rules ORDER BY updated_at DESC"
            ).fetchall()
        else:
            with self._pg_cursor() as cur:
                cur.execute(
                    "SELECT id, title, content, enabled, created_at, updated_at "
                    "FROM global_rules ORDER BY updated_at DESC"
                )
                rows = cur.fetchall()
        return [
            GlobalRule(
                id=r[0],
                title=r[1],
                content=r[2],
                enabled=bool(r[3]),
                created_at=r[4] if isinstance(r[4], float) else r[4].timestamp() if r[4] else 0.0,
                updated_at=r[5] if isinstance(r[5], float) else r[5].timestamp() if r[5] else 0.0,
            )
            for r in rows
        ]

    def get_global_rule(self, rule_id: int) -> GlobalRule | None:
        if self._backend == "sqlite":
            row = self._sqlite_conn.execute(
                "SELECT id, title, content, enabled, created_at, updated_at "
                "FROM global_rules WHERE id = ?",
                (rule_id,),
            ).fetchone()
        else:
            with self._pg_cursor() as cur:
                cur.execute(
                    "SELECT id, title, content, enabled, created_at, updated_at "
                    "FROM global_rules WHERE id = %s",
                    (rule_id,),
                )
                row = cur.fetchone()
        if not row:
            return None
        return GlobalRule(
            id=row[0],
            title=row[1],
            content=row[2],
            enabled=bool(row[3]),
            created_at=row[4]
            if isinstance(row[4], float)
            else row[4].timestamp()
            if row[4]
            else 0.0,
            updated_at=row[5]
            if isinstance(row[5], float)
            else row[5].timestamp()
            if row[5]
            else 0.0,
        )

    def upsert_global_rule(
        self,
        title: str,
        content: str,
        rule_id: int | None = None,
    ) -> GlobalRule:
        import time

        now = time.time()
        if self._backend == "sqlite":
            if rule_id:
                self._sqlite_conn.execute(
                    "UPDATE global_rules SET title=?, content=?, updated_at=? WHERE id=?",
                    (title, content, now, rule_id),
                )
                self._sqlite_conn.commit()
            else:
                cur = self._sqlite_conn.execute(
                    "INSERT INTO global_rules (title, content, enabled, created_at, updated_at) "
                    "VALUES (?, ?, 1, ?, ?)",
                    (title, content, now, now),
                )
                self._sqlite_conn.commit()
                rule_id = cur.lastrowid
        else:
            if rule_id:
                with self._pg_cursor() as cur:
                    cur.execute(
                        "UPDATE global_rules SET title=%s, content=%s, updated_at=NOW() WHERE id=%s",
                        (title, content, rule_id),
                    )
            else:
                with self._pg_cursor() as cur:
                    cur.execute(
                        "INSERT INTO global_rules (title, content, enabled) "
                        "VALUES (%s, %s, TRUE) RETURNING id",
                        (title, content),
                    )
                    rule_id = cur.fetchone()[0]
        return self.get_global_rule(rule_id)  # type: ignore[return-value]

    def delete_global_rule(self, rule_id: int) -> None:
        if self._backend == "sqlite":
            self._sqlite_conn.execute("DELETE FROM global_rules WHERE id=?", (rule_id,))
            self._sqlite_conn.commit()
        else:
            with self._pg_cursor() as cur:
                cur.execute("DELETE FROM global_rules WHERE id=%s", (rule_id,))

    def toggle_global_rule(self, rule_id: int) -> GlobalRule | None:
        if self._backend == "sqlite":
            self._sqlite_conn.execute(
                "UPDATE global_rules SET enabled = NOT enabled, updated_at = ? WHERE id = ?",
                ((__import__("time")).time(), rule_id),
            )
            self._sqlite_conn.commit()
        else:
            with self._pg_cursor() as cur:
                cur.execute(
                    "UPDATE global_rules SET enabled = NOT enabled, updated_at = NOW() WHERE id = %s",
                    (rule_id,),
                )
        return self.get_global_rule(rule_id)

    def get_global_rules_text(self) -> list[str]:
        """Get enabled global rules as a list of formatted strings for prompt injection."""
        rules = self.list_global_rules()
        return [f"{r.title}: {r.content}" for r in rules if r.enabled][:20]

    # ── PR review progress ──

    def upsert_pr_review_progress(
        self, progress: PRReviewProgress, platform: str = "github"
    ) -> None:
        """Insert or update progress for a single PR. Idempotent."""
        now = time.time()
        total = json.dumps(progress.total_paths)
        reviewed = json.dumps(progress.reviewed_paths)
        skipped = json.dumps(progress.skipped_paths)
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            self._sqlite_conn.execute(
                "INSERT INTO pr_review_progress "
                "(platform, owner, repo, pr_number, total_paths, reviewed_paths, "
                "skipped_paths, chunk_index, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(platform, owner, repo, pr_number) DO UPDATE SET "
                "total_paths=excluded.total_paths, "
                "reviewed_paths=excluded.reviewed_paths, "
                "skipped_paths=excluded.skipped_paths, "
                "chunk_index=excluded.chunk_index, "
                "updated_at=excluded.updated_at",
                (
                    platform,
                    progress.owner,
                    progress.repo,
                    progress.pr_number,
                    total,
                    reviewed,
                    skipped,
                    progress.chunk_index,
                    now,
                ),
            )
            self._sqlite_conn.commit()
        else:
            with self._pg_cursor() as cur:
                cur.execute(
                    "INSERT INTO pr_review_progress "
                    "(platform, owner, repo, pr_number, total_paths, reviewed_paths, "
                    "skipped_paths, chunk_index, updated_at) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, NOW()) "
                    "ON CONFLICT (platform, owner, repo, pr_number) DO UPDATE SET "
                    "total_paths=EXCLUDED.total_paths, "
                    "reviewed_paths=EXCLUDED.reviewed_paths, "
                    "skipped_paths=EXCLUDED.skipped_paths, "
                    "chunk_index=EXCLUDED.chunk_index, "
                    "updated_at=NOW()",
                    (
                        platform,
                        progress.owner,
                        progress.repo,
                        progress.pr_number,
                        total,
                        reviewed,
                        skipped,
                        progress.chunk_index,
                    ),
                )

    def get_pr_review_progress(
        self,
        owner: str,
        repo: str,
        pr_number: int,
        platform: str = "github",
    ) -> PRReviewProgress | None:
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            row = self._sqlite_conn.execute(
                "SELECT total_paths, reviewed_paths, skipped_paths, chunk_index, updated_at "
                "FROM pr_review_progress WHERE platform=? AND owner=? AND repo=? AND pr_number=?",
                (platform, owner, repo, pr_number),
            ).fetchone()
        else:
            with self._pg_cursor() as cur:
                cur.execute(
                    "SELECT total_paths, reviewed_paths, skipped_paths, chunk_index, "
                    "EXTRACT(EPOCH FROM updated_at) "
                    "FROM pr_review_progress WHERE platform=%s AND owner=%s AND repo=%s AND pr_number=%s",
                    (platform, owner, repo, pr_number),
                )
                row = cur.fetchone()
        if not row:
            return None
        return PRReviewProgress(
            owner=owner,
            repo=repo,
            pr_number=pr_number,
            total_paths=json.loads(row[0]),
            reviewed_paths=json.loads(row[1]),
            skipped_paths=json.loads(row[2]),
            chunk_index=int(row[3]),
            updated_at=float(row[4] or 0),
        ).within_total()

    def get_last_reviewed_sha(
        self,
        owner: str,
        repo: str,
        pr_number: int,
        platform: str = "github",
    ) -> str:
        """Return the head SHA at the time of the last review on this PR.

        Empty string if there is no prior review (first round, or progress
        row never written) — callers should treat empty as "no previous SHA,
        do a full review."
        """
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            row = self._sqlite_conn.execute(
                "SELECT last_reviewed_sha FROM pr_review_progress "
                "WHERE platform=? AND owner=? AND repo=? AND pr_number=?",
                (platform, owner, repo, pr_number),
            ).fetchone()
        else:
            with self._pg_cursor() as cur:
                cur.execute(
                    "SELECT last_reviewed_sha FROM pr_review_progress "
                    "WHERE platform=%s AND owner=%s AND repo=%s AND pr_number=%s",
                    (platform, owner, repo, pr_number),
                )
                row = cur.fetchone()
        return str(row[0]) if row and row[0] else ""

    def set_last_reviewed_sha(
        self,
        owner: str,
        repo: str,
        pr_number: int,
        sha: str,
        platform: str = "github",
    ) -> None:
        """Record the head SHA we just reviewed against. Round 2+ uses this
        as the base for the incremental diff.
        """
        if not sha:
            return
        now = time.time()
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            self._sqlite_conn.execute(
                "INSERT INTO pr_review_progress "
                "(platform, owner, repo, pr_number, last_reviewed_sha, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(platform, owner, repo, pr_number) DO UPDATE SET "
                "last_reviewed_sha=excluded.last_reviewed_sha, "
                "updated_at=excluded.updated_at",
                (platform, owner, repo, pr_number, sha, now),
            )
            self._sqlite_conn.commit()
        else:
            with self._pg_cursor() as cur:
                cur.execute(
                    "INSERT INTO pr_review_progress "
                    "(platform, owner, repo, pr_number, last_reviewed_sha, updated_at) "
                    "VALUES (%s, %s, %s, %s, %s, NOW()) "
                    "ON CONFLICT (platform, owner, repo, pr_number) DO UPDATE SET "
                    "last_reviewed_sha=EXCLUDED.last_reviewed_sha, "
                    "updated_at=NOW()",
                    (platform, owner, repo, pr_number, sha),
                )
            self._pg_commit()

    def delete_pr_review_progress(
        self, owner: str, repo: str, pr_number: int, platform: str = "github"
    ) -> None:
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            self._sqlite_conn.execute(
                "DELETE FROM pr_review_progress WHERE platform=? AND owner=? AND repo=? AND pr_number=?",
                (platform, owner, repo, pr_number),
            )
            self._sqlite_conn.commit()
        else:
            with self._pg_cursor() as cur:
                cur.execute(
                    "DELETE FROM pr_review_progress WHERE platform=%s AND owner=%s AND repo=%s AND pr_number=%s",
                    (platform, owner, repo, pr_number),
                )

    # ── Contributors ──

    @property
    def _false_sql(self) -> str:
        """Boolean false literal for the active backend (SQLite stores 0/1)."""
        return "0" if self._backend == "sqlite" else "FALSE"

    def _rows(self, sql: str, params: tuple = ()) -> list[tuple]:
        """Run a read-only SELECT written with ``?`` placeholders against
        either backend (``?`` → ``%s`` for Postgres). Read path only."""
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            return self._sqlite_conn.execute(sql, params).fetchall()
        with self._pg_cursor() as cur:
            cur.execute(sql.replace("?", "%s"), params)
            return cur.fetchall()

    def _exec(self, sql: str, params: tuple = ()) -> None:
        """Run a write written with ``?`` placeholders + lowercase ``excluded``
        (both work on either backend) against the active backend."""
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            self._sqlite_conn.execute(sql, params)
            self._sqlite_conn.commit()
            return
        with self._pg_cursor() as cur:
            cur.execute(sql.replace("?", "%s"), params)
        self._pg_commit()

    def upsert_contributor(
        self,
        provider: str,
        external_login: str,
        *,
        external_id: int = 0,
        display_name: str = "",
        avatar_url: str = "",
        is_bot: bool = False,
    ) -> Contributor:
        """Insert or update a contributor keyed by (provider, login).

        Non-empty metadata wins on conflict so a sparse webhook update (no
        avatar/display name) never clobbers a richer backfilled row.
        """
        now = time.time()
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            self._sqlite_conn.execute(
                "INSERT INTO contributors "
                "(provider, external_login, external_id, display_name, avatar_url, is_bot, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(provider, external_login) DO UPDATE SET "
                "external_id=CASE WHEN excluded.external_id>0 THEN excluded.external_id ELSE contributors.external_id END, "
                "display_name=CASE WHEN excluded.display_name!='' THEN excluded.display_name ELSE contributors.display_name END, "
                "avatar_url=CASE WHEN excluded.avatar_url!='' THEN excluded.avatar_url ELSE contributors.avatar_url END, "
                "is_bot=excluded.is_bot, updated_at=excluded.updated_at",
                (
                    provider,
                    external_login,
                    external_id,
                    display_name,
                    avatar_url,
                    int(is_bot),
                    now,
                    now,
                ),
            )
            self._sqlite_conn.commit()
        else:
            with self._pg_cursor() as cur:
                cur.execute(
                    "INSERT INTO contributors "
                    "(provider, external_login, external_id, display_name, avatar_url, is_bot, created_at, updated_at) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s) "
                    "ON CONFLICT(provider, external_login) DO UPDATE SET "
                    "external_id=CASE WHEN EXCLUDED.external_id>0 THEN EXCLUDED.external_id ELSE contributors.external_id END, "
                    "display_name=CASE WHEN EXCLUDED.display_name!='' THEN EXCLUDED.display_name ELSE contributors.display_name END, "
                    "avatar_url=CASE WHEN EXCLUDED.avatar_url!='' THEN EXCLUDED.avatar_url ELSE contributors.avatar_url END, "
                    "is_bot=EXCLUDED.is_bot, updated_at=EXCLUDED.updated_at",
                    (
                        provider,
                        external_login,
                        external_id,
                        display_name,
                        avatar_url,
                        is_bot,
                        now,
                        now,
                    ),
                )
        contributor = self.get_contributor_by_login(provider, external_login)
        assert contributor is not None  # just upserted
        return contributor

    def get_contributor_by_login(self, provider: str, external_login: str) -> Contributor | None:
        rows = self._rows(
            "SELECT id, provider, external_login, external_id, display_name, avatar_url, "
            "is_bot, created_at, updated_at FROM contributors WHERE provider=? AND external_login=?",
            (provider, external_login),
        )
        if not rows:
            return None
        r = rows[0]
        return Contributor(
            id=r[0],
            provider=r[1],
            external_login=r[2],
            external_id=r[3] or 0,
            display_name=r[4] or "",
            avatar_url=r[5] or "",
            is_bot=bool(r[6]),
            created_at=r[7] or 0.0,
            updated_at=r[8] or 0.0,
        )

    def record_contribution(
        self,
        contributor_id: int,
        owner: str,
        repo: str,
        kind: str,
        external_key: str,
        *,
        event_at: float,
        pr_number: int = 0,
        title: str = "",
        additions: int = 0,
        deletions: int = 0,
        changed_files: int = 0,
        merged: bool = False,
    ) -> bool:
        """Record one contribution event idempotently.

        Returns True only when a new row was inserted (the daily rollup is
        bumped exactly once per unique event, so backfill re-runs and
        overlapping webhooks never inflate the heatmap). On a duplicate the
        mutable metadata (title/additions/...) is refreshed in place — this is
        how a PR ``synchronize`` that grows the diff updates without
        double-counting.
        """
        if kind not in _CONTRIB_KIND_COLUMNS:
            raise ValueError(f"unknown contribution kind: {kind!r}")
        col = _CONTRIB_KIND_COLUMNS[kind]
        day = _epoch_to_day(event_at)
        now = time.time()
        insert_sql = (
            "INSERT INTO contributions "
            "(contributor_id, owner, repo, kind, external_key, pr_number, title, "
            "additions, deletions, changed_files, merged, event_at, event_day, created_at) "
            "VALUES ({p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}) "
            "ON CONFLICT(owner, repo, kind, external_key) DO NOTHING"
        )
        update_sql = (
            "UPDATE contributions SET title={p}, additions={p}, deletions={p}, "
            "changed_files={p}, merged={p} "
            "WHERE owner={p} AND repo={p} AND kind={p} AND external_key={p}"
        )
        rollup_sql = (
            f"INSERT INTO contribution_days (contributor_id, day, {col}, total) "
            "VALUES ({p}, {p}, 1, 1) "
            f"ON CONFLICT(contributor_id, day) DO UPDATE SET {col}=contribution_days.{col}+1, "
            "total=contribution_days.total+1"
        )
        insert_params = (
            contributor_id,
            owner,
            repo,
            kind,
            external_key,
            pr_number,
            title,
            additions,
            deletions,
            changed_files,
            merged,
            event_at,
            day,
            now,
        )
        update_params = (
            title,
            additions,
            deletions,
            changed_files,
            merged,
            owner,
            repo,
            kind,
            external_key,
        )
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            # SQLite stores booleans as 0/1.
            ins = (*insert_params[:10], int(merged), *insert_params[11:])
            upd = (
                title,
                additions,
                deletions,
                changed_files,
                int(merged),
                owner,
                repo,
                kind,
                external_key,
            )
            cur = self._sqlite_conn.execute(insert_sql.format(p="?"), ins)
            inserted = cur.rowcount == 1
            if inserted:
                self._sqlite_conn.execute(rollup_sql.format(p="?"), (contributor_id, day))
            else:
                self._sqlite_conn.execute(update_sql.format(p="?"), upd)
            self._sqlite_conn.commit()
            return inserted
        with self._pg_cursor() as cur:
            cur.execute(insert_sql.format(p="%s"), insert_params)
            inserted = cur.rowcount == 1
            if inserted:
                cur.execute(rollup_sql.format(p="%s"), (contributor_id, day))
            else:
                cur.execute(update_sql.format(p="%s"), update_params)
        self._pg_commit()
        return inserted

    def record_contribution_for_login(
        self,
        provider: str,
        login: str,
        owner: str,
        repo: str,
        kind: str,
        external_key: str,
        *,
        event_at: float,
        external_id: int = 0,
        display_name: str = "",
        avatar_url: str = "",
        is_bot: bool = False,
        pr_number: int = 0,
        title: str = "",
        additions: int = 0,
        deletions: int = 0,
        changed_files: int = 0,
        merged: bool = False,
    ) -> bool:
        """Upsert the contributor then record the event. Single call site shared
        by the webhook handlers and the backfill, which is what keeps the two
        paths idempotent against each other."""
        contributor = self.upsert_contributor(
            provider,
            login,
            external_id=external_id,
            display_name=display_name,
            avatar_url=avatar_url,
            is_bot=is_bot,
        )
        return self.record_contribution(
            contributor.id,
            owner,
            repo,
            kind,
            external_key,
            event_at=event_at,
            pr_number=pr_number,
            title=title,
            additions=additions,
            deletions=deletions,
            changed_files=changed_files,
            merged=merged,
        )

    # Whitelisted sort -> aggregate ORDER BY expression. Full expressions
    # (not output aliases) so it works on both SQLite and Postgres.
    _CONTRIB_SORTS = {
        "commits": "SUM(CASE WHEN co.kind='commit' THEN 1 ELSE 0 END) DESC",
        "prs": "(SUM(CASE WHEN co.kind='pr_opened' THEN 1 ELSE 0 END) "
        "+ SUM(CASE WHEN co.kind='pr_merged' THEN 1 ELSE 0 END)) DESC",
        "reviews": "SUM(CASE WHEN co.kind='review' THEN 1 ELSE 0 END) DESC",
        "recent": "MAX(co.event_at) DESC",
        "additions": "SUM(co.additions) DESC",
    }

    def list_contributors(
        self,
        sort: str = "commits",
        since: float | None = None,
        include_bots: bool = False,
    ) -> list[dict[str, Any]]:
        """Cross-repo leaderboard: one aggregated row for every contributor."""
        order = self._CONTRIB_SORTS.get(sort, self._CONTRIB_SORTS["commits"])
        params: list[Any] = []
        join_cond = f"co.contributor_id = c.id AND {_visible_github_repo('co')}"
        if since is not None:
            join_cond += " AND co.event_at >= ?"
            params.append(since)
        where = "" if include_bots else f"WHERE c.is_bot = {self._false_sql}"
        having = "HAVING COUNT(co.id) > 0" if since is not None else ""
        sql = (
            "SELECT c.id, c.provider, c.external_login, c.display_name, c.avatar_url, c.is_bot, "
            "SUM(CASE WHEN co.kind='pr_opened' THEN 1 ELSE 0 END) AS prs_opened, "
            "SUM(CASE WHEN co.kind='pr_merged' THEN 1 ELSE 0 END) AS prs_merged, "
            "SUM(CASE WHEN co.kind='commit' THEN 1 ELSE 0 END) AS commits, "
            "SUM(CASE WHEN co.kind='review' THEN 1 ELSE 0 END) AS reviews, "
            "COALESCE(SUM(co.additions), 0) AS additions, "
            "COALESCE(SUM(co.deletions), 0) AS deletions, "
            "MAX(co.event_at) AS last_active, "
            "COUNT(DISTINCT co.owner || '/' || co.repo) AS repos_touched "
            f"FROM contributors c LEFT JOIN contributions co ON {join_cond} "
            f"{where} "
            "GROUP BY c.id, c.provider, c.external_login, c.display_name, c.avatar_url, c.is_bot "
            f"{having} ORDER BY {order}"
        )
        rows = self._rows(sql, tuple(params))
        return [
            {
                "id": r[0],
                "provider": r[1],
                "login": r[2],
                "display_name": r[3] or "",
                "avatar_url": r[4] or "",
                "is_bot": bool(r[5]),
                "prs_opened": int(r[6] or 0),
                "prs_merged": int(r[7] or 0),
                "commits": int(r[8] or 0),
                "reviews": int(r[9] or 0),
                "additions": int(r[10] or 0),
                "deletions": int(r[11] or 0),
                "last_active": (float(r[12]) if r[12] else None),
                "repos_touched": int(r[13] or 0),
            }
            for r in rows
        ]

    def aggregate_contributions(
        self, start: float, end: float, include_bots: bool = False
    ) -> dict[str, Any]:
        """Org-wide contribution counts in the half-open window [start, end).

        Powers period-over-period trend widgets (this week vs last week)."""
        where = f"WHERE co.event_at >= ? AND co.event_at < ? AND {_visible_github_repo('co')}"
        if not include_bots:
            where += f" AND c.is_bot = {self._false_sql}"
        rows = self._rows(
            "SELECT "
            "SUM(CASE WHEN co.kind='commit' THEN 1 ELSE 0 END), "
            "SUM(CASE WHEN co.kind='pr_opened' THEN 1 ELSE 0 END), "
            "SUM(CASE WHEN co.kind='pr_merged' THEN 1 ELSE 0 END), "
            "SUM(CASE WHEN co.kind='review' THEN 1 ELSE 0 END), "
            "COALESCE(SUM(co.additions), 0), "
            "COUNT(DISTINCT co.contributor_id) "
            "FROM contributions co JOIN contributors c ON c.id = co.contributor_id "
            f"{where}",
            (start, end),
        )
        r = rows[0] if rows else (0, 0, 0, 0, 0, 0)
        return {
            "commits": int(r[0] or 0),
            "prs_opened": int(r[1] or 0),
            "prs_merged": int(r[2] or 0),
            "reviews": int(r[3] or 0),
            "additions": int(r[4] or 0),
            "contributors": int(r[5] or 0),
        }

    def get_contributor_days(
        self, contributor_id: int, start_day: str, end_day: str, zone: str = "UTC"
    ) -> list[ContributionDay]:
        """Daily totals from visible events in [start_day, end_day], as days in ``zone``.

        The database counts events in 15-minute slots and each slot is then
        placed in its local day. Every current time zone's offset is a multiple
        of 15 minutes, so a slot never spans two local days.
        """
        tz = ZoneInfo(zone)
        start = datetime.combine(date.fromisoformat(start_day), datetime.min.time(), tz)
        end = datetime.combine(
            date.fromisoformat(end_day) + timedelta(days=1), datetime.min.time(), tz
        )
        # A server CAST rounds to the nearest integer, and SQLite may be built without FLOOR.
        slot = (
            f"CAST(event_at / {_DAY_SLOT_SECONDS} AS INTEGER)"
            if self._backend == "sqlite"
            else f"FLOOR(event_at / {_DAY_SLOT_SECONDS})"
        )
        rows = self._rows(
            f"SELECT {slot} AS slot, "
            "SUM(CASE WHEN kind='commit' THEN 1 ELSE 0 END), "
            "SUM(CASE WHEN kind='pr_opened' THEN 1 ELSE 0 END), "
            "SUM(CASE WHEN kind='pr_merged' THEN 1 ELSE 0 END), "
            "SUM(CASE WHEN kind='review' THEN 1 ELSE 0 END), COUNT(*) "
            "FROM contributions WHERE contributor_id=? AND event_at>=? AND event_at<? "
            f"AND {_visible_github_repo('contributions')} GROUP BY slot ORDER BY slot",
            (contributor_id, start.timestamp(), end.timestamp()),
        )
        days: dict[str, ContributionDay] = {}
        for r in rows:
            key = datetime.fromtimestamp(int(r[0]) * _DAY_SLOT_SECONDS, tz).date().isoformat()
            day = days.setdefault(key, ContributionDay(day=key))
            day.commits += int(r[1] or 0)
            day.prs_opened += int(r[2] or 0)
            day.prs_merged += int(r[3] or 0)
            day.reviews += int(r[4] or 0)
            day.total += int(r[5] or 0)
        return list(days.values())

    def get_contributor_repo_breakdown(
        self, contributor_id: int, since: float | None = None
    ) -> list[dict[str, Any]]:
        """Per-repo activity counts for one contributor (where they contribute)."""
        params: list[Any] = [contributor_id]
        since_clause = ""
        if since is not None:
            since_clause = " AND event_at >= ?"
            params.append(since)
        rows = self._rows(
            "SELECT owner, repo, "
            "SUM(CASE WHEN kind='commit' THEN 1 ELSE 0 END) AS commits, "
            "SUM(CASE WHEN kind='pr_opened' THEN 1 ELSE 0 END) AS prs_opened, "
            "SUM(CASE WHEN kind='pr_merged' THEN 1 ELSE 0 END) AS prs_merged, "
            "SUM(CASE WHEN kind='review' THEN 1 ELSE 0 END) AS reviews "
            f"FROM contributions WHERE contributor_id=?{since_clause} "
            f"AND {_visible_github_repo('contributions')} "
            "GROUP BY owner, repo ORDER BY commits DESC, prs_merged DESC",
            tuple(params),
        )
        return [
            {
                "owner": r[0],
                "repo": r[1],
                "commits": int(r[2] or 0),
                "prs_opened": int(r[3] or 0),
                "prs_merged": int(r[4] or 0),
                "reviews": int(r[5] or 0),
            }
            for r in rows
        ]

    def get_contributor_totals(
        self, contributor_id: int, since: float | None = None
    ) -> dict[str, Any]:
        """Aggregate totals for one contributor across all repos."""
        params: list[Any] = [contributor_id]
        since_clause = ""
        if since is not None:
            since_clause = " AND event_at >= ?"
            params.append(since)
        rows = self._rows(
            "SELECT "
            "SUM(CASE WHEN kind='pr_opened' THEN 1 ELSE 0 END), "
            "SUM(CASE WHEN kind='pr_merged' THEN 1 ELSE 0 END), "
            "SUM(CASE WHEN kind='commit' THEN 1 ELSE 0 END), "
            "SUM(CASE WHEN kind='review' THEN 1 ELSE 0 END), "
            "COALESCE(SUM(additions), 0), COALESCE(SUM(deletions), 0), "
            "MAX(event_at), COUNT(DISTINCT owner || '/' || repo) "
            f"FROM contributions WHERE contributor_id=?{since_clause} "
            f"AND {_visible_github_repo('contributions')}",
            tuple(params),
        )
        r = rows[0] if rows else (0, 0, 0, 0, 0, 0, None, 0)
        return {
            "prs_opened": int(r[0] or 0),
            "prs_merged": int(r[1] or 0),
            "commits": int(r[2] or 0),
            "reviews": int(r[3] or 0),
            "additions": int(r[4] or 0),
            "deletions": int(r[5] or 0),
            "last_active": (float(r[6]) if r[6] else None),
            "repos_touched": int(r[7] or 0),
        }

    # ── Review insights (pull_requests + pr_reviewers) ──

    def upsert_pull_request(
        self,
        owner: str,
        repo: str,
        number: int,
        *,
        author: str = "",
        title: str = "",
        url: str = "",
        state: str = "open",
        draft: bool = False,
        created_at: float = 0.0,
        updated_at: float = 0.0,
        merged_at: float = 0.0,
        closed_at: float = 0.0,
    ) -> None:
        """Insert/update a PR's lifecycle row. Never clears first_review_at
        (set separately) or an earlier created_at."""
        self._exec(
            "INSERT INTO pull_requests "
            "(owner, repo, number, author, title, url, state, draft, "
            "created_at, updated_at, merged_at, closed_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(owner, repo, number) DO UPDATE SET "
            "author=CASE WHEN excluded.author!='' THEN excluded.author ELSE pull_requests.author END, "
            "title=CASE WHEN excluded.title!='' THEN excluded.title ELSE pull_requests.title END, "
            "url=CASE WHEN excluded.url!='' THEN excluded.url ELSE pull_requests.url END, "
            "state=excluded.state, draft=excluded.draft, updated_at=excluded.updated_at, "
            "created_at=CASE WHEN pull_requests.created_at=0 THEN excluded.created_at ELSE pull_requests.created_at END, "
            "merged_at=CASE WHEN excluded.merged_at>0 THEN excluded.merged_at ELSE pull_requests.merged_at END, "
            "closed_at=CASE WHEN excluded.closed_at>0 THEN excluded.closed_at ELSE pull_requests.closed_at END",
            (
                owner,
                repo,
                number,
                author,
                title,
                url,
                state,
                int(draft),
                created_at,
                updated_at,
                merged_at,
                closed_at,
            ),
        )

    def set_pr_first_review(self, owner: str, repo: str, number: int, ts: float) -> None:
        """Record the earliest review time on a PR (no-op if an earlier one exists)."""
        if ts <= 0:
            return
        self._exec(
            "UPDATE pull_requests SET first_review_at=? "
            "WHERE owner=? AND repo=? AND number=? AND (first_review_at=0 OR ?<first_review_at)",
            (ts, owner, repo, number, ts),
        )

    def upsert_pr_reviewer(
        self,
        owner: str,
        repo: str,
        number: int,
        reviewer: str,
        *,
        requested_at: float = 0.0,
        responded_at: float = 0.0,
        state: str = "",
        bare_approval: int = 0,
    ) -> None:
        """Merge a review request and/or a review into the (PR, reviewer) row:
        keeps the earliest request + earliest response, and the latest state.

        ``bare_approval`` (rubber-stamp flag) is only updated on a review-
        recording call (``responded_at>0``), so a later bare review-*request*
        upsert never clobbers a recorded classification."""
        self._exec(
            "INSERT INTO pr_reviewers "
            "(owner, repo, pr_number, reviewer, requested_at, responded_at, state, bare_approval) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(owner, repo, pr_number, reviewer) DO UPDATE SET "
            "requested_at=CASE "
            "  WHEN pr_reviewers.requested_at=0 THEN excluded.requested_at "
            "  WHEN excluded.requested_at>0 AND excluded.requested_at<pr_reviewers.requested_at THEN excluded.requested_at "
            "  ELSE pr_reviewers.requested_at END, "
            "responded_at=CASE "
            "  WHEN excluded.responded_at=0 THEN pr_reviewers.responded_at "
            "  WHEN pr_reviewers.responded_at=0 OR excluded.responded_at<pr_reviewers.responded_at THEN excluded.responded_at "
            "  ELSE pr_reviewers.responded_at END, "
            "state=CASE WHEN excluded.state!='' THEN excluded.state ELSE pr_reviewers.state END, "
            "bare_approval=CASE WHEN excluded.responded_at>0 THEN excluded.bare_approval ELSE pr_reviewers.bare_approval END",
            (owner, repo, number, reviewer, requested_at, responded_at, state, bare_approval),
        )

    def remove_pr_reviewer(self, owner: str, repo: str, number: int, reviewer: str) -> None:
        """Drop a review request (review_request_removed) only if unanswered."""
        self._exec(
            "DELETE FROM pr_reviewers WHERE owner=? AND repo=? AND pr_number=? "
            "AND reviewer=? AND responded_at=0",
            (owner, repo, number, reviewer),
        )

    def get_open_pull_requests(self) -> list[dict[str, Any]]:
        rows = self._rows(
            "SELECT owner, repo, number, author, title, url, draft, "
            "created_at, updated_at, first_review_at "
            "FROM pull_requests WHERE state='open' "
            f"AND {_visible_github_repo('pull_requests')} ORDER BY created_at ASC"
        )
        return [
            {
                "owner": r[0],
                "repo": r[1],
                "number": r[2],
                "author": r[3],
                "title": r[4],
                "url": r[5],
                "draft": bool(r[6]),
                "created_at": r[7] or 0.0,
                "updated_at": r[8] or 0.0,
                "first_review_at": r[9] or 0.0,
            }
            for r in rows
        ]

    def get_open_pr_reviewers(self) -> list[dict[str, Any]]:
        rows = self._rows(
            "SELECT r.owner, r.repo, r.pr_number, r.reviewer, r.requested_at, r.responded_at, r.state "
            "FROM pr_reviewers r JOIN pull_requests p "
            "ON p.owner=r.owner AND p.repo=r.repo AND p.number=r.pr_number "
            f"WHERE p.state='open' AND {_visible_github_repo('p')}"
        )
        return [
            {
                "owner": r[0],
                "repo": r[1],
                "number": r[2],
                "reviewer": r[3],
                "requested_at": r[4] or 0.0,
                "responded_at": r[5] or 0.0,
                "state": r[6] or "",
            }
            for r in rows
        ]

    def get_reviewer_activity_rows(self) -> list[dict[str, Any]]:
        """All (reviewer, request/response times, PR state) rows — for the
        responsiveness/bottleneck stats, aggregated in Python."""
        rows = self._rows(
            "SELECT r.reviewer, r.requested_at, r.responded_at, p.state, r.state, r.bare_approval "
            "FROM pr_reviewers r JOIN pull_requests p "
            "ON p.owner=r.owner AND p.repo=r.repo AND p.number=r.pr_number "
            f"WHERE {_visible_github_repo('p')}"
        )
        return [
            {
                "reviewer": r[0],
                "requested_at": r[1] or 0.0,
                "responded_at": r[2] or 0.0,
                "pr_state": r[3],
                "review_state": r[4] or "",
                "bare_approval": int(r[5] or 0),
            }
            for r in rows
        ]

    def get_throughput_rows(self) -> list[dict[str, Any]]:
        """(created_at, first_review_at, merged_at) for every PR — medians
        computed in Python so it works the same on SQLite and Postgres."""
        rows = self._rows(
            "SELECT created_at, first_review_at, merged_at FROM pull_requests "
            f"WHERE {_visible_github_repo('pull_requests')}"
        )
        return [
            {"created_at": r[0] or 0.0, "first_review_at": r[1] or 0.0, "merged_at": r[2] or 0.0}
            for r in rows
        ]

    def get_merged_pr_quality(self, start: float, end: float) -> list[dict[str, Any]]:
        """For PRs merged in [start, end): whether they were reviewed and whether
        a human approved — for the 'humans approve + merge' health signal."""
        rows = self._rows(
            "SELECT p.created_at, p.merged_at, p.first_review_at, "
            "CASE WHEN EXISTS (SELECT 1 FROM pr_reviewers r "
            "  WHERE r.owner=p.owner AND r.repo=p.repo AND r.pr_number=p.number "
            "  AND r.state='approved') THEN 1 ELSE 0 END "
            "FROM pull_requests p WHERE p.merged_at >= ? AND p.merged_at < ? "
            f"AND {_visible_github_repo('p')}",
            (start, end),
        )
        return [
            {
                "created_at": r[0] or 0.0,
                "merged_at": r[1] or 0.0,
                "first_review_at": r[2] or 0.0,
                "approved": bool(r[3]),
            }
            for r in rows
        ]

    # ── Relationship overrides and custom edges ──

    def set_relationship_override(
        self, source_repo: str, target_repo: str, status: str, created_at: float
    ) -> None:
        sql = (
            "INSERT INTO relationship_overrides (source_repo, target_repo, status, created_at) "
            "VALUES ({p}, {p}, {p}, {p}) ON CONFLICT (source_repo, target_repo) "
            "DO UPDATE SET status = excluded.status, created_at = excluded.created_at"
        )
        params = (source_repo, target_repo, status, created_at)
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            self._sqlite_conn.execute(sql.format(p="?"), params)
            self._sqlite_conn.commit()
            return
        with self._pg_cursor() as cur:
            cur.execute(sql.format(p="%s"), params)

    def delete_relationship_override(self, source_repo: str, target_repo: str) -> None:
        sql = "DELETE FROM relationship_overrides WHERE source_repo = {p} AND target_repo = {p}"
        params = (source_repo, target_repo)
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            self._sqlite_conn.execute(sql.format(p="?"), params)
            self._sqlite_conn.commit()
            return
        with self._pg_cursor() as cur:
            cur.execute(sql.format(p="%s"), params)

    def list_relationship_overrides(self) -> list[tuple[str, str, str, float]]:
        """``(source_repo, target_repo, status, created_at)`` rows."""
        sql = (
            "SELECT source_repo, target_repo, status, created_at FROM relationship_overrides "
            "ORDER BY source_repo, target_repo"
        )
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            rows = self._sqlite_conn.execute(sql).fetchall()
        else:
            with self._pg_cursor() as cur:
                cur.execute(sql)
                rows = cur.fetchall()
        return [(r[0], r[1], r[2], float(r[3])) for r in rows]

    def add_custom_edge(
        self, source_repo: str, target_repo: str, reason: str, created_at: float
    ) -> int:
        """Store a hand-added edge and return its id."""
        params = (source_repo, target_repo, reason, created_at)
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            cur = self._sqlite_conn.execute(
                "INSERT INTO custom_edges (source_repo, target_repo, reason, created_at) "
                "VALUES (?, ?, ?, ?)",
                params,
            )
            self._sqlite_conn.commit()
            return int(cur.lastrowid or 0)
        with self._pg_cursor() as cur:
            cur.execute(
                "INSERT INTO custom_edges (source_repo, target_repo, reason, created_at) "
                "VALUES (%s, %s, %s, %s) RETURNING id",
                params,
            )
            return int(cur.fetchone()[0])

    def delete_custom_edge(self, edge_id: int) -> None:
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            self._sqlite_conn.execute("DELETE FROM custom_edges WHERE id = ?", (edge_id,))
            self._sqlite_conn.commit()
            return
        with self._pg_cursor() as cur:
            cur.execute("DELETE FROM custom_edges WHERE id = %s", (edge_id,))

    def list_custom_edges(self) -> list[tuple[int, str, str, str, float]]:
        """``(id, source_repo, target_repo, reason, created_at)`` rows, oldest first."""
        sql = (
            "SELECT id, source_repo, target_repo, reason, created_at FROM custom_edges ORDER BY id"
        )
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            rows = self._sqlite_conn.execute(sql).fetchall()
        else:
            with self._pg_cursor() as cur:
                cur.execute(sql)
                rows = cur.fetchall()
        return [(int(r[0]), r[1], r[2], r[3], float(r[4])) for r in rows]

    def import_relationships(
        self,
        overrides: list[tuple[str, str, str, float]],
        edges: list[tuple[str, str, str, float]],
    ) -> bool:
        """Copy overrides and custom edges in once; return True when copied.

        Rows are written only while both tables are empty and no earlier copy
        is recorded, in one transaction under a lock, so replicas starting
        together copy them once and rows deleted later never come back.
        Overrides are ``(source_repo, target_repo, status, created_at)``;
        edges are ``(source_repo, target_repo, reason, created_at)`` and get
        new ids.
        """
        if not overrides and not edges:
            return False
        p = "?" if self._backend == "sqlite" else "%s"
        statements = {
            "done": f"SELECT value FROM settings WHERE key = {p}",
            "count": (
                "SELECT (SELECT COUNT(*) FROM relationship_overrides) "
                "+ (SELECT COUNT(*) FROM custom_edges)"
            ),
            "mark": (
                f"INSERT INTO settings (key, value) VALUES ({p}, {p}) "
                "ON CONFLICT (key) DO UPDATE SET value = excluded.value"
            ),
            "override": (
                "INSERT INTO relationship_overrides (source_repo, target_repo, status, created_at) "
                f"VALUES ({p}, {p}, {p}, {p})"
            ),
            "edge": (
                "INSERT INTO custom_edges (source_repo, target_repo, reason, created_at) "
                f"VALUES ({p}, {p}, {p}, {p})"
            ),
        }

        def copy(run: Callable[..., Any]) -> bool:
            already = run(statements["done"], (_RELATIONSHIPS_IMPORTED,)).fetchone()
            count = run(statements["count"]).fetchone()
            if not already and not (count and count[0]):
                for values in overrides:
                    run(statements["override"], values)
                for values in edges:
                    run(statements["edge"], values)
                copied = True
            else:
                copied = False
            run(statements["mark"], (_RELATIONSHIPS_IMPORTED, "1"))
            return copied

        if self._backend == "sqlite":
            conn = self._sqlite_conn
            assert conn is not None
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                return copy(conn.execute)
        with self._pg_lock:
            server = self._live_pg_conn()
            with write_transaction(server), server.cursor() as cur:
                cur.execute("SELECT pg_advisory_xact_lock(hashtext('relationship_import'))")

                def run(sql: str, params: tuple = ()) -> Any:
                    cur.execute(sql, params)
                    return cur

                return copy(run)

    # ── Repository rule snapshots (mira.registry.repo_rules.mirror) ──

    _RULE_SOURCE_COLUMNS = (
        "platform",
        "owner",
        "repo",
        "revision",
        "synced_at",
        "checked_at",
        "attempt_at",
        "error",
        "error_since",
        "pending_revision",
        "pending_since",
        "ruleset",
        "files",
        "inventory",
        "summary",
        "cutover_revision",
        "cutover_at",
        "read_id",
    )
    _RULE_SOURCE_LIGHT = tuple(c for c in _RULE_SOURCE_COLUMNS if c not in ("ruleset", "files"))

    def _rule_source_query(self, sql: str, params: tuple) -> list[tuple]:
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            with self._sqlite_lock:
                return self._sqlite_conn.execute(sql.replace("%s", "?"), params).fetchall()
        with self._pg_cursor() as cur:
            cur.execute(sql, params)
            return list(cur.fetchall())

    def _rule_source_write(self, sql: str, params: tuple) -> None:
        if self._backend == "sqlite":
            assert self._sqlite_conn is not None
            with self._sqlite_lock:
                self._sqlite_conn.execute(sql.replace("%s", "?"), params)
                self._sqlite_conn.commit()
            return
        with self._pg_cursor() as cur:
            cur.execute(sql, params)

    def get_rule_source(
        self, owner: str, repo: str, platform: str = "github", *, full: bool = True
    ) -> dict[str, Any] | None:
        """The stored rule snapshot row, or None. ``full=False`` skips the large columns."""
        cols = self._RULE_SOURCE_COLUMNS if full else self._RULE_SOURCE_LIGHT
        rows = self._rule_source_query(
            f"SELECT {', '.join(cols)} FROM repository_rule_sources "
            "WHERE platform=%s AND owner=%s AND repo=%s",
            (platform, owner, repo),
        )
        return dict(zip(cols, rows[0], strict=True)) if rows else None

    def list_rule_sources(self) -> list[dict[str, Any]]:
        """Every snapshot row without the large columns, sorted by repository."""
        cols = self._RULE_SOURCE_LIGHT
        rows = self._rule_source_query(
            f"SELECT {', '.join(cols)} FROM repository_rule_sources ORDER BY platform, owner, repo",
            (),
        )
        return [dict(zip(cols, r, strict=True)) for r in rows]

    def save_rule_source(self, row: dict[str, Any]) -> None:
        """Insert or replace one snapshot row. Never touches the cutover columns."""
        cols = [c for c in self._RULE_SOURCE_COLUMNS if c not in ("cutover_revision", "cutover_at")]
        values = tuple(row.get(c, "" if c not in _RULE_SOURCE_NUMBERS else 0) for c in cols)
        updates = ", ".join(
            f"{c}=excluded.{c}" for c in cols if c not in ("platform", "owner", "repo")
        )
        self._rule_source_write(
            f"INSERT INTO repository_rule_sources ({', '.join(cols)}) "
            f"VALUES ({', '.join(['%s'] * len(cols))}) "
            f"ON CONFLICT (platform, owner, repo) DO UPDATE SET {updates}",
            values,
        )

    def update_rule_source(
        self,
        owner: str,
        repo: str,
        fields: dict[str, Any],
        platform: str = "github",
        *,
        read_since: float | None = None,
        revision: str | None = None,
    ) -> None:
        """Update named columns of an existing row (never the cutover or key columns).

        With ``read_since``, a read that began at that time writes only if no read
        that began later has already been saved (``checked_at`` is a read's start),
        so an older read on another instance never replaces a newer snapshot. With
        ``revision``, it writes only if the row still holds that revision: an update
        that leaves the snapshot columns alone must not relabel another read's
        snapshot.
        """
        allowed = set(self._RULE_SOURCE_COLUMNS) - {
            "platform",
            "owner",
            "repo",
            "cutover_revision",
            "cutover_at",
        }
        cols = [c for c in fields if c in allowed]
        if not cols:
            return
        guard, extra = "", ()
        if read_since is not None:
            guard, extra = guard + " AND checked_at<=%s", (*extra, read_since)
        if revision is not None:
            guard, extra = guard + " AND revision=%s", (*extra, revision)
        self._rule_source_write(
            f"UPDATE repository_rule_sources SET {', '.join(f'{c}=%s' for c in cols)} "
            f"WHERE platform=%s AND owner=%s AND repo=%s{guard}",
            (*(fields[c] for c in cols), platform, owner, repo, *extra),
        )

    def ensure_rule_source(self, owner: str, repo: str, platform: str = "github") -> None:
        """Create an empty row if none exists; an existing row is left alone."""
        self._rule_source_write(
            "INSERT INTO repository_rule_sources (platform, owner, repo) VALUES (%s, %s, %s) "
            "ON CONFLICT (platform, owner, repo) DO NOTHING",
            (platform, owner, repo),
        )

    def clear_rule_source_pending(
        self,
        owner: str,
        repo: str,
        read_id: str,
        revision: str,
        read_since: float,
        platform: str = "github",
    ) -> None:
        """The read ``read_id``, begun at ``read_since``, saw ``revision`` and was saved.

        Clears a pending merge the read covers: one at that revision, or one seen
        before the read began (the read saw the branch after it). A merge seen while
        the read was running stays pending for the next read. Does nothing unless
        the row is still the one that read wrote.
        """
        self._rule_source_write(
            "UPDATE repository_rule_sources SET pending_revision='', pending_since=0 "
            "WHERE platform=%s AND owner=%s AND repo=%s AND read_id=%s "
            "AND pending_revision<>'' AND (pending_revision=%s OR pending_since<=%s)",
            (platform, owner, repo, read_id, revision, read_since),
        )

    def record_rule_source_failure(
        self,
        owner: str,
        repo: str,
        error: str,
        at: float,
        read_since: float,
        platform: str = "github",
    ) -> None:
        """A read that began at ``read_since`` failed at ``at``.

        Keeps the snapshot. Records nothing if a read that began later has already
        been saved, so a slow failure never marks a newer snapshot as erroring. A
        recorded failure takes ``checked_at`` too: a read that began before it saw
        the branch earlier, so it must not clear the error or look fresh. It also
        clears ``read_id``: the snapshot's read is no longer the latest, so that
        read can no longer clear pending merges or latch the cutover.
        """
        self.ensure_rule_source(owner, repo, platform)
        self._rule_source_write(
            "UPDATE repository_rule_sources SET attempt_at=%s, checked_at=%s, error=%s, "
            "read_id='', error_since=CASE WHEN error_since=0 THEN %s ELSE error_since END "
            "WHERE platform=%s AND owner=%s AND repo=%s AND checked_at<=%s",
            (at, read_since, error, at, platform, owner, repo, read_since),
        )

    def record_rule_source_pending(
        self, owner: str, repo: str, revision: str, at: float, platform: str = "github"
    ) -> None:
        """A merge to the default branch was seen; it counts as catching up until synced."""
        self._rule_source_write(
            "INSERT INTO repository_rule_sources (platform, owner, repo, pending_revision, "
            "pending_since) VALUES (%s, %s, %s, %s, %s) ON CONFLICT (platform, owner, repo) "
            "DO UPDATE SET pending_revision=excluded.pending_revision, "
            "pending_since=excluded.pending_since",
            (platform, owner, repo, revision, at),
        )

    def latch_rule_cutover(
        self,
        owner: str,
        repo: str,
        revision: str,
        at: float,
        platform: str = "github",
        *,
        read_id: str,
    ) -> None:
        """Switch a repository to Git-only rules. Set once; a later call changes nothing.

        Atomic against the row that proved parity: it applies only while that read
        is still the latest one, successful, at ``revision``. A later read on another
        instance, saved or failed, takes ``read_id`` away; the next successful read
        with parity latches instead.
        """
        self._rule_source_write(
            "UPDATE repository_rule_sources SET cutover_revision=%s, cutover_at=%s "
            "WHERE platform=%s AND owner=%s AND repo=%s AND cutover_revision='' "
            "AND read_id=%s AND revision=%s AND error=''",
            (revision, at, platform, owner, repo, read_id, revision),
        )

    def close(self) -> None:
        if self._sqlite_conn:
            self._sqlite_conn.close()
        if self._pg_conn:
            self._pg_conn.close()
