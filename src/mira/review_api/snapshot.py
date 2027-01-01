"""Frozen PR snapshots and a GitHub provider that cannot write.

``SnapshotReader`` reads PR metadata and the immutable ``base...head`` diff
from GitHub by commit SHA, so a push after capture cannot change what is
reviewed. Fork heads work because the base repository serves the PR's
commits by SHA. ``ReadOnlySnapshotProvider`` is the only provider the engine
sees during an API review: every read is pinned to the frozen head SHA and
every write raises ``ReadOnlyViolation`` before any request is made.
"""

from __future__ import annotations

import asyncio
import base64
import functools
import logging
import os
import ssl
import time
from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any

import httpx

from mira.exceptions import MiraError, ProviderError
from mira.models import FileHistoryEntry, PRInfo
from mira.providers.base import BaseProvider
from mira.providers.github import _file_to_diff
from mira.review_api.git_delta import GitDeltaError, exact_diff

logger = logging.getLogger(__name__)

# GitHub's compare API returns at most 300 files across pages.
_COMPARE_PAGE_SIZE = 100
_COMPARE_MAX_FILES = 300
_HISTORY_READS_AT_ONCE = 8


def _api_url() -> str:
    return os.environ.get("MIRA_GITHUB_API_URL", "https://api.github.com").rstrip("/")


@functools.lru_cache(maxsize=1)
def _tls_context() -> ssl.SSLContext:
    """The TLS settings every reader shares. Loading the certificates takes long
    enough to stall the event loop, so call this in a thread."""
    return httpx.create_ssl_context()


class ReadOnlyViolation(MiraError):
    """The engine tried to write to GitHub during a review-without-post."""


class SnapshotError(MiraError):
    """The PR snapshot could not be captured. ``code`` is stable for clients."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class PullMeta:
    owner: str
    repo: str
    number: int
    title: str
    description: str
    state: str
    head_sha: str
    head_ref: str
    head_repo: str
    base_sha: str
    base_ref: str
    url: str
    author: str
    changed_files: int


@dataclass(frozen=True)
class OpenPull:
    """One row of GitHub's list of open pull requests."""

    # The repository's current name, as webhooks spell it.
    owner: str
    repo: str
    number: int
    head_sha: str
    updated_at: float


@dataclass
class FrozenSnapshot:
    meta: PullMeta
    merge_base_sha: str
    diff_text: str
    changed_paths: list[str]
    # Files GitHub lists but returns no patch for (binary or too large).
    unavailable_paths: list[str] = field(default_factory=list)

    def pr_info(self) -> PRInfo:
        # head_branch carries the SHA so every ref-based read stays pinned.
        return PRInfo(
            title=self.meta.title,
            description=self.meta.description,
            base_branch=self.meta.base_sha,
            head_branch=self.meta.head_sha,
            url=self.meta.url,
            number=self.meta.number,
            owner=self.meta.owner,
            repo=self.meta.repo,
            head_sha=self.meta.head_sha,
            base_sha=self.meta.base_sha,
            author=self.meta.author,
        )


