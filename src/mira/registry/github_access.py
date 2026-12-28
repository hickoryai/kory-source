"""Registry access that follows live GitHub write permission.

The gateway signs the caller's GitHub account into its RS256 token
(``github_id``, ``github_login``) and may mark a caller who has no other grant
(``github_access_required``). ``admit`` runs once per call or stream, before
any other work:

- a marked caller is refused unless that account can write to the policy's
  ``github_write_access_repository``;
- any other caller keeps every tool, and also reads the corpus when the
  account can write.

An answer, yes or no, is served from memory for ``FRESH_SECONDS``. When GitHub
cannot answer, the last answer holds until it is ``STALE_SECONDS`` old. An
error is never read as write access.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from contextlib import nullcontext
from dataclasses import dataclass, replace
from functools import partial
from typing import Any

from mira.registry.access import context_for_actor, current_policy
from mira.registry.model import Actor, Forbidden, GitHubCaller

logger = logging.getLogger(__name__)

FRESH_SECONDS = 10 * 60
STALE_SECONDS = 60 * 60
# After a failed lookup, calls for that account do not ask GitHub again this soon.
RETRY_SECONDS = 15
LOOKUP_SECONDS = 10
# A caller who can go on without the answer waits only this long for it. The
# lookup continues, so a later call finds its answer.
PATIENCE_SECONDS = 3
MAX_ANSWERS = 4096

NOT_SET_UP = "GitHub write access checks are not turned on for this server."
NO_ACCOUNT = "No GitHub account is connected. Connect GitHub, then try again."
UNCHECKED = "Kory Source could not check GitHub. Try again in a minute."


def no_write(login: str) -> str:
    return (
        f"The GitHub account {login} does not have the write access Kory Source requires. "
        "If you changed your GitHub username, reconnect GitHub."
    )


class GitHubAccessRefused(Forbidden):
    """A marked caller may not use the registry. The text is safe to show."""


class GitHubAccessUnchecked(GitHubAccessRefused):
    """GitHub gave no usable answer; the same call may succeed later."""


@dataclass(frozen=True)
class _Key:
    repository: str
    account_id: int
    login: str


@dataclass(frozen=True)
class _Answer:
    write: bool
    checked_at: float


class WriteAccess:
    """Remembered answers. Used only on the event loop, so it needs no lock."""

    def __init__(
        self,
        lookup: Callable[[_Key], Awaitable[bool]],
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._lookup = lookup
        self.clock = clock
        self._answers: dict[_Key, _Answer] = {}
        self._failed: dict[_Key, float] = {}
        self._running: dict[_Key, asyncio.Task[None]] = {}

    async def check(self, key: _Key, *, needed: bool) -> _Answer | None:
        """The answer to use now, or None when there is none.

        ``needed``: the caller is refused without one, so wait for the whole lookup.
        """
        now = self.clock()
        answer = self._answers.get(key)
        if answer is not None and now - answer.checked_at < FRESH_SECONDS:
            return answer
        failed = self._failed.get(key)
        if failed is None or now - failed >= RETRY_SECONDS:
            task = self._running.get(key)
            if task is None or task.get_loop() is not asyncio.get_running_loop():
                task = asyncio.create_task(self._refresh(key))
                self._running[key] = task
            # ``wait`` leaves the lookup running for the others when this caller goes away.
            patient = needed and answer is None
            await asyncio.wait({task}, timeout=None if patient else PATIENCE_SECONDS)
            answer = self._answers.get(key)
        if answer is not None and self.clock() - answer.checked_at < STALE_SECONDS:
            return answer
        return None

    async def _refresh(self, key: _Key) -> None:
        # Age counts from the question, so a slow reply is never kept too long.
        started = self.clock()
        try:
            async with asyncio.timeout(LOOKUP_SECONDS):
                write = await self._lookup(key)
        except Exception as exc:
            logger.warning(
                "GitHub write access lookup failed: %s: %s", type(exc).__name__, str(exc)[:200]
            )
            self._trim()
            self._failed[key] = self.clock()
        else:
            self._trim()
            self._answers[key] = _Answer(write, started)
            self._failed.pop(key, None)
        finally:
            if self._running.get(key) is asyncio.current_task():
                del self._running[key]

    def _trim(self) -> None:
        for kept in (self._answers, self._failed):
            while len(kept) >= MAX_ANSWERS:
                del kept[next(iter(kept))]  # type: ignore[attr-defined]


_app_auth: Any = None


def configure(app_auth: Any) -> None:
    """Give the lookup this server's GitHub App credentials (``review_api.service.start``)."""
    global _app_auth
    _app_auth = app_auth


