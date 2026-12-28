"""``POST /api/registry/observe-merge``: a CI job reports a merge, no webhook needed.

For deployments where GitHub cannot reach Kory Source, or where work reaches
the target branch by a direct push instead of a pull request. The caller
sends a registry JWT minted at ``POST /api/registry/token`` from an agent API
key. The token's ``repos`` claim (the key's allowlist) must include the
payload's ``repo``; a token without one, such as a human token, is refused.

The body::

    {"repo": "example/repository", "target_branch": "staging",
     "base_sha": "...", "head_sha": "...", "merge_sha": "...",
     "pr_number": 12, "commit_shas": ["..."], "session_ids": ["..."],
     "merged_at": "2026-01-15T10:00:00Z"}

``pr_number``, ``commit_shas``, ``session_ids`` and ``merged_at`` (ISO-8601,
UTC without an offset: when the merge happened) are optional. Without ``merged_at``
only the matched claims move: the ticket's other decisions cannot be dated
against the merge, so they do not follow it. Matching
claims move to ``merged``, or ``merged_with_conflict`` when a conflict is
still unresolved; a merge never resolves one. See ``docs/merge-reporting.md``.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from mira.registry import github_access
from mira.registry.agent_keys import repo_allowed
from mira.registry.auth import AuthError, ReceiveOnlyToken, verify_header

logger = logging.getLogger(__name__)

OBSERVE_MERGE_PATH = "/api/registry/observe-merge"
_REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_SHA = re.compile(r"^[0-9a-fA-F]{7,64}$")
_FULL_SHA = re.compile(r"^(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})$")
OBSERVE_DEPLOY_PATH = "/api/registry/observe-deploy"
MAX_DEPLOY_COMMITS = 1000
MAX_CLOCK_SKEW_SECONDS = 300

router = APIRouter()


def _error(status: int, message: str) -> JSONResponse:
    headers = {"WWW-Authenticate": 'Bearer realm="kory-source"'} if status == 401 else None
    return JSONResponse(status_code=status, content={"error": message}, headers=headers)


def _payload(body: Any) -> dict[str, Any] | str:
    """The validated payload, or the reason it is invalid."""
    if not isinstance(body, dict):
        return "the body must be a JSON object"
    repo = body.get("repo")
    if not isinstance(repo, str) or not _REPO.match(repo):
        return "repo must be owner/name"
    target = body.get("target_branch")
    if not isinstance(target, str) or not target.strip():
        return "target_branch is required"
    for key in ("base_sha", "head_sha", "merge_sha"):
        value = body.get(key)
        if not isinstance(value, str) or not _SHA.match(value):
            return f"{key} must be a commit SHA"
    pr_number = body.get("pr_number")
    if pr_number is not None and (
        isinstance(pr_number, bool) or not isinstance(pr_number, int) or pr_number < 1
    ):
        return "pr_number must be a positive integer"
    commit_shas = body.get("commit_shas") or []
    if not isinstance(commit_shas, list) or not all(
        isinstance(s, str) and _SHA.match(s) for s in commit_shas
    ):
        return "commit_shas must be a list of commit SHAs"
    session_ids = body.get("session_ids") or []
    if not isinstance(session_ids, list) or not all(
        isinstance(s, str) and s.strip() for s in session_ids
    ):
        return "session_ids must be a list of session ids"
    merged_at = body.get("merged_at")
    if merged_at is not None:
        from mira.registry.realization import merge_time

        if not isinstance(merged_at, str) or "T" not in merged_at:
            return "merged_at must be an ISO-8601 time"
        merged_at = merge_time(merged_at)
        if merged_at is None:
            return "merged_at must be an ISO-8601 time"
    return {
        "repo": repo,
        "target_branch": target.strip(),
        "base_sha": body["base_sha"].lower(),
        "head_sha": body["head_sha"].lower(),
        "merge_sha": body["merge_sha"].lower(),
        "pr_number": pr_number,
        "commit_shas": [s.lower() for s in commit_shas],
        "session_ids": [s.strip() for s in session_ids],
        "merged_at": merged_at,
    }


async def _report(request: Request, parse: Callable[[Any], dict | str], what: str):
    """``(payload, actor)`` of one signed, repository-scoped report, or the refusal."""
    from mira.review_api.tokens import transport_allowed

    if not transport_allowed(request):
        return _error(403, "Registry tokens require HTTPS")
    try:
        actor, claims = verify_header(request.headers.get("authorization", ""))
    except ReceiveOnlyToken as exc:
        return _error(403, str(exc))
    except AuthError as exc:
        return _error(401, str(exc))
    try:
        actor = await github_access.admit(actor, history=False)
    except github_access.GitHubAccessUnchecked as exc:
        return _error(503, str(exc))
    except github_access.GitHubAccessRefused as exc:
        return _error(403, str(exc))
    try:
        body = await request.json()
    except ValueError:
        return _error(400, "the body must be JSON")
    payload = parse(body)
    if isinstance(payload, str):
        return _error(400, payload)
    if "repos" not in claims:
        return _error(403, "This token is not scoped to any repository")
    if not repo_allowed(claims["repos"], payload["repo"]):
        return _error(403, f"This token may not report {what} for {payload['repo']}")
    return payload, actor


@router.post(OBSERVE_MERGE_PATH, tags=["registry"])
async def observe_merge(request: Request) -> JSONResponse:
    checked = await _report(request, _payload, "merges")
    if isinstance(checked, JSONResponse):
        return checked
    payload, actor = checked
    from mira.registry.realization import observe_merge as apply

    result = await asyncio.to_thread(apply, payload)
    logger.info("Merge reported by %s:%s for %s", actor.kind, actor.sub, payload["repo"])
    return JSONResponse(result)


def _deploy_payload(body: Any) -> dict[str, Any] | str:
    """The validated release report, or the reason it is invalid."""
    if not isinstance(body, dict):
        return "the body must be a JSON object"
    repo = body.get("repo")
    if not isinstance(repo, str) or not _REPO.fullmatch(repo):
        return "repo must be owner/name"
    shas = body.get("commit_shas")
    if (
        not isinstance(shas, list)
        or not 0 < len(shas) <= MAX_DEPLOY_COMMITS
        or not all(isinstance(s, str) and _FULL_SHA.fullmatch(s) for s in shas)
    ):
        return f"commit_shas must be a list of 1 to {MAX_DEPLOY_COMMITS} full commit SHAs"
    from mira.registry.realization import merge_time

    given = body.get("deployed_at")
    deployed_at = merge_time(given) if isinstance(given, str) and "T" in given else None
    if deployed_at is None:
        return "deployed_at must be an ISO-8601 time"
    # Stored once and never corrected; 0 would read as "not released".
    if not 0 < deployed_at <= time.time() + MAX_CLOCK_SKEW_SECONDS:
        return "deployed_at must be a time that has passed"
    return {"repo": repo, "commit_shas": shas, "deployed_at": deployed_at}


@router.post(OBSERVE_DEPLOY_PATH, tags=["registry"])
async def observe_deploy(request: Request) -> JSONResponse:
    """A release pipeline reports the commits now in production. See ``docs/roadmap.md``."""
    checked = await _report(request, _deploy_payload, "releases")
    if isinstance(checked, JSONResponse):
        return checked
    payload, actor = checked
    from mira.registry import get_registry, roadmap_signals

    def apply() -> dict[str, int]:
        registry = get_registry()
        return roadmap_signals.observe_deploy(
            registry.db,
            registry.clock(),
            payload["repo"],
            payload["commit_shas"],
            payload["deployed_at"],
        )

    result = await asyncio.to_thread(apply)
    logger.info("Release reported by %s:%s for %s", actor.kind, actor.sub, payload["repo"])
    return JSONResponse(result)
