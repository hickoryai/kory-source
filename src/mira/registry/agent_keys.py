"""Agent API keys that can be exchanged for a short-lived registry JWT.

The deployment holds only SHA-256 digests, in the JSON file named by
``REGISTRY_AGENT_API_KEYS_FILE``::

    [{"sha256": "<hex digest of the raw key>", "sub": "example-agent",
      "kind": "agent", "repos": ["example/repository", "example/*"],
      "owner": "person@example.com", "client": "Example CLI"}]

Every entry must be ``kind: agent``; this file can never yield a human token.
``repos`` becomes the ``repos`` claim of the minted token. The optional
``owner`` (the person whose agent holds the key) and ``client`` (where it runs)
become the claims of the same name, and every record the agent writes keeps them.
``POST /api/registry/observe-merge`` enforces it; ``/mcp`` does not. The file is
re-read on every request so key rotation needs no restart.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
from dataclasses import dataclass

logger = logging.getLogger(__name__)

KEYS_FILE_ENV = "REGISTRY_AGENT_API_KEYS_FILE"
_DIGEST = re.compile(r"^[0-9a-f]{64}$")


@dataclass(frozen=True)
class AgentKey:
    sub: str
    repos: tuple[str, ...]
    owner: str = ""
    client: str = ""


@dataclass(frozen=True)
class _Entry:
    digest: str
    key: AgentKey


def configured() -> bool:
    return bool(os.environ.get(KEYS_FILE_ENV, "").strip())


def load_entries() -> list[_Entry]:
    """Parse the keys file. Malformed and non-agent entries are skipped and logged."""
    path = os.environ.get(KEYS_FILE_ENV, "").strip()
    if not path:
        return []
    try:
        with open(path, encoding="utf-8") as f:
            raw = f.read()
    except OSError as exc:
        logger.warning("registry agent key file unreadable: %s", type(exc).__name__)
        return []
    try:
        data = json.loads(raw) if raw.strip() else []
    except json.JSONDecodeError:
        logger.warning("registry agent key file is not valid JSON")
        return []
    if not isinstance(data, list):
        logger.warning("registry agent key file must be a JSON list")
        return []
    entries: list[_Entry] = []
    for index, item in enumerate(data):
        if not isinstance(item, dict):
            logger.warning("registry agent key entry %d skipped: not an object", index)
            continue
        sub = str(item.get("sub") or "").strip()
        digest = str(item.get("sha256") or "").strip().lower()
        repos = item.get("repos", [])
        facts = [item.get("owner", ""), item.get("client", "")]
        if item.get("kind") != "agent":
            logger.warning("registry agent key entry %r skipped: kind must be agent", sub or index)
            continue
        if (
            not sub
            or not _DIGEST.match(digest)
            or not isinstance(repos, list)
            or not all(isinstance(r, str) and "/" in r for r in repos)
            or not all(isinstance(f, str) and len(f.strip()) <= 200 for f in facts)
        ):
            logger.warning("registry agent key entry %r skipped: invalid fields", sub or index)
            continue
        owner, client = (f.strip() for f in facts)
        entries.append(_Entry(digest, AgentKey(sub, tuple(repos), owner, client)))
    return entries


def repo_allowed(patterns: object, repo: str) -> bool:
    """Whether ``repo`` (``owner/name``) is in an allowlist of ``owner/name`` or ``owner/*``.

    Case-insensitive. Anything but a list of strings allows nothing.
    """
    if not isinstance(patterns, list | tuple) or "/" not in repo:
        return False
    owner, _, name = repo.lower().partition("/")
    if not owner or not name or "/" in name:
        return False
    for pattern in patterns:
        if not isinstance(pattern, str):
            continue
        p_owner, _, p_name = pattern.strip().lower().partition("/")
        if p_owner == owner and p_name in (name, "*"):
            return True
    return False


def authenticate(api_key: str) -> AgentKey | None:
    """The agent for a raw API key, or ``None``."""
    if not api_key:
        return None
    digest = hashlib.sha256(api_key.encode("utf-8")).hexdigest()
    match: AgentKey | None = None
    for entry in load_entries():
        # Compare every entry so timing does not reveal which one matched.
        if hmac.compare_digest(entry.digest, digest) and match is None:
            match = entry.key
    return match