class SnapshotReader:
    """GET-only GitHub client for one repository."""

    def __init__(
        self,
        owner: str,
        repo: str,
        token: Callable[[], Awaitable[str]],
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.owner = owner
        self.repo = repo
        self._token = token
        self._transport = transport

    async def _client(self) -> httpx.AsyncClient:
        if self._transport is not None:
            return httpx.AsyncClient(transport=self._transport, timeout=30, follow_redirects=True)
        tls = await asyncio.to_thread(_tls_context)
        return httpx.AsyncClient(verify=tls, timeout=30, follow_redirects=True)

    async def _get(self, path: str, *, params: dict[str, Any] | None = None) -> httpx.Response:
        started = time.monotonic()
        token = await self._token()
        headers = {"Authorization": f"token {token}", "Accept": "application/vnd.github+json"}
        url = f"{_api_url()}/repos/{self.owner}/{self.repo}{path}"
        try:
            async with await self._client() as client:
                return await client.get(url, headers=headers, params=params)
        except httpx.HTTPError as exc:
            raise SnapshotError("github_unavailable", f"GitHub request failed: {exc}") from exc
        finally:
            logger.info(
                "review GitHub fetch path=%s seconds=%.3f", path, time.monotonic() - started
            )

    async def get_pull(self, number: int) -> PullMeta:
        resp = await self._get(f"/pulls/{number}")
        if resp.status_code == 404:
            raise SnapshotError("pr_not_found", f"{self.owner}/{self.repo}#{number} not found")
        if resp.status_code >= 400:
            raise SnapshotError("github_unavailable", f"GitHub returned {resp.status_code}")
        data = resp.json()
        head = data.get("head") or {}
        base = data.get("base") or {}
        user = data.get("user") or {}
        return PullMeta(
            owner=self.owner,
            repo=self.repo,
            number=int(data.get("number") or number),
            title=data.get("title") or "",
            description=data.get("body") or "",
            state=data.get("state") or "",
            head_sha=head.get("sha") or "",
            head_ref=head.get("ref") or "",
            head_repo=((head.get("repo") or {}).get("full_name")) or "",
            base_sha=base.get("sha") or "",
            base_ref=base.get("ref") or "",
            url=data.get("html_url") or "",
            author=user.get("login") or "",
            changed_files=int(data.get("changed_files") or 0),
        )

    async def recent_open_pulls(self, since: float) -> list[OpenPull]:
        """Open pull requests, drafts included, that changed after ``since``."""
        pulls: list[OpenPull] = []
        page = 1
        while True:
            resp = await self._get(
                "/pulls",
                params={
                    "state": "open",
                    "sort": "updated",
                    "direction": "desc",
                    "per_page": 100,
                    "page": page,
                },
            )
            if resp.status_code >= 400:
                raise SnapshotError("github_unavailable", f"GitHub returned {resp.status_code}")
            batch = resp.json()
            for item in batch:
                updated_at = datetime.fromisoformat(item["updated_at"]).timestamp()
                if updated_at < since:
                    return pulls
                base_repo = item["base"]["repo"]
                pulls.append(
                    OpenPull(
                        owner=base_repo["owner"]["login"],
                        repo=base_repo["name"],
                        number=int(item["number"]),
                        head_sha=item["head"]["sha"],
                        updated_at=updated_at,
                    )
                )
            if len(batch) < 100:
                return pulls
            page += 1

    async def freeze(self, meta: PullMeta) -> FrozenSnapshot:
        """Capture ``base_sha...head_sha`` (three-dot, like the PR's own diff).

        Fails with ``diff_incomplete`` when GitHub returns fewer files than the
        PR changed, so a truncated diff is never reported as full coverage.
        """
        files: list[dict[str, Any]] = []
        merge_base = ""
        page = 1
        while True:
            resp = await self._get(
                f"/compare/{meta.base_sha}...{meta.head_sha}",
                params={"per_page": _COMPARE_PAGE_SIZE, "page": page},
            )
            if resp.status_code == 404:
                raise SnapshotError("diff_unavailable", "GitHub cannot compare these commits")
            if resp.status_code >= 400:
                raise SnapshotError(
                    "diff_unavailable", f"GitHub compare returned {resp.status_code}"
                )
            data = resp.json()
            merge_base = merge_base or ((data.get("merge_base_commit") or {}).get("sha") or "")
            batch = data.get("files") or []
            files.extend(batch)
            if len(batch) < _COMPARE_PAGE_SIZE or len(files) >= _COMPARE_MAX_FILES:
                break
            page += 1
        if meta.changed_files and len(files) < meta.changed_files:
            raise SnapshotError(
                "diff_incomplete",
                f"GitHub returned {len(files)} of {meta.changed_files} changed files",
            )
        parts: list[str] = []
        unavailable: list[str] = []
        for f in files:
            if f.get("patch"):
                parts.append(_file_to_diff(f))
            else:
                unavailable.append(f.get("filename") or "?")
        return FrozenSnapshot(
            meta=meta,
            merge_base_sha=merge_base,
            diff_text="\n\n".join(parts),
            changed_paths=[f.get("filename") or "?" for f in files],
            unavailable_paths=unavailable,
        )

    async def incremental(
        self,
        meta: PullMeta,
        previous_sha: str,
        *,
        paths: Collection[str],
        previous_paths: Collection[str] = (),
    ) -> FrozenSnapshot:
        """Compare the exact head trees, including across a rewrite of the branch."""
        try:
            delta = await self.freeze(replace(meta, base_sha=previous_sha, changed_files=0))
        except SnapshotError as exc:
            reason = exc.code
        else:
            if delta.merge_base_sha != previous_sha:
                reason = "rewritten_history"
            elif len(delta.changed_paths) >= _COMPARE_MAX_FILES:
                reason = "compare_file_limit"
            elif delta.unavailable_paths:
                reason = "compare_missing_patch"
            else:
                return delta

        # Compare the actual trees of the two immutable commits, within the PR.
        try:
            token = await self._token()
            async with await self._client() as client:
                diff, changed_paths = await exact_diff(
                    client,
                    f"{_api_url()}/repos/{self.owner}/{self.repo}",
                    token,
                    previous_sha,
                    meta.head_sha,
                    paths,
                    previous_paths=previous_paths,
                )
        except GitDeltaError as exc:
            raise SnapshotError(
                f"{reason}/{exc.reason}", "Cannot recover an exact commit delta"
            ) from exc
        except (MiraError, OSError, httpx.HTTPError) as exc:
            raise SnapshotError(
                f"{reason}/git_client_unavailable", "Cannot read exact Git objects"
            ) from exc
        logger.info("review exact Git comparison recovered reason=%s", reason)
        return FrozenSnapshot(meta, previous_sha, diff, changed_paths)

    async def pull_commits(self, meta: PullMeta) -> list[dict[str, Any]]:
        """Read full commit messages in the frozen PR's base-to-head range."""
        commits: list[dict[str, Any]] = []
        page = 1
        while True:
            response = await self._get(
                f"/compare/{meta.base_sha}...{meta.head_sha}",
                params={"per_page": _COMPARE_PAGE_SIZE, "page": page},
            )
            response.raise_for_status()
            commits.extend(response.json()["commits"])
            if "next" not in response.links:
                return commits
            page += 1

    async def posted_review_body(self, number: int, review_id: str) -> str:
        response = await self._get(f"/pulls/{number}/reviews/{review_id}")
        response.raise_for_status()
        return response.json().get("body") or ""

    async def issue_comments(self, number: int) -> list[dict[str, str]]:
        """Issue comments already on the pull request. One listing, no wait."""
        comments: list[dict[str, str]] = []
        page = 1
        while True:
            resp = await self._get(
                f"/issues/{number}/comments",
                params={"per_page": 100, "page": page},
            )
            if resp.status_code >= 400:
                raise SnapshotError(
                    "github_unavailable",
                    f"GitHub comments returned {resp.status_code}",
                )
            batch = resp.json()
            if not isinstance(batch, list):
                raise SnapshotError("github_unavailable", "GitHub comments were not a list")
            for item in batch:
                if not isinstance(item, dict):
                    continue
                user = item.get("user") or {}
                comments.append(
                    {
                        "login": str(user.get("login") or ""),
                        "body": str(item.get("body") or ""),
                    }
                )
            if len(batch) < 100:
                break
            page += 1
        return comments

    async def file_content(self, path: str, ref: str) -> str:
        resp = await self._get(f"/contents/{path}", params={"ref": ref})
        if resp.status_code >= 400:
            raise ProviderError(f"Failed to fetch file content: HTTP {resp.status_code}")
        content = resp.json().get("content", "")
        return base64.b64decode(content).decode("utf-8")

    async def default_branch_file(self, path: str) -> str | None:
        response = await self._get(f"/contents/{path}")
        if response.status_code == 404:
            return None
        response.raise_for_status()
        return base64.b64decode(response.json()["content"]).decode("utf-8")

    async def tree(self, ref: str) -> list[str]:
        resp = await self._get(f"/git/trees/{ref}", params={"recursive": "1"})
        if resp.status_code >= 400:
            return []
        return [i["path"] for i in resp.json().get("tree", []) if i.get("type") == "blob"]

    async def history(self, path: str, ref: str, limit: int) -> list[FileHistoryEntry]:
        resp = await self._get("/commits", params={"path": path, "sha": ref, "per_page": limit})
        if resp.status_code != 200:
            return []
        entries: list[FileHistoryEntry] = []
        for item in resp.json()[:limit]:
            commit = item.get("commit") or {}
            author = commit.get("author") or {}
            message = (commit.get("message") or "").strip().split("\n\n", 1)[0][:300]
            entries.append(
                FileHistoryEntry(
                    sha=str(item.get("sha", ""))[:8],
                    message=message,
                    author=str(author.get("name", "")),
                    date=str(author.get("date", "")),
                )
            )
        return entries


def changed_paths_from_diff(diff: str) -> list[str]:
    """Paths named by ``diff --git`` lines. The ``b/`` prefix is removed."""
    paths: list[str] = []
    for line in diff.splitlines():
        if not line.startswith("diff --git "):
            continue
        path = _diff_b_path(line[len("diff --git ") :])
        if path and path not in paths:
            paths.append(path)
    return paths


def _diff_b_path(rest: str) -> str:
    if rest.startswith('"'):
        end = rest.find('" ', 1)
        if end < 0:
            return ""
        second = rest[end + 2 :]
        if len(second) >= 2 and second[0] == '"' and second[-1] == '"':
            second = second[1:-1]
    else:
        parts = rest.split(" ")
        second = parts[-1] if parts else ""
    if second.startswith("b/"):
        return second[2:]
    return ""


def local_snapshot(
    owner: str, repo: str, base_sha: str, head_sha: str, diff: str
) -> FrozenSnapshot:
    """A snapshot the caller already captured. It does not read GitHub."""
    paths = changed_paths_from_diff(diff)
    meta = PullMeta(
        owner=owner,
        repo=repo,
        number=0,
        title="",
        description="",
        state="local",
        head_sha=head_sha,
        head_ref="",
        head_repo="",
        base_sha=base_sha,
        base_ref="",
        url="",
        author="",
        changed_files=len(paths),
    )
    return FrozenSnapshot(
        meta=meta,
        merge_base_sha=base_sha,
        diff_text=diff,
        changed_paths=paths,
    )


class ReadOnlySnapshotProvider(BaseProvider):
    """Engine-facing provider for one frozen snapshot. Reads only.

    A local snapshot has no reader. File content and history are empty, and
    the tree is the changed paths in the diff. Writes still raise.
    """

    def __init__(
        self,
        reader: SnapshotReader | None,
        snapshot: FrozenSnapshot,
        *,
        comparison_base_sha: str | None = None,
        enable_repository_rules: bool = True,
    ) -> None:
        self._reader = reader
        self._snapshot = snapshot
        self._comparison_base_sha = comparison_base_sha or snapshot.merge_base_sha
        self._enable_repository_rules = enable_repository_rules
        self.write_attempts: list[str] = []

    def _deny(self, op: str) -> ReadOnlyViolation:
        self.write_attempts.append(op)
        return ReadOnlyViolation(f"review-without-post refused GitHub write: {op}")

    # ── reads, pinned to the frozen head ──

    async def get_pr_info(self, pr_url: str) -> PRInfo:
        return self._snapshot.pr_info()

    async def get_pr_diff(self, pr_info: PRInfo) -> str:
        return self._snapshot.diff_text

    async def get_pr_description(self, pr_info: PRInfo) -> str:
        return self._snapshot.meta.description

    async def get_file_content(self, pr_info: PRInfo, path: str, ref: str) -> str:
        if self._reader is None:
            return ""
        return await self._reader.file_content(path, self._snapshot.meta.head_sha)

    async def get_review_base_file(self, pr_info: PRInfo, path: str, ref: str) -> str:
        if self._reader is None:
            return ""
        if ref != self._comparison_base_sha:
            raise ProviderError("Old-side file read is outside the frozen comparison")
        return await self._reader.file_content(path, ref)

    async def get_default_branch_file(self, pr_info: PRInfo, path: str) -> str | None:
        if self._reader is None or not self._enable_repository_rules:
            return None
        return await self._reader.default_branch_file(path)

    async def get_review_merge_base(self, pr_info: PRInfo, base: str) -> str:
        return self._comparison_base_sha

    async def get_repo_tree(self, pr_info: PRInfo, ref: str) -> list[str]:
        if self._reader is None:
            return list(self._snapshot.changed_paths)
        return await self._reader.tree(self._snapshot.meta.head_sha)

    async def get_file_history(
        self, pr_info: PRInfo, paths: list[str], max_per_file: int = 5
    ) -> dict[str, list[FileHistoryEntry]]:
        if self._reader is None:
            return {}
        reader, head = self._reader, self._snapshot.meta.head_sha
        room = asyncio.Semaphore(_HISTORY_READS_AT_ONCE)

        async def read(path: str) -> list[FileHistoryEntry]:
            async with room:
                return await reader.history(path, head, max_per_file)

        # A failure or a stop ends every read before it reaches the caller.
        try:
            async with asyncio.TaskGroup() as group:
                reads = [group.create_task(read(path)) for path in paths]
        except ExceptionGroup as failed:
            raise failed.exceptions[0] from None
        found = [task.result() for task in reads]
        return {path: history for path, history in zip(paths, found, strict=True) if history}

    # ── writes ──

    async def post_review(self, pr_info: PRInfo, rendered: object) -> list[int]:
        raise self._deny("post_review")

    async def post_comment(self, pr_info: PRInfo, body: str) -> None:
        raise self._deny("post_comment")

    async def find_bot_comment(self, pr_info: PRInfo, marker: str) -> int | None:
        raise self._deny("find_bot_comment")

    async def update_comment(self, pr_info: PRInfo, comment_id: int, body: str) -> None:
        raise self._deny("update_comment")

    async def resolve_outdated_review_threads(self, pr_info: PRInfo) -> int:
        raise self._deny("resolve_outdated_review_threads")

    async def resolve_threads(self, pr_info: PRInfo, thread_ids: list[str]) -> int:
        raise self._deny("resolve_threads")

    async def update_pr_description(self, pr_info: PRInfo, body: str) -> None:
        raise self._deny("update_pr_description")

    async def add_label(self, pr_info: PRInfo, label: str) -> None:
        raise self._deny("add_label")

    async def remove_label(self, pr_info: PRInfo, label: str) -> None:
        raise self._deny("remove_label")

    async def reply_to_review_comment(self, pr_info: PRInfo, comment_id: int, body: str) -> None:
        raise self._deny("reply_to_review_comment")
