"""Read an exact tree-to-tree patch when GitHub's compare is insufficient."""

from __future__ import annotations

import base64
import os
import re
import subprocess
import tempfile
import time
from urllib.parse import urlsplit

_GIT_TIMEOUT_SECONDS = 30
_MAX_PATCH_BYTES = 8 * 1024 * 1024


class GitDeltaError(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def repository_url(api_url: str, owner: str, repo: str) -> str:
    """Derive the Git origin from the trusted REST configuration, never PR metadata."""
    api = urlsplit(api_url)
    if api.scheme != "https" or not api.hostname or api.username is not None:
        raise GitDeltaError("git_origin_unsupported")
    if not re.fullmatch(r"[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+", f"{owner}/{repo}"):
        raise GitDeltaError("git_origin_unsupported")
    if api.netloc == "api.github.com" and not api.path:
        host = "github.com"
    elif api.path == "/api/v3":
        host = api.netloc
    else:
        raise GitDeltaError("git_origin_unsupported")
    return f"https://{host}/{owner}/{repo}.git"


def exact_diff(remote: str, token: str, before: str, after: str) -> str:
    """Fetch just the two frozen snapshots into a temporary bare repository."""
    if not all(re.fullmatch(r"[0-9a-f]{40}", sha) for sha in (before, after)):
        raise GitDeltaError("git_invalid_commit")
    deadline = time.monotonic() + _GIT_TIMEOUT_SECONDS
    # Isolate Git from the service checkout and machine-level Git configuration.
    # The credential is scoped to this origin and passed only in the child's environment.
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    credentials = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    env.update(
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_COUNT="1",
        GIT_CONFIG_KEY_0=f"http.{remote}.extraHeader",
        GIT_CONFIG_VALUE_0=f"Authorization: Basic {credentials}",
        GIT_TERMINAL_PROMPT="0",
    )
    with tempfile.TemporaryDirectory() as checkout, tempfile.TemporaryFile() as patch:
        commands = (
            ("git_init_failed", ("init", "--bare", "--quiet")),
            (
                "git_fetch_failed",
                (
                    "-c",
                    "http.followRedirects=false",
                    "fetch",
                    "--quiet",
                    "--no-tags",
                    "--depth=1",
                    "--no-write-fetch-head",
                    remote,
                    before,
                    after,
                ),
            ),
            (
                "git_diff_failed",
                (
                    "-c",
                    "core.quotePath=false",
                    "diff",
                    "--no-ext-diff",
                    "--no-textconv",
                    "--src-prefix=a/",
                    "--dst-prefix=b/",
                    "--no-color",
                    "--find-renames",
                    before,
                    after,
                    "--",
                ),
            ),
        )
        for reason, command in commands:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise GitDeltaError("git_compare_timeout")
            try:
                result = subprocess.run(
                    ["git", *command],
                    cwd=checkout,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=patch if reason == "git_diff_failed" else subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=remaining,
                    check=False,
                )
            except subprocess.TimeoutExpired:
                raise GitDeltaError("git_compare_timeout") from None
            except OSError:
                raise GitDeltaError(reason) from None
            if result.returncode:
                raise GitDeltaError(reason)
        patch.seek(0)
        data = patch.read(_MAX_PATCH_BYTES + 1)
    if len(data) > _MAX_PATCH_BYTES:
        raise GitDeltaError("git_patch_too_large")
    try:
        diff = data.decode("utf-8")
    except UnicodeDecodeError:
        raise GitDeltaError("git_patch_unreadable") from None
    # The review's path filter expects unquoted Git paths. Preserve full
    # coverage if Git had to escape a special character in a path.
    if re.search(r'(?m)^diff --git (?:".*|.* "b/)', diff):
        raise GitDeltaError("git_patch_unreadable")
    return diff
