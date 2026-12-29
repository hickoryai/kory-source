"""GitHub provider using PyGithub."""

from __future__ import annotations

import asyncio
import base64
import itertools
import logging
import os
import re
from collections import Counter, defaultdict
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

import httpx
from github import Github, GithubException
from github.GithubRetry import GithubRetry
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential
from urllib3 import Retry

from mira.exceptions import (
    ProviderError,
    RepositoryMismatch,
    StaleReviewError,
    UnanchoredReviewError,
)
from mira.models import (
    BotThreadRecord,
    FileHistoryEntry,
    HumanReviewComment,
    OpenPRRef,
    PRInfo,
    ReviewComment,
    UnresolvedThread,
)
from mira.providers.base import BaseProvider

if TYPE_CHECKING:
    from mira.review_publish import RenderedReview

# Shared comment-formatting helpers (re-exported for back-compat — callers and
# tests import these names from this module).
from mira.providers.formatting import (  # noqa: F401
    _CATEGORY_DISPLAY,
    REVIEW_SUMMARY_HEADING,
    parse_bot_comment_metadata,
)
from mira.providers.formatting import (  # noqa: F401
    format_comment_body as _format_comment_body,
)
from mira.providers.review_classification import (
    classify_review_comment,
    is_own_review,
    normalize_login,
)

# Transient errors worth retrying — network issues and GitHub server errors.
_RETRYABLE = (ConnectionError, TimeoutError, httpx.TransportError, GithubException)

logger = logging.getLogger(__name__)

_retry_transient = retry(
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=2, max=30),
    retry=retry_if_exception_type(_RETRYABLE),
    reraise=True,
)

# GitHub Enterprise: set MIRA_GITHUB_API_URL (and MIRA_GITHUB_GRAPHQL_URL if non-default).
_GITHUB_API_URL = os.environ.get(
    "MIRA_GITHUB_API_URL",
    "https://api.github.com",
).rstrip("/")
_GRAPHQL_URL = os.environ.get(
    "MIRA_GITHUB_GRAPHQL_URL",
    f"{_GITHUB_API_URL}/graphql",
)


def _single_post_retry() -> GithubRetry:
    """PyGithub's retry policy minus POST: a resent create_review can duplicate."""
    return GithubRetry(allowed_methods=Retry.DEFAULT_ALLOWED_METHODS - {"POST"})


_normalize_login = normalize_login  # Backward-compatible private import.


_REVIEW_THREADS_QUERY = """
query($owner: String!, $repo: String!, $number: Int!, $cursor: String) {
  viewer { login }
  repository(owner: $owner, name: $repo) {
    pullRequest(number: $number) {
      reviewThreads(first: 100, after: $cursor) {
        pageInfo {
          hasNextPage
          endCursor
        }
        nodes {
          id
          isResolved
          isOutdated
          comments(first: 1) {
            nodes {
              author { login }
              body
              path
              line
              originalLine
            }
          }
        }
      }
    }
  }
}
"""

_RESOLVE_THREAD_MUTATION = """
mutation($threadId: ID!) {
  resolveReviewThread(input: {threadId: $threadId}) {
    thread { id isResolved }
  }
}
"""

_COMMENT_THREAD_QUERY = """
query($owner: String!, $repo: String!, $number: Int!, $cursor: String) {
  repository(owner: $owner, name: $repo) {
    pullRequest(number: $number) {
      reviewThreads(first: 50, after: $cursor) {
        pageInfo { hasNextPage endCursor }
        nodes {
          id
          isResolved
          comments(first: 100) {
            nodes { id }
          }
        }
      }
    }
  }
}
"""

# ``isResolved`` alone is not human-action evidence.  This query includes the
# resolver identity and REST comment ids needed to verify that evidence.
_ACTED_REVIEW_THREADS_QUERY = """
query($owner: String!, $repo: String!, $number: Int!, $cursor: String) {
  repository(owner: $owner, name: $repo) {
    pullRequest(number: $number) {
      reviewThreads(first: 100, after: $cursor) {
        pageInfo { hasNextPage endCursor }
        nodes {
          isResolved
          resolvedBy { login __typename }
          comments(first: 100) { nodes { databaseId } }
        }
      }
    }
  }
}
"""

_AGREEMENT_REPLY = re.compile(
    r"^\s*(?:agreed|agree|good catch|fixed|addressed|done|makes sense)\b",
    re.IGNORECASE,
)


def _is_clear_agreement_reply(body: str) -> bool:
    """Keep acknowledgement evidence conservative and explicit."""
    return bool(_AGREEMENT_REPLY.match(body or "")) and not re.search(
        r"\b(?:not|no|disagree|but|however|wrong|incorrect)\b", body or "", re.IGNORECASE
    )


# Matches: https://github.com/owner/repo/pull/123 or owner/repo#123
_PR_URL_PATTERN = re.compile(
    r"(?:https?://github\.com/)?(?P<owner>[^/\s]+)/(?P<repo>[^/\s#]+)(?:/pull/|#)(?P<number>\d+)"
)


def parse_pr_url(pr_url: str) -> tuple[str, str, int]:
    """Parse a PR URL or shorthand into (owner, repo, number)."""
    match = _PR_URL_PATTERN.match(pr_url.strip())
    if not match:
        raise ProviderError(
            f"Cannot parse PR URL: {pr_url}. "
            "Expected format: https://github.com/owner/repo/pull/123 or owner/repo#123"
        )
    return match.group("owner"), match.group("repo"), int(match.group("number"))


def _file_to_diff(f: dict[str, Any]) -> str:
    """Rebuild a unified-diff file section from a GitHub files-API entry.

    The API returns each file's ``patch`` without the ``diff --git`` /
    ``---`` / ``+++`` headers unidiff needs, so reconstruct them from the
    entry's ``filename``/``status``/``previous_filename``.
    """
    path = f["filename"]
    status = f.get("status", "modified")
    patch = f["patch"]
    if status == "renamed":
        prev = f.get("previous_filename") or path
        header = [
            f"diff --git a/{prev} b/{path}",
            f"rename from {prev}",
            f"rename to {path}",
            f"--- a/{prev}",
            f"+++ b/{path}",
        ]
    elif status == "added":
        header = [
            f"diff --git a/{path} b/{path}",
            "new file mode 100644",
            "--- /dev/null",
            f"+++ b/{path}",
        ]
    elif status == "removed":
        header = [
            f"diff --git a/{path} b/{path}",
            "deleted file mode 100644",
            f"--- a/{path}",
            "+++ /dev/null",
        ]
    else:
        header = [f"diff --git a/{path} b/{path}", f"--- a/{path}", f"+++ b/{path}"]
    return "\n".join(header) + "\n" + patch


def _async_constant(value: str) -> Callable[[], Awaitable[str]]:
    async def _const() -> str:
        return value

    return _const


_WRITE_PERMISSIONS = frozenset({"admin", "maintain", "push", "write"})
_READ_PERMISSIONS = frozenset({"pull", "read", "triage"})


