"""Keep each repository's Git rule snapshot current with its default branch.

A sync reads the default branch's head commit, its tree, every ``AGENTS.md``
and ``CLAUDE.md``, and the documents they tell readers to follow (see
:mod:`mira.registry.repo_rules.resolve`). It stores one snapshot per repository in
``repository_rule_sources``, replacing the last one, so merged adds, edits,
moves and removals all land. Unchanged blobs are reused from the last
snapshot. If a rule file cannot be read the sync stores nothing new and the
old snapshot stays, marked with the error.

Reads use the GitHub REST API with an installation token scoped to the one
repository with ``contents: read``. Only repositories registered on the
dashboard are synced; anything else is refused before any GitHub call. GitLab
and Forgejo repositories have no mirror yet; their reviews report rules as
unavailable and their dashboard rules keep applying.

Triggers: the hourly loop (``run_forever``), a default-branch push webhook
(``on_push``), and a review that finds the stored revision behind the head.

Freshness (``freshness``):

- ``never``: no successful sync yet.
- ``fresh``: the last check succeeded and nothing newer is known.
- ``catching_up``: a check failed, or a merge newer than the snapshot was seen,
  less than ``CATCH_UP_SECONDS`` ago.
- ``stale``: that lasted longer, or no check succeeded for ``CHECK_SECONDS``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Protocol

from mira.db import naming
from mira.registry.repo_rules import resolve
from mira.registry.repo_rules.resolve import RuleSet, TreeEntry

logger = logging.getLogger(__name__)

CATCH_UP_SECONDS = 30 * 60
CHECK_SECONDS = 2 * 60 * 60
SYNC_INTERVAL_SECONDS = 60 * 60
TOKEN_SECONDS = 50 * 60

_LOCKS: dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()


class RulesReadError(RuntimeError):
    """The default branch could not be read completely. Nothing new is stored."""


class Reader(Protocol):
    def head(self, repo: str) -> str: ...
    def tree(self, repo: str, commit: str) -> dict[str, TreeEntry]: ...
    def blob(self, repo: str, sha: str) -> str: ...


class GitHubRulesReader:
    """GitHub REST reads, one repository-scoped read-only token per repository."""

    def __init__(
        self,
        token_for: Callable[[str], str] | None = None,
        *,
        api: str | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._token_for = token_for or _scoped_token
        self._api = (
            api or os.environ.get("MIRA_GITHUB_API_URL") or "https://api.github.com"
        ).rstrip("/")
        self._clock = clock
        self._tokens: dict[str, tuple[str, float]] = {}
        self._lock = threading.Lock()

    def _token(self, repo: str) -> str:
        with self._lock:
            cached = self._tokens.get(repo)
            if cached and self._clock() - cached[1] < TOKEN_SECONDS:
                return cached[0]
        try:
            token = self._token_for(repo)
        except Exception as exc:
            # The type only: this is the credential path, and the error is shown on
            # the Rules page and in review notes.
            raise RulesReadError(f"no read token for {repo} ({type(exc).__name__})") from None
        with self._lock:
            self._tokens[repo] = (token, self._clock())
        return token

    def _get(self, repo: str, path: str, accept: str) -> Any:
        import httpx

        headers = {"Authorization": f"Bearer {self._token(repo)}", "Accept": accept}
        try:
            with httpx.Client(timeout=30.0) as client:
                resp = client.get(f"{self._api}/repos/{repo}{path}", headers=headers)
        except httpx.HTTPError as exc:
            raise RulesReadError(f"GitHub read failed ({type(exc).__name__})") from None
        if resp.status_code != 200:
            raise RulesReadError(f"GitHub returned HTTP {resp.status_code}")
        return resp

    def head(self, repo: str) -> str:
        meta = self._get(repo, "", "application/vnd.github+json").json()
        branch = str(meta.get("default_branch") or "")
        if not branch:
            raise RulesReadError("repository has no default branch")
        sha = self._get(repo, f"/commits/{branch}", "application/vnd.github.sha").text.strip()
        if not re.fullmatch(r"[0-9a-f]{40,64}", sha):
            raise RulesReadError("GitHub returned no head commit")
        return sha

    def tree(self, repo: str, commit: str) -> dict[str, TreeEntry]:
        data = self._get(
            repo, f"/git/trees/{commit}?recursive=1", "application/vnd.github+json"
        ).json()
        if data.get("truncated") or not isinstance(data.get("tree"), list):
            raise RulesReadError("GitHub returned a truncated tree")
        return {
            e["path"]: TreeEntry(str(e["sha"]), str(e.get("mode") or "100644"))
            for e in data["tree"]
            if e.get("type") == "blob"
        }

    def blob(self, repo: str, sha: str) -> str:
        return self._get(repo, f"/git/blobs/{sha}", "application/vnd.github.raw").text


def _scoped_token(repo: str) -> str:
    from mira.registry.checkout import scoped_read_token

    return scoped_read_token(
        repo,
        os.environ.get("MIRA_GITHUB_APP_ID", ""),
        os.environ.get("MIRA_GITHUB_PRIVATE_KEY", ""),
        api=(os.environ.get("MIRA_GITHUB_API_URL") or "https://api.github.com").rstrip("/"),
    )


def configured() -> bool:
    """The mirror can read GitHub: the deployment has GitHub App credentials."""
    return bool(os.environ.get("MIRA_GITHUB_APP_ID") and os.environ.get("MIRA_GITHUB_PRIVATE_KEY"))


_DEFAULT_READER: GitHubRulesReader | None = None


def default_reader() -> GitHubRulesReader:
    global _DEFAULT_READER
    if _DEFAULT_READER is None:
        _DEFAULT_READER = GitHubRulesReader()
    return _DEFAULT_READER


def _lock_for(key: str) -> threading.Lock:
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(key, threading.Lock())


def _db() -> Any:
    from mira.dashboard import api

    return api._app_db


def registered(db: Any, owner: str, repo: str, platform: str = "github") -> bool:
    """Whether the repository is registered. A database error raises: it is not "no"."""
    return db.get_repo(owner, repo, platform=platform) is not None


# ── freshness ───────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Freshness:
    status: str  # "never" | "fresh" | "catching_up" | "stale"
    reason: str

    def to_json(self) -> dict[str, str]:
        return {"status": self.status, "reason": self.reason}


def _minutes(seconds: float) -> str:
    minutes = max(1, int(seconds // 60))
    if minutes < 120:
        return f"{minutes} minute{'s' if minutes != 1 else ''}"
    return f"{minutes // 60} hours"


def freshness(row: Mapping[str, Any] | None, now: float | None = None) -> Freshness:
    now = time.time() if now is None else now
    if not row or not row.get("revision"):
        error = (row or {}).get("error") or ""
        return Freshness("never", f"Not synced yet: {error}" if error else "Not synced yet")
    error = str(row.get("error") or "")
    if error:
        since = float(row.get("error_since") or row.get("attempt_at") or now)
        if now - since > CATCH_UP_SECONDS:
            return Freshness("stale", f"Reads have failed for {_minutes(now - since)}: {error}")
        return Freshness("catching_up", f"The last read failed and will be retried: {error}")
    pending = str(row.get("pending_revision") or "")
    if pending and pending != row.get("revision"):
        since = float(row.get("pending_since") or now)
        if now - since > CATCH_UP_SECONDS:
            return Freshness(
                "stale", f"A merge at {pending[:12]} is not synced after {_minutes(now - since)}"
            )
        return Freshness("catching_up", f"Syncing a merge at {pending[:12]}")
    checked = float(row.get("checked_at") or 0)
    if now - checked > CHECK_SECONDS:
        return Freshness("stale", f"No successful check for {_minutes(now - checked)}")
    return Freshness("fresh", "Matches the default branch at the last check")


# ── sync ────────────────────────────────────────────────────────────────


@dataclass
class SyncResult:
    repo: str
    # "synced" | "unchanged" | "superseded" (a later-started read on another
    # instance was saved first; its snapshot is returned) | "failed" | "refused"
    status: str
    revision: str = ""
    error: str = ""
    ruleset: RuleSet | None = None
    row: dict[str, Any] | None = None


def read_ruleset(
    reader: Reader,
    repo: str,
    head: str,
    cache: Mapping[str, list] | None = None,
) -> tuple[RuleSet, dict[str, list]]:
    """Build the rule set at ``head``. A rule file that cannot be read fails the read."""
    cache = cache or {}
    tree = reader.tree(repo, head)
    texts: dict[str, str] = {}

    def read(path: str) -> str:
        sha = tree[path].sha
        hit = cache.get(path)
        if hit and hit[0] == sha:
            return str(hit[1])
        return reader.blob(repo, sha)

    agents, claude, _ = resolve.rule_files(tree)
    for path in agents + claude:
        texts[path] = read(path)
    for path in resolve.documents_to_read(tree, texts):
        try:
            texts[path] = read(path)
        except RulesReadError as exc:
            logger.info("Linked rule document %s in %s not read: %s", path, repo, exc)
    ruleset = resolve.build(head, tree, texts)
    files = {path: [tree[path].sha, text] for path, text in sorted(texts.items())}
    return ruleset, files


def summary_of(ruleset: RuleSet) -> dict[str, int]:
    return {
        "rule_files": sum(1 for s in ruleset.sources if s.kind == "agents"),
        "linked_documents": sum(1 for s in ruleset.sources if s.kind != "agents"),
        "rules": len(ruleset.rules),
        "gaps": len(ruleset.gaps),
    }


def _stored_ruleset(row: Mapping[str, Any] | None) -> RuleSet | None:
    """The snapshot a row holds, or None if it has none or it does not parse."""
    try:
        return RuleSet.from_json(json.loads(row["ruleset"])) if row and row.get("ruleset") else None
    except (ValueError, KeyError, TypeError, AttributeError):
        return None


def sync_repo(
    owner: str,
    repo: str,
    *,
    db: Any = None,
    reader: Reader | None = None,
    platform: str = "github",
    head: str | None = None,
    trigger: str = "hourly",
    clock: Callable[[], float] = time.time,
) -> SyncResult:
    """Bring one repository's snapshot to its default-branch head. Never raises."""
    db = db if db is not None else _db()
    full = f"{owner}/{repo}"
    from mira.core.repository_control import RepositoryKey, repository_work_allowed

    started_at = time.time()
    key = RepositoryKey(platform, owner, repo)

    def allowed() -> bool:
        return repository_work_allowed(key, started_at=started_at, controls=db)

    try:
        known = platform == "github" and registered(db, owner, repo, platform)
        if known and not allowed():
            return SyncResult(full, "refused", error="Repository is disabled")
    except Exception as exc:
        error = f"the repository list could not be read ({type(exc).__name__})"
        logger.warning("Rule sync of %s (%s) skipped: %s", full, trigger, error)
        return SyncResult(full, "failed", error=error)
    if not known:
        return SyncResult(full, "refused", error="not a registered GitHub repository")
    reader = reader or default_reader()
    # The lock only orders syncs inside this process. Syncs on other instances are
    # ordered by the database: each write carries the time its read began, and a
    # write lands only if no later-started read has been saved.
    with _lock_for(f"{platform}:{full}"):
        row = db.get_rule_source(owner, repo, platform) or {}
        started = clock()
        read_id = uuid.uuid4().hex
        try:
            head = head or reader.head(full)
            stored = _stored_ruleset(row)
            # A document that failed to read is retried: the snapshot is reused only
            # if it is complete (unchanged blobs still come from the cache).
            if (
                row.get("revision") == head
                and stored is not None
                and stored.revision == head
                and not any(g.reason == resolve.GAP_UNREADABLE for g in stored.gaps)
            ):
                ruleset = stored
                files_json = row.get("files") or ""
                synced_at = float(row.get("synced_at") or started)
                status = "unchanged"
            else:
                cache = json.loads(row["files"]) if row.get("files") else {}
                ruleset, files = read_ruleset(reader, full, head, cache)
                files_json = json.dumps(files, sort_keys=True)
                synced_at = started
                status = "synced"
        except Exception as exc:
            error = str(exc) if isinstance(exc, RulesReadError) else type(exc).__name__
            logger.warning("Rule sync of %s (%s) failed: %s", full, trigger, error)
            db.record_rule_source_failure(owner, repo, error, clock(), started, platform)
            stored = db.get_rule_source(owner, repo, platform) or {}
            if float(stored.get("checked_at") or 0) > started:
                # A read that began later was saved first. It decides: its snapshot
                # if it succeeded, its error if it failed.
                newer = _stored_ruleset(stored)
                if newer is not None and not stored.get("error"):
                    return SyncResult(full, "superseded", newer.revision, ruleset=newer, row=stored)
                error = str(stored.get("error") or error)
            return SyncResult(full, "failed", str(stored.get("revision") or ""), error, row=stored)

        from mira.registry.repo_rules import inventory

        if not allowed():
            return SyncResult(full, "refused", error="Repository was disabled")
        report = inventory.check_repo(db, owner, repo, ruleset, platform=platform)
        saved: dict[str, Any] = {
            "revision": head,
            "synced_at": synced_at,
            "checked_at": started,
            "attempt_at": clock(),
            "error": "",
            "error_since": 0,
            "inventory": json.dumps(report.to_json()),
            "summary": json.dumps(summary_of(ruleset)),
            "read_id": read_id,
        }
        db.ensure_rule_source(owner, repo, platform)
        if status == "synced":
            # A changed revision replaces the snapshot columns in the same write.
            saved.update(ruleset=json.dumps(ruleset.to_json()), files=files_json)
            db.update_rule_source(owner, repo, saved, platform, read_since=started)
        else:
            # The snapshot columns are left alone, so this lands only if they still
            # hold the revision this read checked; otherwise it would relabel another
            # read's snapshot.
            db.update_rule_source(owner, repo, saved, platform, read_since=started, revision=head)
        db.clear_rule_source_pending(owner, repo, read_id, head, started, platform)
        if report.parity:
            # Applies only while the row is still the one this read wrote.
            db.latch_rule_cutover(owner, repo, head, started, platform, read_id=read_id)
        latest = db.get_rule_source(owner, repo, platform) or {}
        if latest.get("read_id") != read_id:
            # A read on another instance replaced this one; its snapshot is the one
            # stored, so serve that, with the revision it was read at.
            logger.info("Rule sync of %s (%s) superseded by another read", full, trigger)
            newer = _stored_ruleset(latest)
            if newer is not None:
                return SyncResult(full, "superseded", newer.revision, ruleset=newer, row=latest)
            return SyncResult(full, "superseded", head, ruleset=ruleset, row=latest)
        if latest.get("cutover_revision") == head and float(latest.get("cutover_at") or 0) == (
            started
        ):
            logger.info("Repository %s now reviews with Git rules only (at %s)", full, head[:12])
        if status == "synced":
            logger.info("Rule sync of %s (%s): %s at %s", full, trigger, summary_of(ruleset), head)
        return SyncResult(full, status, head, ruleset=ruleset, row=latest)


