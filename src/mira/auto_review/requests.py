"""Explicit review requests from authenticated MCP and GitHub callers."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
import uuid
from collections.abc import Awaitable, Callable
from contextlib import nullcontext
from typing import Any

from mira.auto_review import runner
from mira.auto_review.config import PAUSE_SETTING, PRIMARY_REVIEW, flag_on
from mira.core.repository_control import RepositoryKey, repository_work_allowed

logger = logging.getLogger(__name__)


class RequestError(ValueError):
    """Safe to show to the requesting user."""


async def request_review(
    repository: str,
    number: int,
    *,
    delivery: str,
    expected_head_sha: str = "",
    installation_id: int | None = None,
) -> dict[str, Any]:
    """Resolve installation and live head before admitting either trigger."""
    executor = runner._executor
    if executor is None or not flag_on():
        raise RequestError("The review executor is unavailable.")
    db = executor.store._db
    owner, repo = repository.split("/")
    key = RepositoryKey("github", owner, repo)
    started = time.time()

    def check_access() -> int:
        with db._sqlite_lock if db._backend == "sqlite" else nullcontext():
            if db.get_setting(PAUSE_SETTING) == "1" or not repository_work_allowed(
                key, started_at=started, controls=db
            ):
                raise RequestError("Reviews are paused or disabled for this repository.")
            record = db.get_repo(owner, repo, platform="github")
        if not record or not record.installation_id:
            raise RequestError("The GitHub App is not installed on this repository.")
        return record.installation_id

    try:
        install = await asyncio.to_thread(check_access)
        if installation_id is not None and installation_id != install:
            raise RequestError("The GitHub App installation changed.")
        reader = await executor.reader_factory(owner, repo, install)
        pull = await reader.get_pull(number)
        if pull.state != "open" or not pull.head_sha or not pull.base_sha or pull.number != number:
            raise RequestError("An open pull request with a current head is required.")
        if expected_head_sha and expected_head_sha != pull.head_sha:
            raise RequestError("The pull request head changed.")
        if await asyncio.to_thread(check_access) != install:
            raise RequestError("The GitHub App installation changed.")
        # The executor's primary review includes repository rules and recovery.
        # A caller never chooses the review role.
        row, created = await asyncio.to_thread(
            executor.store.request_review,
            owner=owner,
            repo=repo,
            pr_number=number,
            head_sha=pull.head_sha,
            base_sha=pull.base_sha,
            title=pull.title,
            installation_id=install,
            delivery_key=hashlib.sha256(
                json.dumps([repository, number, delivery]).encode()
            ).hexdigest(),
            role=PRIMARY_REVIEW[0],
            skill=PRIMARY_REVIEW[1],
        )
    except RequestError:
        raise
    except Exception as exc:
        logger.exception("Could not request review of %s#%s", repository, number)
        raise RequestError("Could not request the review. Please try again.") from exc
    if created:
        executor.wake()
    return {"request_id": row.id, "status": row.state, "head_sha": row.head_sha, "created": created}


async def from_mcp(args: dict, access: Any) -> dict:
    from mira.registry.access import AccessDenied, current_policy

    repo = args.get("repo")
    number = args.get("pr_number")
    expected = args.get("expected_head_sha", "")
    token = args.get("idempotency_key", uuid.uuid4().hex)
    if (
        not isinstance(repo, str)
        or not re.fullmatch(r"[\w.-]+/[\w.-]+", repo)
        or type(number) is not int
        or number < 1
    ):
        raise RequestError("Expected owner/name and a positive pull request number.")
    if not isinstance(token, str) or not 1 <= len(token) <= 200 or not isinstance(expected, str):
        raise RequestError("Invalid request key or head SHA.")
    policy = current_policy()
    if not policy or not access.can_read(policy.corpus_id) or not policy.admits_repository(repo):
        raise AccessDenied()
    return await request_review(
        repo,
        number,
        delivery=json.dumps(["mcp", access.principal, token]),
        expected_head_sha=expected,
    )


MAX_STATUS_PULL_REQUESTS = 100


async def status_from_mcp(
    args: dict, access: Any, *, machine_account: Callable[[], Awaitable[bool]] | None = None
) -> dict:
    """Where the review of each pull request stands. Reads stored records only.

    A corpus reader may ask. So may a recovered shared machine's own account, as
    ``machine_account`` answers for this one call; it gets no corpus access.
    """
    from mira.registry.access import AccessDenied, current_policy

    repo = args.get("repo")
    numbers = args.get("pr_numbers")
    if not isinstance(repo, str) or not re.fullmatch(r"[\w.-]+/[\w.-]+", repo):
        raise RequestError("Expected owner/name.")
    if (
        not isinstance(numbers, list)
        or not 1 <= len(numbers) <= MAX_STATUS_PULL_REQUESTS
        or any(type(number) is not int or not 1 <= number < 2**31 for number in numbers)
    ):
        raise RequestError(
            f"Expected 1 to {MAX_STATUS_PULL_REQUESTS} positive pull request numbers."
        )
    policy = current_policy()
    if not policy or not policy.admits_repository(repo):
        raise AccessDenied()
    if not access.can_read(policy.corpus_id) and not (machine_account and await machine_account()):
        raise AccessDenied()
    # The policy matches names without case. Reviews are stored under its spelling.
    name = next((n for _, n in policy.repositories if n.lower() == repo.lower()), repo)

    def read() -> list[dict[str, Any]]:
        from mira.auto_review.status import review_statuses
        from mira.registry.required_decisions import disposition_store

        store = disposition_store()
        if store is None:
            raise RequestError("Review status is unavailable.")
        owner, slug = name.split("/")
        return [s.as_dict() for s in review_statuses(store, owner, slug, numbers).values()]

    try:
        return {"repo": name, "pull_requests": await asyncio.to_thread(read)}
    except RequestError:
        raise
    except Exception as exc:
        logger.exception("Could not read review status of %s", name)
        raise RequestError("Review status is unavailable. Please try again.") from exc
