"""Read a repository's default branch through the GitHub REST API.

Each read uses an installation token for one repository with ``contents: read``.
"""

from __future__ import annotations

import os
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol
from urllib.parse import quote

TOKEN_SECONDS = 50 * 60


@dataclass(frozen=True)
class TreeEntry:
    sha: str
    mode: str = "100644"


class GitReadError(RuntimeError):
    """The default branch could not be read completely."""


class Reader(Protocol):
    def open_head(self, repo: str) -> str | None: ...
    def head(self, repo: str) -> str: ...
    def tree(self, repo: str, commit: str) -> dict[str, TreeEntry]: ...
    def blob(self, repo: str, sha: str) -> str: ...


class GitHubReader:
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
            # The type only: this is the credential path, and the error is stored
            # with the job.
            raise GitReadError(f"no read token for {repo} ({type(exc).__name__})") from None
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
            raise GitReadError(f"GitHub read failed ({type(exc).__name__})") from None
        if resp.status_code != 200:
            raise GitReadError(f"GitHub returned HTTP {resp.status_code}")
        return resp

    def _json(self, repo: str, path: str) -> dict[str, Any]:
        try:
            data = self._get(repo, path, "application/vnd.github+json").json()
        except ValueError:
            data = None
        if not isinstance(data, dict):
            raise GitReadError("GitHub returned a malformed answer")
        return data

    def head(self, repo: str) -> str:
        return self._head(repo, self._json(repo, ""))

    def open_head(self, repo: str) -> str | None:
        """The head commit, or None for an archived repository, whose branch is not read."""
        meta = self._json(repo, "")
        archived = meta.get("archived")
        if not isinstance(archived, bool):
            raise GitReadError("GitHub did not say whether the repository is archived")
        return None if archived else self._head(repo, meta)

    def _head(self, repo: str, meta: dict[str, Any]) -> str:
        branch = str(meta.get("default_branch") or "")
        if not branch:
            raise GitReadError("repository has no default branch")
        sha = self._get(
            repo, f"/commits/{quote(branch, safe='')}", "application/vnd.github.sha"
        ).text.strip()
        if not re.fullmatch(r"[0-9a-f]{40,64}", sha):
            raise GitReadError("GitHub returned no head commit")
        return sha

    def tree(self, repo: str, commit: str) -> dict[str, TreeEntry]:
        data = self._json(repo, f"/git/trees/{commit}?recursive=1")
        if data.get("truncated") or not isinstance(data.get("tree"), list):
            raise GitReadError("GitHub returned a truncated tree")
        try:
            return {
                e["path"]: TreeEntry(str(e["sha"]), str(e.get("mode") or "100644"))
                for e in data["tree"]
                if e.get("type") == "blob"
            }
        except (AttributeError, KeyError, TypeError):
            raise GitReadError("GitHub returned a malformed tree") from None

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


_DEFAULT_READER: GitHubReader | None = None


def default_reader() -> GitHubReader:
    global _DEFAULT_READER
    if _DEFAULT_READER is None:
        _DEFAULT_READER = GitHubReader()
    return _DEFAULT_READER