def _installation_id(owner: str, repo: str) -> int:
    from mira.registry.repository_scope import app_db

    db = app_db()
    if db is None:
        raise RuntimeError("the application database is not available")
    with db._sqlite_lock if db._backend == "sqlite" else nullcontext():
        record = db.get_repo(owner, repo, platform="github")
    if record is None or not record.installation_id:
        raise RuntimeError("the GitHub App is not installed on the configured repository")
    return record.installation_id


async def _ask_github(key: _Key) -> bool:
    from mira.providers.github import GitHubProvider

    if _app_auth is None:
        raise RuntimeError("no GitHub App is configured")
    owner, repo = key.repository.split("/")
    # The database read ends before the first request to GitHub.
    installation = await asyncio.to_thread(_installation_id, owner, repo)
    provider = GitHubProvider(partial(_app_auth.get_installation_token, installation))
    account_id, permission = await provider.get_account_permission(owner, repo, key.login)
    # A login can be renamed and then taken by someone else; the id cannot.
    return permission == "write" and account_id == key.account_id


_write_access = WriteAccess(_ask_github)


def set_write_access(access: WriteAccess | None) -> None:
    """Swap the remembered answers and their lookup (tests)."""
    global _write_access
    _write_access = access or WriteAccess(_ask_github)


def _repository() -> str:
    policy = current_policy()
    return policy.github_write_access_repository if policy is not None else ""


async def admit(actor: Actor, *, history: bool) -> Actor:
    """The caller, with any GitHub write access found. Refuses a marked caller without it.

    ``history`` says whether this call can read the corpus. Without it, only a
    marked caller is looked up.
    """
    caller = actor.github
    if caller is None:
        return actor
    repository = _repository()
    if caller.required:
        if not repository:
            raise GitHubAccessRefused(NOT_SET_UP)
        if not caller.account_id:
            raise GitHubAccessRefused(NO_ACCOUNT)
    elif not (history and repository and caller.account_id) or context_for_actor(actor).has_corpus:
        return actor
    write_access = _write_access
    answer = await write_access.check(
        _Key(repository.lower(), caller.account_id, caller.login.lower()), needed=caller.required
    )
    if answer is None or not answer.write:
        if not caller.required:
            return actor
        if answer is None:
            raise GitHubAccessUnchecked(UNCHECKED)
        raise GitHubAccessRefused(no_write(caller.login))
    if _repository() != repository:  # the policy changed or expired during the lookup
        if caller.required:
            raise GitHubAccessUnchecked(UNCHECKED)
        return actor
    return replace(actor, github=_granted(caller, repository, answer, write_access.clock()))


def _granted(caller: GitHubCaller, repository: str, answer: _Answer, now: float) -> GitHubCaller:
    age = now - answer.checked_at
    # A stream opened on an old answer, during an outage, asks again too.
    left = FRESH_SECONDS - age if age < FRESH_SECONDS else min(FRESH_SECONDS, STALE_SECONDS - age)
    until = time.time() + left
    policy = current_policy()
    if policy is not None:
        until = min(until, policy.expires_at)
    return replace(caller, write_repository=repository, write_until=until)


def stream_deadline(actor: Actor, token_exp: float) -> float:
    """When a stream must close so the caller reconnects and is checked again."""
    if actor.github is None or not actor.github.required:
        return token_exp
    return min(token_exp, actor.github.write_until)