def sync_all(
    *, db: Any = None, reader: Reader | None = None, trigger: str = "hourly"
) -> list[SyncResult]:
    db = db if db is not None else _db()
    results = []
    for record in db.list_repos():
        if getattr(record, "platform", "github") != "github":
            continue
        results.append(sync_repo(record.owner, record.repo, db=db, reader=reader, trigger=trigger))
    return results


def on_push(
    payload: Mapping[str, Any],
    *,
    db: Any = None,
    reader: Reader | None = None,
    clock: Callable[[], float] = time.time,
) -> None:
    """A push webhook: a merge to a registered repository's default branch. Never raises."""
    try:
        from mira.core.repository_control import RepositoryKey, repository_work_allowed

        repository = payload.get("repository") or {}
        default_branch = str(repository.get("default_branch") or "")
        if not default_branch or payload.get("ref") != f"refs/heads/{default_branch}":
            return
        owner = str((repository.get("owner") or {}).get("login") or "")
        name = str(repository.get("name") or "")
        after = str(payload.get("after") or "")
        db = db if db is not None else _db()
        if not (owner and name) or not registered(db, owner, name):
            return
        if not repository_work_allowed(RepositoryKey("github", owner, name), controls=db):
            return
        # A branch delete sends an all-zero ``after``: nothing to sync to.
        if re.fullmatch(r"[0-9a-f]{40,64}", after) and after.strip("0"):
            # Recorded before the sync reads the branch, so that read clears it. A
            # delayed webhook for an older merge is cleared the same way: any read
            # that starts after it was seen confirms the branch is current.
            db.record_rule_source_pending(owner, name, after, clock())
        if configured() or reader is not None:
            sync_repo(owner, name, db=db, reader=reader, trigger="push", clock=clock)
    except Exception as exc:
        logger.warning("Rule sync on push skipped: %s", type(exc).__name__)


@naming.as_job("rules-sync")
async def run_forever(interval: float = SYNC_INTERVAL_SECONDS, first_delay: float = 60.0) -> None:
    """The hourly sync of every registered GitHub repository."""
    await asyncio.sleep(first_delay)
    warned = False
    while True:
        if configured():
            try:
                results = await asyncio.to_thread(sync_all)
                failed = [r.repo for r in results if r.status == "failed"]
                logger.info(
                    "Hourly rule sync: %d repositories, %d failed", len(results), len(failed)
                )
            except Exception as exc:
                logger.warning("Hourly rule sync crashed: %s", type(exc).__name__)
        elif not warned:
            logger.warning(
                "Repository rule mirror is off: MIRA_GITHUB_APP_ID and "
                "MIRA_GITHUB_PRIVATE_KEY are needed to read rules from Git"
            )
            warned = True
        await asyncio.sleep(interval)