def _normalize_permission(permission: str | None) -> str | None:
    value = (permission or "").lower()
    if value in _WRITE_PERMISSIONS:
        return "write"
    if value in _READ_PERMISSIONS:
        return "read"
    if value == "none":
        return "none"
    return None


def _is_repository(repository_id: str, data: dict[str, Any]) -> bool:
    """Whether GitHub's repository ``data`` has this id: node id, older node id or number."""
    number, node_id = data["id"], data["node_id"]
    known = type(number) is int and number > 0 and isinstance(node_id, str)
    if not known or node_id.split() != [node_id]:
        raise ValueError("not a repository")  # malformed, so it confirms nothing
    older = base64.b64encode(f"010:Repository{number}".encode()).decode()
    return repository_id in (node_id, older, str(number))


class GitHubProvider(BaseProvider):
    """GitHub code hosting provider."""

    def __init__(self, token: str | Callable[[], Awaitable[str]]) -> None:
        if not token:
            raise ProviderError("GitHub token is required")
        self._token_supplier = _async_constant(token) if isinstance(token, str) else token

    async def _resolve_token(self) -> str:
        return await self._token_supplier()

    def _make_client(self, token: str):
        return Github(token, base_url=_GITHUB_API_URL)

    def _make_single_post_client(self, token: str):
        """Client whose transport retries reads but never resends a POST."""
        return Github(
            token,
            base_url=_GITHUB_API_URL,
            retry=_single_post_retry(),
        )

    async def get_pr_info(self, pr_url: str) -> PRInfo:
        owner, repo, number = parse_pr_url(pr_url)
        token = await self._resolve_token()
        gh = self._make_client(token)

        @_retry_transient
        def _fetch() -> PRInfo:
            gh_repo = gh.get_repo(f"{owner}/{repo}")
            pr = gh_repo.get_pull(number)
            user = pr.user
            return PRInfo(
                title=pr.title or "",
                description=pr.body or "",
                base_branch=pr.base.ref,
                head_branch=pr.head.ref,
                url=pr.html_url,
                number=pr.number,
                owner=owner,
                repo=repo,
                head_sha=pr.head.sha or "",
                base_sha=pr.base.sha or "",
                author=(user.login or "") if user else "",
                author_avatar_url=(user.avatar_url or "") if user else "",
            )

        try:
            return await asyncio.to_thread(_fetch)
        except ProviderError:
            raise
        except Exception as e:
            raise ProviderError(f"Failed to fetch PR info: {e}") from e

    async def get_repo_permission(
        self,
        owner: str,
        repo: str,
        username: str,
        *,
        user_id: int | None = None,
    ) -> str | None:
        """Fetch a user's collaborator permission, normalized for authz."""
        token = await self._resolve_token()
        gh = self._make_client(token)

        def _fetch() -> str:
            return gh.get_repo(f"{owner}/{repo}").get_collaborator_permission(username)

        try:
            permission = await asyncio.to_thread(_fetch)
        except GithubException as exc:
            if getattr(exc, "status", None) == 404:
                return "none"
            raise ProviderError(f"Failed to fetch repo permission for {username}: {exc}") from exc
        except Exception as exc:
            raise ProviderError(f"Failed to fetch repo permission for {username}: {exc}") from exc
        return _normalize_permission(permission)

    async def get_account_permission(
        self, owner: str, repo: str, username: str, repository_id: str
    ) -> tuple[int, str | None]:
        """The id of the account that holds ``username`` now, with its permission.

        Both come from one answer, so they describe the same account. Unlike
        ``get_repo_permission``, it is an error, not "none", when the token cannot
        see the repository, and ``RepositoryMismatch`` when another one than
        ``repository_id`` has the name now.
        """
        url = f"{_GITHUB_API_URL}/repos/{quote(owner, safe='')}/{quote(repo, safe='')}"
        headers = {
            "Authorization": f"token {await self._resolve_token()}",
            "Accept": "application/vnd.github+json",
        }
        try:
            # No redirects: a moved repository must not decide for the one asked about.
            async with httpx.AsyncClient(headers=headers, follow_redirects=False) as client:
                found = await client.get(url)
                if found.status_code != 200:
                    raise ProviderError(f"Repository lookup answered HTTP {found.status_code}")
                repository = found.json()
                if not _is_repository(repository_id, repository):
                    raise RepositoryMismatch("The repository's id is not the one configured")
                # By number: the name may pass to another repository between the two.
                by_id = f"{_GITHUB_API_URL}/repositories/{repository['id']}"
                resp = await client.get(
                    f"{by_id}/collaborators/{quote(username, safe='')}/permission"
                )
                if resp.status_code == 404:
                    # Either the account or the repository is gone.
                    found = await client.get(by_id)
                    if found.status_code != 200:
                        raise ProviderError(f"Repository lookup answered HTTP {found.status_code}")
                    seen = found.json()
                    if not _is_repository(repository_id, seen) or seen["id"] != repository["id"]:
                        raise ProviderError("Repository lookup answered with another repository")
                    return 0, "none"
            if resp.status_code != 200:
                raise ProviderError(f"Repo permission lookup answered HTTP {resp.status_code}")
            data = resp.json()
            account_id, permission = data["user"]["id"], _normalize_permission(data["permission"])
        except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError) as exc:
            raise ProviderError(f"Repo permission lookup failed: {type(exc).__name__}") from exc
        if type(account_id) is not int or account_id <= 0 or permission is None:
            raise ProviderError("Repo permission lookup gave an unknown answer")
        return account_id, permission

    async def get_pr_diff(self, pr_info: PRInfo) -> str:
        diff_url = f"{_GITHUB_API_URL}/repos/{pr_info.owner}/{pr_info.repo}/pulls/{pr_info.number}"
        token = await self._resolve_token()
        headers = {
            "Authorization": f"token {token}",
            "Accept": "application/vnd.github.v3.diff",
        }

        @_retry_transient
        async def _fetch_diff() -> str:
            async with httpx.AsyncClient() as client:
                resp = await client.get(diff_url, headers=headers, follow_redirects=True)
                if resp.status_code == 406:
                    # GitHub 406s once a PR diff exceeds its ~20,000-line cap.
                    # Fall back to per-file patches from the files API.
                    logger.info(
                        "PR diff too large for single fetch (406); falling back to per-file patches"
                    )
                    return await self._fetch_files_diff(
                        client,
                        f"{_GITHUB_API_URL}/repos/{pr_info.owner}/{pr_info.repo}/pulls/{pr_info.number}/files",
                        pr_info,
                    )
                resp.raise_for_status()
                return resp.text

        try:
            return await _fetch_diff()
        except ProviderError:
            raise
        except Exception as e:
            raise ProviderError(f"Failed to fetch PR diff: {e}") from e

    async def _fetch_files_diff(
        self, client: httpx.AsyncClient, files_url: str, pr_info: PRInfo
    ) -> str:
        """Synthesize a unified diff from per-file patches (files API).

        Fallback for when the .diff media type 406s (diff over GitHub's
        ~20,000-line cap). Paginates up to GitHub's 3000-file ceiling; files
        too large for an individual patch arrive without one and are skipped
        with a warning.
        """
        token = await self._resolve_token()
        headers = {
            "Authorization": f"token {token}",
            "Accept": "application/vnd.github+json",
        }
        files: list[dict[str, Any]] = []
        page = 1
        while True:
            resp = await client.get(
                files_url,
                headers=headers,
                params={"per_page": 100, "page": page},
                follow_redirects=True,
            )
            resp.raise_for_status()
            batch = resp.json()
            files.extend(batch)
            if len(batch) < 100 or len(files) >= 3000:
                break
            page += 1

        parts: list[str] = []
        skipped: list[str] = []
        for f in files:
            if f.get("patch"):
                parts.append(_file_to_diff(f))
            else:
                skipped.append(f.get("filename", "?"))
        if skipped:
            logger.warning(
                "Per-file diff fallback: %d file(s) too large for individual patches, skipped in %s: %s",
                len(skipped),
                pr_info.url,
                ", ".join(skipped[:10]) + ("…" if len(skipped) > 10 else ""),
            )
        return "\n\n".join(parts)

    async def get_compare_diff(
        self,
        pr_info: PRInfo,
        base_sha: str,
        head_sha: str,
    ) -> str:
        """Fetch a unified diff between two commits via GitHub's compare API.

        Used by round 2+ reviews so we only review what's been pushed since
        the last review (``last_reviewed_sha``..``current_head_sha``) rather
        than re-flagging every file in the PR.

        Returns an empty string if the two SHAs are identical (nothing new
        to review).
        """
        if base_sha == head_sha or not base_sha or not head_sha:
            return ""
        url = (
            f"{_GITHUB_API_URL}/repos/{pr_info.owner}/{pr_info.repo}"
            f"/compare/{base_sha}...{head_sha}"
        )
        token = await self._resolve_token()
        headers = {
            "Authorization": f"token {token}",
            "Accept": "application/vnd.github.v3.diff",
        }

        @_retry_transient
        async def _fetch() -> str:
            async with httpx.AsyncClient() as client:
                resp = await client.get(url, headers=headers, follow_redirects=True)
                resp.raise_for_status()
                return resp.text

        try:
            return await _fetch()
        except Exception as e:
            raise ProviderError(f"Failed to fetch compare diff: {e}") from e

    async def list_open_prs(
        self,
        owner: str,
        repo: str,
        limit: int = 20,
    ) -> list[OpenPRRef]:
        """List the most recently updated open PRs in a repo.

        Returns lightweight refs (no diff fetched) used by cross-PR overlap
        detection to decide which PRs are worth comparing in depth. Capped at
        ``limit`` to bound the work on busy repos.
        """

        token = await self._resolve_token()
        gh = self._make_client(token)

        @_retry_transient
        def _fetch() -> list[OpenPRRef]:
            gh_repo = gh.get_repo(f"{owner}/{repo}")
            pulls = gh_repo.get_pulls(state="open", sort="updated", direction="desc")
            out: list[OpenPRRef] = []
            for pr in itertools.islice(pulls, limit):
                out.append(
                    OpenPRRef(
                        number=pr.number,
                        title=pr.title or "",
                        body=pr.body or "",
                        head_sha=pr.head.sha or "",
                        author=(pr.user.login if pr.user else ""),
                        draft=bool(pr.draft),
                        base_ref=pr.base.ref if pr.base else "",
                        head_ref=pr.head.ref if pr.head else "",
                        url=pr.html_url,
                    )
                )
            return out

        try:
            return await asyncio.to_thread(_fetch)
        except Exception as e:
            raise ProviderError(f"Failed to list open PRs: {e}") from e

    async def get_pr_files(
        self,
        owner: str,
        repo: str,
        number: int,
        limit: int = 300,
    ) -> list[str]:
        """Return the file paths changed by a PR (filenames only).

        Far cheaper than fetching the full diff — used as the fallback when a
        candidate PR has no cached fingerprint (or it's stale). Returns an empty
        list if the PR has vanished (closed/merged mid-review).
        """

        token = await self._resolve_token()
        gh = self._make_client(token)

        @_retry_transient
        def _fetch() -> list[str]:
            gh_repo = gh.get_repo(f"{owner}/{repo}")
            pr = gh_repo.get_pull(number)
            return [f.filename for f in itertools.islice(pr.get_files(), limit)]

        try:
            return await asyncio.to_thread(_fetch)
        except GithubException as e:
            if getattr(e, "status", None) == 404:
                return []
            raise ProviderError(f"Failed to fetch PR files: {e}") from e
        except Exception as e:
            raise ProviderError(f"Failed to fetch PR files: {e}") from e

    async def post_review(self, pr_info: PRInfo, rendered: RenderedReview) -> list[int]:
        """Post one rendered COMMENT review on ``rendered.commit_sha``.

        The body and every inline comment come from ``mira.review_publish``;
        this method only transports them. With no commit sha (an older
        caller), the review lands on the pull request's latest commit. The
        event is always COMMENT: this method never requests changes.

        A 422 posts once more on the same commit with the walkthrough and every
        finding in the body (``body_with_all_findings``); comments are never
        posted one by one. With ``require_current_head`` the head is checked
        again first, and a second failure raises ``UnanchoredReviewError``;
        otherwise it raises ``ProviderError``.
        """
        from mira.registry.required_decisions import finding_key, is_required, posted_finding_refs

        self.last_review_id: int | None = None
        if rendered.is_empty:
            return []
        commit_sha = rendered.commit_sha or None
        require_current_head = rendered.require_current_head
        review_body = rendered.body
        required_refs = {
            item.index: (finding_key(item.comment), commit_sha)
            for item in rendered.inline
            if commit_sha and is_required(item.comment)
        }
        required_counts = Counter(required_refs.values())

        # The line GitHub anchors a comment to (the end line for multi-line).
        def _anchor(c: ReviewComment) -> int:
            return c.end_line if (c.end_line and c.end_line > c.line) else c.line

        review_comments: list[dict[str, str | int]] = []
        for item in rendered.inline:
            comment = item.comment
            rc: dict[str, str | int] = {"path": comment.path, "body": item.body}
            if comment.end_line and comment.end_line > comment.line:
                rc["start_line"] = comment.line
                rc["line"] = comment.end_line
            else:
                rc["line"] = comment.line
            review_comments.append(rc)

        token = await self._resolve_token()
        # The current-head path (the automatic reviewer) retries a failed
        # write itself, after checking whether the review landed. Its client
        # never resends a POST, because creating a review is not idempotent.
        gh = (
            self._make_single_post_client(token)
            if require_current_head
            else self._make_client(token)
        )

        def _prepare() -> tuple[Any, Any]:
            gh_repo = gh.get_repo(f"{pr_info.owner}/{pr_info.repo}")
            pr = gh_repo.get_pull(pr_info.number)

            if commit_sha:
                try:
                    latest_commit = gh_repo.get_commit(commit_sha)
                except GithubException as exc:
                    raise ProviderError(
                        f"Frozen commit {commit_sha} is unavailable ({getattr(exc, 'status', '?')})"
                    ) from exc
            else:
                commits = list(pr.get_commits())
                if not commits:
                    raise ProviderError("PR has no commits")
                latest_commit = commits[-1]
            logger.info(
                "Posting COMMENT review on %s",
                getattr(latest_commit, "sha", None) or commit_sha or "latest",
            )

            if require_current_head:
                _require_head(pr)
            return pr, latest_commit

        def _require_head(pr: Any) -> None:
            pr.update()
            if pr.head.sha != commit_sha:
                raise StaleReviewError("Pull request head changed before review submission")

        def _post_body_only(pr: Any, latest_commit: Any, rejected: GithubException) -> list[int]:
            # One review on the same commit, every finding and the walkthrough
            # in its body. Comments are never posted one by one: that drops the
            # body and the findings already moved into it.
            logger.warning(
                "Batch review rejected (422: %s); posting every finding in the body",
                rejected.data,
            )
            if require_current_head:
                if not review_comments:
                    raise UnanchoredReviewError(
                        "Current-head review was rejected with no inline comments to move"
                    ) from rejected
                _retry_transient(_require_head)(pr)
            try:
                review = pr.create_review(
                    commit=latest_commit,
                    body=rendered.body_with_all_findings,
                    event="COMMENT",
                    comments=[],
                )
            except GithubException as exc:
                message = f"Review was rejected again with findings in the body ({exc.status})"
                if require_current_head:
                    raise UnanchoredReviewError(message) from exc
                raise ProviderError(message) from exc
            self.last_review_id = int(getattr(review, "id", 0) or 0)
            return [0] * rendered.comment_count

        def _create(pr: Any, latest_commit: Any) -> list[int]:
            # GitHub comment IDs aligned to ReviewResult.comments (0 = unknown).
            ids = [0] * rendered.comment_count

            try:
                review = pr.create_review(
                    commit=latest_commit,
                    body=review_body,
                    event="COMMENT",
                    comments=review_comments,  # type: ignore[arg-type]
                )
                self.last_review_id = int(getattr(review, "id", 0) or 0)
                # GitHub can omit both line fields or return several findings on one line.
                # Required findings carry their own identity within this review.
                try:
                    by_loc: dict[tuple[str, int], int] = {}
                    by_finding: dict[tuple[str, str], list[int]] = defaultdict(list)
                    for posted_c in pr.get_single_review_comments(review.id):
                        refs = posted_finding_refs(posted_c.body or "") if required_refs else []
                        if refs:
                            for posted_ref in refs:
                                by_finding[posted_ref].append(posted_c.id if len(refs) == 1 else 0)
                            continue
                        ln = posted_c.line
                        if ln is None:
                            ln = getattr(posted_c, "original_line", 0) or 0
                        by_loc[(posted_c.path, ln)] = posted_c.id
                    for item in rendered.inline:
                        ref = required_refs.get(item.index)
                        if ref is None:
                            ids[item.index] = by_loc.get(
                                (item.comment.path, _anchor(item.comment)), 0
                            )
                        elif required_counts[ref] == 1 and len(by_finding[ref]) == 1:
                            ids[item.index] = by_finding[ref][0]
                except Exception:
                    logger.warning(
                        "Could not map comment IDs for review %s on %s",
                        self.last_review_id,
                        pr_info.url,
                        exc_info=True,
                    )
                return ids
            except GithubException as exc:
                if exc.status != 422:
                    raise
                return _post_body_only(pr, latest_commit, exc)

        @_retry_transient
        def _post() -> list[int]:
            return _create(*_prepare())

        def _post_once() -> list[int]:
            # Reads are retried; the create_review POST runs exactly once.
            return _create(*_retry_transient(_prepare)())

        try:
            return await asyncio.to_thread(_post_once if require_current_head else _post)
        except ProviderError:
            raise
        except Exception as e:
            raise ProviderError(f"Failed to post review: {e}") from e

    async def acknowledge_review(self, owner: str, repo: str, number: int, comment_id: int) -> None:
        gh = self._make_client(await self._resolve_token())

        def react() -> None:
            gh.get_repo(f"{owner}/{repo}").get_issue(number).get_comment(
                comment_id
            ).create_reaction("eyes")

        await asyncio.to_thread(react)

    async def post_comment(self, pr_info: PRInfo, body: str) -> None:
        token = await self._resolve_token()
        gh = self._make_client(token)

        @_retry_transient
        def _post_comment() -> None:
            gh_repo = gh.get_repo(f"{pr_info.owner}/{pr_info.repo}")
            issue = gh_repo.get_issue(pr_info.number)
            issue.create_comment(body)

        try:
            await asyncio.to_thread(_post_comment)
        except ProviderError:
            raise
        except Exception as e:
            raise ProviderError(f"Failed to post comment: {e}") from e

    async def post_commit_status(
        self,
        pr_info: PRInfo,
        sha: str,
        state: str,
        description: str,
        context: str,
        target_url: str = "",
    ) -> None:
        """Set one commit status on ``sha``. Needs ``Commit statuses: write``."""
        if state not in ("success", "failure", "error", "pending"):
            raise ProviderError(f"unknown commit status state {state!r}")
        token = await self._resolve_token()
        gh = self._make_client(token)

        @_retry_transient
        def _post_status() -> None:
            gh_repo = gh.get_repo(f"{pr_info.owner}/{pr_info.repo}")
            extra = {"target_url": target_url} if target_url else {}
            # GitHub rejects descriptions over 140 characters.
            gh_repo.get_commit(sha).create_status(
                state, description=description[:140], context=context, **extra
            )

        try:
            await asyncio.to_thread(_post_status)
        except ProviderError:
            raise
        except Exception as e:
            raise ProviderError(f"Failed to post commit status: {e}") from e

    async def find_review_with_marker(self, pr_info: PRInfo, marker: str) -> int | None:
        """Id of the newest bot-authored review whose body contains ``marker``.

        Used before resubmitting a review whose write failed: GitHub can
        create the review and still answer with a server error.
        """
        token = await self._resolve_token()
        gh = self._make_client(token)

        @_retry_transient
        def _find() -> int | None:
            gh_repo = gh.get_repo(f"{pr_info.owner}/{pr_info.repo}")
            pr = gh_repo.get_pull(pr_info.number)
            found: int | None = None
            for review in pr.get_reviews():
                user = getattr(review, "user", None)
                if getattr(user, "type", "") != "Bot":
                    continue
                if marker in (review.body or ""):
                    found = int(review.id)
            return found

        try:
            return await asyncio.to_thread(_find)
        except ProviderError:
            raise
        except Exception as e:
            raise ProviderError(f"Failed to list reviews: {e}") from e

    async def get_review_body(self, pr_info: PRInfo, review_id: int) -> str:
        """Body of one pull request review, as GitHub stores it."""
        token = await self._resolve_token()
        gh = self._make_client(token)

        @_retry_transient
        def _get() -> str:
            gh_repo = gh.get_repo(f"{pr_info.owner}/{pr_info.repo}")
            return str(gh_repo.get_pull(pr_info.number).get_review(review_id).body or "")

        try:
            return await asyncio.to_thread(_get)
        except ProviderError:
            raise
        except Exception as e:
            raise ProviderError(f"Failed to read review {review_id}: {e}") from e

    async def find_bot_comment(self, pr_info: PRInfo, marker: str) -> int | None:
        token = await self._resolve_token()
        gh = self._make_client(token)

        @_retry_transient
        def _find() -> int | None:
            gh_repo = gh.get_repo(f"{pr_info.owner}/{pr_info.repo}")
            issue = gh_repo.get_issue(pr_info.number)
            for comment in issue.get_comments():
                if marker in comment.body:
                    return comment.id
            return None

        try:
            return await asyncio.to_thread(_find)
        except ProviderError:
            raise
        except Exception as e:
            raise ProviderError(f"Failed to find bot comment: {e}") from e

    async def update_comment(self, pr_info: PRInfo, comment_id: int, body: str) -> None:
        token = await self._resolve_token()
        gh = self._make_client(token)

        @_retry_transient
        def _update() -> None:
            gh_repo = gh.get_repo(f"{pr_info.owner}/{pr_info.repo}")
            issue = gh_repo.get_issue(pr_info.number)
            comment = issue.get_comment(comment_id)
            comment.edit(body)

        try:
            await asyncio.to_thread(_update)
        except ProviderError:
            raise
        except Exception as e:
            raise ProviderError(f"Failed to update comment: {e}") from e

    async def update_review(self, pr_info: PRInfo, review_id: int, body: str) -> None:
        """Replace the body of one pull request review."""
        token = await self._resolve_token()
        gh = self._make_client(token)

        @_retry_transient
        def _update() -> None:
            gh_repo = gh.get_repo(f"{pr_info.owner}/{pr_info.repo}")
            gh_repo.get_pull(pr_info.number).get_review(review_id).edit(body)

        try:
            await asyncio.to_thread(_update)
        except ProviderError:
            raise
        except Exception as e:
            raise ProviderError(f"Failed to update review {review_id}: {e}") from e

    async def find_review_comment_id(
        self, pr_info: PRInfo, review_id: int, finding_key: str, head_sha: str
    ) -> int | None:
        """Find a unique inline finding in the review that posted it."""
        from mira.registry.required_decisions import posted_finding_refs

        gh = self._make_client(await self._resolve_token())
        ref = (finding_key, head_sha)

        @_retry_transient
        def _find() -> int | None:
            pr = gh.get_repo(f"{pr_info.owner}/{pr_info.repo}").get_pull(pr_info.number)
            found = None
            for comment in pr.get_single_review_comments(review_id):
                refs = posted_finding_refs(comment.body or "")
                if ref in refs:
                    if found is not None or refs != [ref]:
                        raise ProviderError(
                            f"Ambiguous finding {finding_key} in review {review_id}"
                        )
                    found = comment.id
            return found

        return await asyncio.to_thread(_find)

    async def update_review_comment(self, pr_info: PRInfo, comment_id: int, body: str) -> None:
        """Replace the text of one review (line) comment."""
        token = await self._resolve_token()
        gh = self._make_client(token)

        @_retry_transient
        def _update() -> None:
            gh_repo = gh.get_repo(f"{pr_info.owner}/{pr_info.repo}")
            pr = gh_repo.get_pull(pr_info.number)
            pr.get_review_comment(comment_id).edit(body)

        try:
            await asyncio.to_thread(_update)
        except ProviderError:
            raise
        except Exception as e:
            raise ProviderError(f"Failed to update review comment: {e}") from e

    async def reply_to_review_comment(self, pr_info: PRInfo, comment_id: int, body: str) -> None:
        """Post a reply to an existing review (line) comment, threading it.

        Issue (PR-level) comments use ``post_comment``. Review comments are
        line-anchored and threaded; replying needs the PR-comments-replies
        REST endpoint, not ``create_comment``.
        """

        token = await self._resolve_token()
        gh = self._make_client(token)

        @_retry_transient
        def _reply() -> None:
            gh_repo = gh.get_repo(f"{pr_info.owner}/{pr_info.repo}")
            pr = gh_repo.get_pull(pr_info.number)
            pr.create_review_comment_reply(comment_id, body)

        try:
            await asyncio.to_thread(_reply)
        except ProviderError:
            raise
        except Exception as e:
            raise ProviderError(f"Failed to reply to review comment: {e}") from e

    async def get_comment_body(self, pr_info: PRInfo, comment_id: int) -> str:
        """Fetch a review (line) comment's body by id. Best-effort."""

        token = await self._resolve_token()
        gh = self._make_client(token)

        def _fetch() -> str:
            gh_repo = gh.get_repo(f"{pr_info.owner}/{pr_info.repo}")
            pr = gh_repo.get_pull(pr_info.number)
            return (pr.get_review_comment(comment_id).body or "")[:1500]

        try:
            return await asyncio.to_thread(_fetch)
        except Exception:
            return ""

    async def get_own_review_comment_body(
        self, pr_info: PRInfo, comment_id: int, app_slug: str
    ) -> str:
        """Read the full comment only if this App posted it on this pull request."""
        token = await self._resolve_token()
        gh = self._make_client(token)

        def _fetch() -> str:
            gh_repo = gh.get_repo(f"{pr_info.owner}/{pr_info.repo}")
            pr = gh_repo.get_pull(pr_info.number)
            comment = pr.get_review_comment(comment_id)
            # GitHub's comment-by-id endpoint is scoped to the repository.
            if comment.pull_request_url != pr.url:
                return ""
            author = comment.user.login if comment.user else ""
            if author.casefold() != f"{app_slug}[bot]".casefold():
                return ""
            return comment.body or ""

        try:
            return await asyncio.to_thread(_fetch)
        except GithubException as exc:
            if exc.status == 404:
                return ""
            raise ProviderError(f"Failed to verify review comment: {exc}") from exc

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=2, max=30),
        retry=retry_if_exception_type((httpx.TransportError, ConnectionError, TimeoutError)),
        reraise=True,
    )
    async def _graphql_request(self, query: str, variables: dict[str, Any]) -> dict[str, Any]:
        """Execute a GraphQL request against the GitHub API."""
        async with httpx.AsyncClient() as client:
            resp = await client.post(
                _GRAPHQL_URL,
                json={"query": query, "variables": variables},
                headers={
                    "Authorization": f"bearer {await self._resolve_token()}",
                    "Content-Type": "application/json",
                },
            )
            resp.raise_for_status()
            data = resp.json()
            if "errors" in data:
                raise ProviderError(f"GraphQL errors: {data['errors']}")
            result: dict[str, Any] = data["data"]
            return result

    async def resolve_outdated_review_threads(self, pr_info: PRInfo) -> int:
        @_retry_transient
        async def _resolve() -> int:
            bot_login: str | None = None
            thread_ids: list[str] = []
            total_unresolved = 0
            cursor: str | None = None

            while True:
                variables: dict[str, Any] = {
                    "owner": pr_info.owner,
                    "repo": pr_info.repo,
                    "number": pr_info.number,
                    "cursor": cursor,
                }
                data = await self._graphql_request(_REVIEW_THREADS_QUERY, variables)

                if bot_login is None:
                    bot_login = data["viewer"]["login"]

                threads = data["repository"]["pullRequest"]["reviewThreads"]
                for node in threads["nodes"]:
                    if node["isResolved"]:
                        continue
                    comments = node["comments"]["nodes"]
                    if not comments:
                        continue
                    author = comments[0].get("author")
                    if author is None:
                        continue
                    if is_own_review(author["login"], bot_login):
                        total_unresolved += 1
                        if node["isOutdated"]:
                            thread_ids.append(node["id"])

                page_info = threads["pageInfo"]
                if not page_info["hasNextPage"]:
                    break
                cursor = page_info["endCursor"]

            logger.debug(
                "Brute-force resolver (viewer=%s): %d unresolved bot thread(s), "
                "%d outdated to resolve",
                bot_login,
                total_unresolved,
                len(thread_ids),
            )

            for thread_id in thread_ids:
                await self._graphql_request(_RESOLVE_THREAD_MUTATION, {"threadId": thread_id})

            return len(thread_ids)

        try:
            return await _resolve()
        except ProviderError:
            raise
        except Exception as e:
            raise ProviderError(f"Failed to resolve outdated review threads: {e}") from e

    async def get_unresolved_bot_threads(
        self, pr_info: PRInfo, bot_login: str | None = None
    ) -> list[UnresolvedThread]:
        """Fetch all unresolved review threads authored by the bot.

        If *bot_login* is ``None`` the authenticated user (viewer) is used,
        which is the reliable way to match the GitHub App's own comments.
        """
        threads: list[UnresolvedThread] = []
        viewer_login: str | None = None
        cursor: str | None = None

        while True:
            variables: dict[str, Any] = {
                "owner": pr_info.owner,
                "repo": pr_info.repo,
                "number": pr_info.number,
                "cursor": cursor,
            }
            try:
                data = await self._graphql_request(_REVIEW_THREADS_QUERY, variables)
            except ProviderError:
                raise
            except Exception as e:
                raise ProviderError(f"Failed to fetch review threads: {e}") from e

            if viewer_login is None:
                viewer_login = data["viewer"]["login"]

            effective_login = bot_login or viewer_login

            rt = data["repository"]["pullRequest"]["reviewThreads"]
            total_nodes = len(rt["nodes"])
            skipped_resolved = 0
            skipped_no_comments = 0
            skipped_author = 0

            for node in rt["nodes"]:
                if node["isResolved"]:
                    skipped_resolved += 1
                    continue
                comments = node["comments"]["nodes"]
                if not comments:
                    skipped_no_comments += 1
                    continue
                first = comments[0]
                author = (first.get("author") or {}).get("login", "")
                if not is_own_review(author, effective_login):
                    skipped_author += 1
                    logger.info(
                        "Skipping thread %s: author %r != %r",
                        node["id"],
                        author,
                        effective_login,
                    )
                    continue
                threads.append(
                    UnresolvedThread(
                        thread_id=node["id"],
                        path=first.get("path", ""),
                        line=first.get("line") or first.get("originalLine") or 0,
                        body=first.get("body", ""),
                        is_outdated=bool(node["isOutdated"]),
                    )
                )

            logger.info(
                "Page: %d nodes, %d resolved, %d no comments, %d wrong author, %d matched",
                total_nodes,
                skipped_resolved,
                skipped_no_comments,
                skipped_author,
                total_nodes - skipped_resolved - skipped_no_comments - skipped_author,
            )

            if rt["pageInfo"]["hasNextPage"]:
                cursor = rt["pageInfo"]["endCursor"]
            else:
                break

        logger.info(
            "get_unresolved_bot_threads (viewer=%s, match=%s): "
            "found %d thread(s) for PR %s (%d outdated)",
            viewer_login,
            effective_login,
            len(threads),
            pr_info.url,
            sum(1 for t in threads if t.is_outdated),
        )
        return threads

    async def get_pr_description(self, pr_info: PRInfo) -> str:
        token = await self._resolve_token()
        gh = self._make_client(token)

        @_retry_transient
        def _fetch() -> str:
            gh_repo = gh.get_repo(f"{pr_info.owner}/{pr_info.repo}")
            return gh_repo.get_pull(pr_info.number).body or ""

        try:
            return await asyncio.to_thread(_fetch)
        except ProviderError:
            raise
        except Exception as e:
            raise ProviderError(f"Failed to fetch PR description: {e}") from e

    async def update_pr_description(self, pr_info: PRInfo, body: str) -> None:
        token = await self._resolve_token()
        gh = self._make_client(token)

        @_retry_transient
        def _edit() -> None:
            gh_repo = gh.get_repo(f"{pr_info.owner}/{pr_info.repo}")
            gh_repo.get_pull(pr_info.number).edit(body=body)

        try:
            await asyncio.to_thread(_edit)
        except ProviderError:
            raise
        except Exception as e:
            raise ProviderError(f"Failed to update PR description: {e}") from e

    async def add_label(self, pr_info: PRInfo, label: str) -> None:
        token = await self._resolve_token()
        gh = self._make_client(token)

        @_retry_transient
        def _add() -> None:
            gh_repo = gh.get_repo(f"{pr_info.owner}/{pr_info.repo}")
            issue = gh_repo.get_issue(pr_info.number)
            issue.add_to_labels(label)

        try:
            await asyncio.to_thread(_add)
        except ProviderError:
            raise
        except Exception as e:
            raise ProviderError(f"Failed to add label: {e}") from e

    async def remove_label(self, pr_info: PRInfo, label: str) -> None:
        token = await self._resolve_token()
        gh = self._make_client(token)

        @_retry_transient
        def _remove() -> None:
            gh_repo = gh.get_repo(f"{pr_info.owner}/{pr_info.repo}")
            issue = gh_repo.get_issue(pr_info.number)
            try:
                issue.remove_from_labels(label)
            except GithubException as exc:
                if exc.status == 404:
                    return
                raise

        try:
            await asyncio.to_thread(_remove)
        except ProviderError:
            raise
        except Exception as e:
            raise ProviderError(f"Failed to remove label: {e}") from e

    async def get_repo_tree(self, pr_info: PRInfo, ref: str) -> list[str]:
        """List every blob (file) path in the repo at a given ref.

        Used by JIT cross-file context: we fetch the tree once, then
        check which import-resolution candidates actually exist before
        spending API calls fetching their contents. One API call → up to
        thousands of paths in response.
        """
        url = f"{_GITHUB_API_URL}/repos/{pr_info.owner}/{pr_info.repo}/git/trees/{ref}?recursive=1"
        token = await self._resolve_token()
        headers = {
            "Authorization": f"token {token}",
            "Accept": "application/vnd.github+json",
        }

        @_retry_transient
        async def _fetch() -> list[str]:
            async with httpx.AsyncClient() as client:
                resp = await client.get(url, headers=headers, follow_redirects=True)
                resp.raise_for_status()
                data = resp.json()
            return [item["path"] for item in data.get("tree", []) if item.get("type") == "blob"]

        try:
            return await _fetch()
        except Exception as exc:
            logger.debug("Failed to fetch repo tree: %s", exc)
            return []

    async def get_file_content(self, pr_info: PRInfo, path: str, ref: str) -> str:
        """Fetch file content at a specific ref via the REST API."""
        content = await self._read_content(pr_info, path, ref)
        assert content is not None
        return content

    async def get_default_branch_file(self, pr_info: PRInfo, path: str) -> str | None:
        return await self._read_content(pr_info, path, None)

    async def _read_content(self, pr_info: PRInfo, path: str, ref: str | None) -> str | None:
        url = f"{_GITHUB_API_URL}/repos/{pr_info.owner}/{pr_info.repo}/contents/{path}"
        token = await self._resolve_token()
        headers = {
            "Authorization": f"token {token}",
            "Accept": "application/vnd.github.v3+json",
        }

        @_retry_transient
        async def _fetch() -> str | None:
            async with httpx.AsyncClient() as client:
                resp = await client.get(
                    url,
                    headers=headers,
                    params=None if ref is None else {"ref": ref},
                    follow_redirects=True,
                )
                if ref is None and resp.status_code == 404:
                    return None
                resp.raise_for_status()
                data = resp.json()
                content = data.get("content", "")
                return base64.b64decode(content).decode("utf-8")

        try:
            return await _fetch()
        except ProviderError:
            raise
        except Exception as e:
            raise ProviderError(f"Failed to fetch file content: {e}") from e

    async def get_review_merge_base(self, pr_info: PRInfo, base: str) -> str:
        if base == pr_info.head_sha:
            return base
        token = await self._resolve_token()
        url = (
            f"{_GITHUB_API_URL}/repos/{pr_info.owner}/{pr_info.repo}"
            f"/compare/{base}...{pr_info.head_sha}"
        )
        async with httpx.AsyncClient() as client:
            response = await client.get(
                url,
                headers={
                    "Authorization": f"token {token}",
                    "Accept": "application/vnd.github+json",
                },
                params={"per_page": 1},
                follow_redirects=True,
            )
            response.raise_for_status()
            return response.json()["merge_base_commit"]["sha"]

    async def resolve_threads(self, pr_info: PRInfo, thread_ids: list[str]) -> int:
        """Resolve review threads by ID. Returns count of successfully resolved."""
        resolved = 0
        for tid in thread_ids:
            try:
                await self._graphql_request(_RESOLVE_THREAD_MUTATION, {"threadId": tid})
                resolved += 1
            except Exception as exc:
                logger.warning(
                    "Failed to resolve thread %s on PR %s: %s",
                    tid,
                    pr_info.url,
                    exc,
                )
        if resolved < len(thread_ids):
            logger.warning(
                "Resolved %d/%d threads on PR %s (%d failed)",
                resolved,
                len(thread_ids),
                pr_info.url,
                len(thread_ids) - resolved,
            )
        return resolved

    async def get_thread_id_for_comment(
        self,
        comment_node_id: str,
        pr_info: PRInfo,
    ) -> str | None:
        """Look up the review thread containing ``comment_node_id``.

        GitHub's GraphQL schema doesn't expose ``pullRequestReviewThread``
        directly on a ``PullRequestReviewComment``, so we paginate the PR's
        ``reviewThreads`` connection and match by comment node ID. Returns
        the thread's GraphQL ID (suitable for ``resolveReviewThread``), or
        ``None`` if no matching thread is found or it's already resolved.
        """
        cursor: str | None = None
        while True:
            try:
                data = await self._graphql_request(
                    _COMMENT_THREAD_QUERY,
                    {
                        "owner": pr_info.owner,
                        "repo": pr_info.repo,
                        "number": pr_info.number,
                        "cursor": cursor,
                    },
                )
            except Exception as exc:
                logger.warning(
                    "Failed to look up thread for comment %s: %s",
                    comment_node_id,
                    exc,
                )
                return None

            pr_data = (data.get("repository") or {}).get("pullRequest") or {}
            connection = pr_data.get("reviewThreads") or {
                "nodes": [],
                "pageInfo": {"hasNextPage": False},
            }
            for thread in connection.get("nodes") or []:
                comment_ids = {c["id"] for c in thread.get("comments", {}).get("nodes", [])}
                if comment_node_id in comment_ids:
                    if thread.get("isResolved"):
                        return None
                    thread_id: str = thread["id"]
                    return thread_id

            page = connection.get("pageInfo", {})
            if not page.get("hasNextPage"):
                return None
            cursor = page.get("endCursor")
            if cursor is None:
                logger.warning(
                    "hasNextPage=True but endCursor is None for comment %s; stopping pagination",
                    comment_node_id,
                )
                return None

    async def get_all_bot_threads(
        self, pr_info: PRInfo, bot_login: str | None = None
    ) -> list[BotThreadRecord]:
        """Fetch all bot-authored review threads on a PR (resolved and unresolved)."""
        threads: list[BotThreadRecord] = []
        viewer_login: str | None = None
        cursor: str | None = None

        while True:
            variables: dict[str, Any] = {
                "owner": pr_info.owner,
                "repo": pr_info.repo,
                "number": pr_info.number,
                "cursor": cursor,
            }
            try:
                data = await self._graphql_request(_REVIEW_THREADS_QUERY, variables)
            except ProviderError:
                raise
            except Exception as e:
                raise ProviderError(f"Failed to fetch review threads: {e}") from e

            if viewer_login is None:
                viewer_login = data["viewer"]["login"]

            effective_login = bot_login or viewer_login
            rt = data["repository"]["pullRequest"]["reviewThreads"]

            for node in rt["nodes"]:
                comments = node["comments"]["nodes"]
                if not comments:
                    continue
                first = comments[0]
                author = (first.get("author") or {}).get("login", "")
                if not is_own_review(author, effective_login):
                    continue
                threads.append(
                    BotThreadRecord(
                        thread_id=node["id"],
                        path=first.get("path", ""),
                        line=first.get("line") or first.get("originalLine") or 0,
                        body=first.get("body", ""),
                        is_resolved=bool(node["isResolved"]),
                        is_outdated=bool(node["isOutdated"]),
                    )
                )

            if rt["pageInfo"]["hasNextPage"]:
                cursor = rt["pageInfo"]["endCursor"]
            else:
                break

        logger.info(
            "get_all_bot_threads: %d thread(s) on PR %s (%d resolved)",
            len(threads),
            pr_info.url,
            sum(1 for t in threads if t.is_resolved),
        )
        return threads

    async def get_file_history(
        self,
        pr_info: PRInfo,
        paths: list[str],
        max_per_file: int = 5,
    ) -> dict[str, list[FileHistoryEntry]]:
        """Fetch recent commit history per file.

        Returns ``{path: [FileHistoryEntry, ...]}`` ordered most-recent first,
        capped at ``max_per_file`` per path. Used to give the review LLM
        context for "why does this code exist?" before it suggests deletion.

        Concurrency-bounded so a PR touching 50 files doesn't blow the rate
        limit; uses a small semaphore.
        """
        if not paths:
            return {}

        sem = asyncio.Semaphore(8)
        token = await self._resolve_token()
        headers = {
            "Authorization": f"token {token}",
            "Accept": "application/vnd.github.v3+json",
        }
        base = f"{_GITHUB_API_URL}/repos/{pr_info.owner}/{pr_info.repo}/commits"

        async def _fetch_one(
            client: httpx.AsyncClient, path: str
        ) -> tuple[str, list[FileHistoryEntry]]:
            async with sem:
                try:
                    resp = await client.get(
                        base,
                        headers=headers,
                        params={"path": path, "per_page": max_per_file},
                    )
                    if resp.status_code != 200:
                        return path, []
                    data = resp.json()
                except Exception as exc:
                    logger.debug("File history fetch failed for %s: %s", path, exc)
                    return path, []

            entries: list[FileHistoryEntry] = []
            for item in data[:max_per_file]:
                commit = item.get("commit") or {}
                author = commit.get("author") or {}
                message = (commit.get("message") or "").strip()
                short_message = message.split("\n\n", 1)[0][:300]
                entries.append(
                    FileHistoryEntry(
                        sha=str(item.get("sha", ""))[:8],
                        message=short_message,
                        author=str(author.get("name", "")),
                        date=str(author.get("date", "")),
                    )
                )
            return path, entries

        async with httpx.AsyncClient(timeout=30) as client:
            results = await asyncio.gather(
                *[_fetch_one(client, p) for p in paths],
                return_exceptions=False,
            )

        return {path: hist for path, hist in results if hist}

    async def get_review_comments(
        self, pr_info: PRInfo, bot_login: str
    ) -> list[HumanReviewComment]:
        """Fetch review comments with verified human acknowledgement evidence.

        This does not infer a code fix from outdated/resolved state or a merge.
        Code changes need separate verification; only explicit human replies or
        an identified human thread resolver are recorded here.
        """

        token = await self._resolve_token()
        gh = self._make_client(token)

        @_retry_transient
        def _fetch() -> list[tuple[HumanReviewComment, int | None, int | None]]:
            gh_repo = gh.get_repo(f"{pr_info.owner}/{pr_info.repo}")
            pr = gh_repo.get_pull(pr_info.number)
            results: list[tuple[HumanReviewComment, int | None, int | None]] = []
            for c in pr.get_review_comments():
                author = c.user.login if c.user else ""
                account_type = getattr(c.user, "type", "") if c.user else ""
                body = c.body or ""
                results.append(
                    (
                        HumanReviewComment(
                            path=c.path or "",
                            line=(c.line or c.original_line or 0),
                            body=body,
                            author=author,
                            account_type=account_type or "",
                            own_comment=is_own_review(author, bot_login),
                        ),
                        getattr(c, "id", None),
                        getattr(c, "in_reply_to_id", None),
                    )
                )
            return results

        try:
            raw_comments = await asyncio.to_thread(_fetch)
        except Exception as e:
            raise ProviderError(f"Failed to fetch human review comments: {e}") from e

        comments_by_id = {
            comment_id: comment for comment, comment_id, _ in raw_comments if comment_id
        }
        acted_ids: set[int] = set()
        for reply, _reply_id, parent_id in raw_comments:
            if (
                parent_id in comments_by_id
                and classify_review_comment(
                    comments_by_id[parent_id].author,
                    comments_by_id[parent_id].body,
                    account_type=comments_by_id[parent_id].account_type,
                    bot_login=bot_login,
                )
                == "bot_review"
                and classify_review_comment(
                    reply.author, reply.body, account_type=reply.account_type, bot_login=bot_login
                )
                == "human_review"
                and _is_clear_agreement_reply(reply.body)
            ):
                acted_ids.add(parent_id)

        # A failed GraphQL lookup is non-fatal and supplies no resolver evidence.
        try:
            acted_ids.update(await self._human_resolved_comment_ids(pr_info, bot_login))
        except Exception as exc:
            logger.warning(
                "Could not verify GitHub thread resolvers for PR %s: %s", pr_info.number, exc
            )

        return [
            HumanReviewComment(
                path=comment.path,
                line=comment.line,
                body=comment.body,
                author=comment.author,
                account_type=comment.account_type,
                own_comment=comment.own_comment,
                human_acted=comment_id in acted_ids,
            )
            for comment, comment_id, _ in raw_comments
        ]

    async def _human_resolved_comment_ids(self, pr_info: PRInfo, bot_login: str) -> set[int]:
        """Return comment ids only where GraphQL explicitly names a human resolver."""
        acted_ids: set[int] = set()
        cursor: str | None = None
        while True:
            data = await self._graphql_request(
                _ACTED_REVIEW_THREADS_QUERY,
                {
                    "owner": pr_info.owner,
                    "repo": pr_info.repo,
                    "number": pr_info.number,
                    "cursor": cursor,
                },
            )
            threads = data["repository"]["pullRequest"]["reviewThreads"]
            for thread in threads["nodes"]:
                resolver = thread.get("resolvedBy") or {}
                resolver_type = "Bot" if resolver.get("__typename") == "Bot" else ""
                if (
                    not thread.get("isResolved")
                    or not resolver.get("login")
                    or classify_review_comment(
                        resolver.get("login", ""),
                        "",
                        account_type=resolver_type,
                        bot_login=bot_login,
                    )
                    != "human_review"
                ):
                    continue
                acted_ids.update(
                    node["databaseId"]
                    for node in thread.get("comments", {}).get("nodes", [])
                    if node.get("databaseId") is not None
                )
            page_info = threads["pageInfo"]
            if not page_info.get("hasNextPage"):
                return acted_ids
            cursor = page_info.get("endCursor")

    async def get_human_review_comments(
        self, pr_info: PRInfo, bot_login: str
    ) -> list[HumanReviewComment]:
        return [
            comment
            for comment in await self.get_review_comments(pr_info, bot_login)
            if classify_review_comment(
                comment.author,
                comment.body,
                account_type=comment.account_type,
                bot_login=bot_login,
            )
            == "human_review"
        ]

    async def get_review_inline_comments(self, pr_info: PRInfo, review_id: int) -> list[str]:
        """Return the bodies of the inline comments that belong to one review
        (matched via ``pull_request_review_id``). Used to classify whether an
        approval was a substantive review or a rubber-stamp."""

        token = await self._resolve_token()
        gh = self._make_client(token)

        @_retry_transient
        def _fetch() -> list[str]:
            gh_repo = gh.get_repo(f"{pr_info.owner}/{pr_info.repo}")
            pr = gh_repo.get_pull(pr_info.number)
            return [
                c.body or ""
                for c in pr.get_review_comments()
                if getattr(c, "pull_request_review_id", None) == review_id
            ]

        try:
            return await asyncio.to_thread(_fetch)
        except Exception as e:
            raise ProviderError(f"Failed to fetch review inline comments: {e}") from e
