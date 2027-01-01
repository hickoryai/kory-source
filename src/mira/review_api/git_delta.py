"""Read the exact Git objects needed for a scoped re-review."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import tempfile
from collections.abc import Collection
from contextlib import suppress
from pathlib import Path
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

    async def blob(self, entry: tuple[str, str] | None) -> bytes:
        if entry is None:
            return b""
        mode, sha = entry
        if mode not in _FILE_MODES or not _SHA.fullmatch(sha):
            raise GitDeltaError("git_blob_unsupported")
        data = await self.read(f"blobs/{sha}", "application/vnd.github.raw+json", _MAX_BLOB_BYTES)
        if b"\0" in data or data.count(b"\n") > _MAX_BLOB_LINES:
            raise GitDeltaError("git_blob_unsupported")
        return bytes(data)


async def exact_diff(
    client: httpx.AsyncClient,
    repo_url: str,
    token: str,
    before: str,
    after: str,
    paths: Collection[str],
    *,
    previous_paths: Collection[str] = (),
) -> tuple[str, list[str]]:
    """Compare in-scope paths by object ID and read content only when it changed."""
    scope = set(paths) | set(previous_paths)
    if len(scope) > _MAX_PATHS:
        raise GitDeltaError("git_path_limit")
    if not _RECOVERY_SLOTS.acquire(blocking=False):
        raise GitDeltaError("git_recovery_busy")
    objects = _GitObjects(client, repo_url, token, scope)
    try:
        async with asyncio.timeout(_TIMEOUT_SECONDS):
            entries = await _changed_entries(objects, before, after, scope)
            return await _scoped_diff(objects, entries, set(paths), set(previous_paths))
    except (httpx.HTTPError, TimeoutError) as exc:
        raise GitDeltaError(
            "git_compare_timeout"
            if isinstance(exc, (TimeoutError, httpx.TimeoutException))
            else "git_object_unavailable"
        ) from exc
    except (ValueError, AttributeError, KeyError, TypeError) as exc:
        raise GitDeltaError("git_object_unreadable") from exc
    except OSError as exc:
        raise GitDeltaError("git_patch_workspace_failed") from exc
    finally:
        logger.info(
            "review Git delta requests=%d downloaded_bytes=%d", objects.requests, objects.downloaded
        )
        _RECOVERY_SLOTS.release()


_Entry = tuple[str, str] | None


async def _changed_entries(
    objects: _GitObjects, before: str, after: str, paths: set[str]
) -> dict[str, tuple[_Entry, _Entry]]:
    entries = {}
    for path in sorted(paths):
        if re.search(r'["\\\x00-\x1f]', path) or " b/" in path:
            raise GitDeltaError("git_patch_unreadable")
        old = await objects.find(before, path)
        new = await objects.find(after, path)
        if old != new:
            entries[path] = (old, new)
    return entries


def _rename_sources(
    entries: dict[str, tuple[_Entry, _Entry]], paths: set[str], previous_paths: set[str]
) -> dict[str, str]:
    deleted: dict[tuple[str, str], list[str]] = {}
    added: dict[tuple[str, str], list[str]] = {}
    for path, (old, new) in entries.items():
        if path in previous_paths and old is not None and new is None:
            deleted.setdefault(old, []).append(path)
        if path in paths and old is None and new is not None:
            added.setdefault(new, []).append(path)
    renames = {
        targets[0]: deleted[entry][0]
        for entry, targets in added.items()
        if len(targets) == len(deleted.get(entry, [])) == 1
    }
    if len(renames) < min(sum(map(len, deleted.values())), sum(map(len, added.values()))):
        raise GitDeltaError("git_rename_unresolved")
    return renames


async def _scoped_diff(
    objects: _GitObjects,
    entries: dict[str, tuple[_Entry, _Entry]],
    paths: set[str],
    previous_paths: set[str],
) -> tuple[str, list[str]]:
    renames = _rename_sources(entries, paths, previous_paths)
    patches: list[str] = []
    changed: list[str] = []
    patch_bytes = 0
    for path, (old, new) in entries.items():
        if path not in paths or path in renames.values():
            continue
        if any(entry and entry[0] not in _FILE_MODES for entry in (old, new)):
            raise GitDeltaError("git_blob_unsupported")
        if source := renames.get(path):
            patch = (
                f"diff --git a/{source} b/{path}\nsimilarity index 100%\n"
                f"rename from {source}\nrename to {path}\n"
            )
        else:
            patch = await _file_patch(objects, path, old, new)
        patch_bytes += len(patch.encode("utf-8"))
        if patch_bytes > _MAX_PATCH_BYTES:
            raise GitDeltaError("git_patch_too_large")
        patches.append(patch)
        changed.append(path)
    return "".join(patches), changed


async def _file_patch(objects: _GitObjects, path: str, old: _Entry, new: _Entry) -> str:
    patch = f"diff --git a/{path} b/{path}\n"
    if old is None:
        assert new is not None
        patch += f"new file mode {new[0]}\n"
    elif new is None:
        patch += f"deleted file mode {old[0]}\n"
    elif old[0] != new[0]:
        patch += f"old mode {old[0]}\nnew mode {new[0]}\n"
    if old is None or new is None or old[1] != new[1]:
        hunks = await _git_hunks(await objects.blob(old), await objects.blob(new))
        if hunks:
            old_path = f"a/{path}" if old else "/dev/null"
            new_path = f"b/{path}" if new else "/dev/null"
            patch += f"--- {old_path}\n+++ {new_path}\n{hunks}"
    return patch


async def _git_hunks(old: bytes, new: bytes) -> str:
    """Use Git's minimal diff on two bounded blobs, with no repository or filters."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_ATTR_NOSYSTEM="1")
    with tempfile.TemporaryDirectory() as workspace:
        (Path(workspace) / "old").write_bytes(old)
        (Path(workspace) / "new").write_bytes(new)
        process = await asyncio.create_subprocess_exec(
            "git",
            "diff",
            "--no-index",
            "--minimal",
            "--text",
            "--no-ext-diff",
            "--no-textconv",
            "--no-color",
            "--",
            "old",
            "new",
            cwd=workspace,
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            output, _ = await process.communicate()
        finally:
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    process.kill()
                await process.communicate()
    if process.returncode not in (0, 1):
        raise GitDeltaError("git_patch_failed")
    _, separator, hunks = output.partition(b"\n@@ ")
    if process.returncode == 1 and not separator:
        raise GitDeltaError("git_patch_unreadable")
    return (separator[1:] + hunks).decode("utf-8")
