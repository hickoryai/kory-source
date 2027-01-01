"""Read the exact Git objects needed for a scoped re-review."""

from __future__ import annotations

import asyncio
import difflib
import json
import logging
import re
from collections.abc import Collection
from threading import BoundedSemaphore

import httpx

logger = logging.getLogger(__name__)
_RECOVERY_SLOTS = BoundedSemaphore(2)
_TIMEOUT_SECONDS = 15
_MAX_REQUESTS = 64
_MAX_PATHS = 300
_MAX_DOWNLOAD_BYTES = 8 * 1024 * 1024
_MAX_TREE_BYTES = 1024 * 1024
_MAX_BLOB_BYTES = 128 * 1024
_MAX_BLOB_LINES = 2048
_MAX_PATCH_BYTES = 1024 * 1024
_SHA = re.compile(r"[0-9a-f]{40}")
_FILE_MODES = {"100644", "100755"}


class GitDeltaError(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class _GitObjects:
    def __init__(
        self, client: httpx.AsyncClient, repo_url: str, token: str, paths: Collection[str]
    ) -> None:
        self.client = client
        self.repo_url = repo_url
        self.token = token
        self.downloaded = 0
        self.requests = 0
        self.names = {part for path in paths for part in path.split("/")}
        self.trees: dict[str, dict[str, tuple[str, str]]] = {}

    async def read(self, endpoint: str, accept: str, limit: int) -> bytearray:
        if self.requests >= _MAX_REQUESTS:
            raise GitDeltaError("git_object_request_limit")
        self.requests += 1
        headers = {
            "Authorization": f"token {self.token}",
            "Accept": accept,
            "Accept-Encoding": "identity",
        }
        data = bytearray()
        async with self.client.stream(
            "GET", f"{self.repo_url}/git/{endpoint}", headers=headers, follow_redirects=False
        ) as response:
            if response.status_code != 200:
                raise GitDeltaError(f"git_object_http_{response.status_code}")
            if response.headers.get("content-encoding", "identity") != "identity":
                raise GitDeltaError("git_object_encoding")
            async for chunk in response.aiter_bytes(chunk_size=65536):
                self.downloaded += len(chunk)
                if len(data) + len(chunk) > limit or self.downloaded > _MAX_DOWNLOAD_BYTES:
                    raise GitDeltaError("git_object_size_limit")
                data.extend(chunk)
        return data

    async def tree(self, sha: str) -> dict[str, tuple[str, str]]:
        if sha in self.trees:
            return self.trees[sha]
        if not _SHA.fullmatch(sha):
            raise GitDeltaError("git_invalid_commit")
        data = json.loads(
            await self.read(f"trees/{sha}", "application/vnd.github+json", _MAX_TREE_BYTES)
        )
        if data.get("truncated"):
            raise GitDeltaError("git_tree_truncated")
        tree = data["tree"]
        if not isinstance(tree, list):
            raise GitDeltaError("git_object_unreadable")
        entries = {
            entry["path"]: (entry["mode"], entry["sha"])
            for entry in tree
            if entry["path"] in self.names
        }
        self.trees[sha] = entries
        return entries

    async def find(self, root: str, path: str) -> tuple[str, str] | None:
        parts = path.split("/")
        for part in parts[:-1]:
            entry = (await self.tree(root)).get(part)
            if entry is None or entry[0] != "040000":
                return None
            root = entry[1]
        return (await self.tree(root)).get(parts[-1])

    async def blob(self, entry: tuple[str, str] | None) -> list[str]:
        if entry is None:
            return []
        mode, sha = entry
        if mode not in _FILE_MODES or not _SHA.fullmatch(sha):
            raise GitDeltaError("git_blob_unsupported")
        data = await self.read(f"blobs/{sha}", "application/vnd.github.raw+json", _MAX_BLOB_BYTES)
        if b"\0" in data or data.count(b"\n") > _MAX_BLOB_LINES:
            raise GitDeltaError("git_blob_unsupported")
        lines = data.decode("utf-8").split("\n")
        return [line + "\n" for line in lines[:-1]] + ([lines[-1]] if lines[-1] else [])


async def exact_diff(
    client: httpx.AsyncClient,
    repo_url: str,
    token: str,
    before: str,
    after: str,
    paths: Collection[str],
) -> tuple[str, list[str]]:
    """Compare in-scope paths by object ID and read content only when it changed."""
    if len(paths) > _MAX_PATHS:
        raise GitDeltaError("git_path_limit")
    if not _RECOVERY_SLOTS.acquire(blocking=False):
        raise GitDeltaError("git_recovery_busy")
    objects = _GitObjects(client, repo_url, token, paths)
    try:
        async with asyncio.timeout(_TIMEOUT_SECONDS):
            return await _scoped_diff(objects, before, after, paths)
    except (httpx.HTTPError, TimeoutError) as exc:
        raise GitDeltaError(
            "git_compare_timeout"
            if isinstance(exc, (TimeoutError, httpx.TimeoutException))
            else "git_object_unavailable"
        ) from exc
    except (ValueError, AttributeError, KeyError, TypeError) as exc:
        raise GitDeltaError("git_object_unreadable") from exc
    finally:
        logger.info(
            "review Git delta requests=%d downloaded_bytes=%d", objects.requests, objects.downloaded
        )
        _RECOVERY_SLOTS.release()


async def _scoped_diff(
    objects: _GitObjects, before: str, after: str, paths: Collection[str]
) -> tuple[str, list[str]]:
    patches: list[str] = []
    changed: list[str] = []
    patch_bytes = 0
    for path in sorted(set(paths)):
        if re.search(r'["\\\x00-\x1f]', path) or " b/" in path:
            raise GitDeltaError("git_patch_unreadable")
        old = await objects.find(before, path)
        new = await objects.find(after, path)
        if old == new:
            continue
        if any(entry and entry[0] not in _FILE_MODES for entry in (old, new)):
            raise GitDeltaError("git_blob_unsupported")
        patch = f"diff --git a/{path} b/{path}\n"
        if old is None:
            assert new is not None
            patch += f"new file mode {new[0]}\n"
        elif new is None:
            patch += f"deleted file mode {old[0]}\n"
        elif old[0] != new[0]:
            patch += f"old mode {old[0]}\nnew mode {new[0]}\n"
        if old is None or new is None or old[1] != new[1]:
            old_lines = await objects.blob(old)
            new_lines = await objects.blob(new)
            for line in difflib.unified_diff(
                old_lines,
                new_lines,
                f"a/{path}" if old else "/dev/null",
                f"b/{path}" if new else "/dev/null",
            ):
                patch += line if line.endswith("\n") else line + "\n\\ No newline at end of file\n"
        patch_bytes += len(patch.encode("utf-8"))
        if patch_bytes > _MAX_PATCH_BYTES:
            raise GitDeltaError("git_patch_too_large")
        patches.append(patch)
        changed.append(path)
    return "".join(patches), changed
