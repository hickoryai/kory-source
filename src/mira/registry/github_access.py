"""Registry access that follows live GitHub write permission.

The gateway signs the caller's GitHub account into its RS256 token
(``github_id``, ``github_login``) and may mark a caller who has no other grant
(``github_access_required``). ``admit`` runs once per call or stream, before
any other work:

- a marked caller is refused unless that account can write to one of the
  policy's ``repositories`` (or to the one ``github_write_access_repository``
  narrows them to);
- any other caller keeps the access it has, and also reads the corpus when the
  account can write.

An answer, yes or no, is served from memory for ``FRESH_SECONDS``. Any call of
its account after ``RENEW_SECONDS``, such as a session renewal, asks again in the
background, so the calls of an agent at work do not wait for GitHub. When GitHub
cannot answer, the last answer holds until it is ``STALE_SECONDS`` old. When
another repository has the configured name now, the answers about it are
forgotten. An error is never read as write access.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Awaitable, Callable, Iterable
from contextlib import nullcontext
from dataclasses import dataclass, replace
from functools import partial
from typing import Any, TypeVar

from fastapi import WebSocket

from mira.exceptions import RepositoryMismatch
from mira.registry.access import context_for_actor, current_policy
from mira.registry.model import Actor, Forbidden, GitHubCaller

logger = logging.getLogger(__name__)

_T = TypeVar("_T")

FRESH_SECONDS = 10 * 60
# An answer this old is asked for again while it still serves.
RENEW_SECONDS = 5 * 60
STALE_SECONDS = 60 * 60
# After a failed lookup, calls for that account do not ask GitHub again this soon.
RETRY_SECONDS = 15
LOOKUP_SECONDS = 10
# A caller who can go on without the answer waits only this long for it. The
# lookup continues, so a later call finds its answer.
PATIENCE_SECONDS = 3
# A caller who needs the answer waits this long, however many repositories.
NEEDED_SECONDS = 20
MAX_LOOKUPS = 8  # at the same time, for one call
MAX_ANSWERS = 20_000
# As both streams close a caller they refuse, or one to try again later.
CLOSE_FORBIDDEN = 4403
CLOSE_BUSY = 1013

NO_POLICY = (
    "Kory Source cannot check GitHub write access: its access policy is missing or "
    "expired, or lists no repository. Ask an administrator."
)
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
    repository: tuple[str, str]  # the policy's stable id, lower-case owner/name
    account_id: int
    login: str


@dataclass(frozen=True)
class _Answer:
    write: bool
    checked_at: float
    replaced: int = 0  # how often its repository was seen replaced before the question


@dataclass(frozen=True)
class _Found:
    key: _Key | None = None  # the repository the account can write to
    answer: _Answer | None = None
    unchecked: bool = False  # without a key: at least one repository gave no answer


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
        # Renewals that failed while the answer was still fresh. They only pause the next
        # renewal: they never let the answer serve once it is too old.
        self._renew_failed: dict[_Key, float] = {}
        self._running: dict[_Key, asyncio.Task[_Answer | None]] = {}
        # The lookups in ``_running`` that began as such a renewal.
        self._early: set[asyncio.Task[_Answer | None]] = set()
        self._replaced: dict[tuple[str, str], int] = {}
        # Per repository: ends with the lookup that checks a late mismatch for everyone.
        self._confirming: dict[tuple[str, str], asyncio.Event] = {}

    async def check(self, keys: Iterable[_Key], *, needed: bool) -> _Found:
        """The first of ``keys`` with write access, or whether all of them said no.

        A remembered yes answers at once. Otherwise the repositories without a
        usable answer are asked, a few at a time, until one says yes or the wait
        ends. The rest are then not asked. ``needed``: the caller is refused
        without an answer, so wait longer for it. Either wait is the total for all
        repositories.
        """
        unchecked = False
        ask = []
        refused: list[tuple[_Key, _Answer]] = []
        for key in keys:
            known, answer = self._remembered(key)
            if not known:
                ask.append(key)
            elif answer is None:
                unchecked = True
            elif answer.write:
                return _Found(key, answer)
            else:
                refused.append((key, answer))
        ask.reverse()  # asked from the end
        pending: dict[asyncio.Task[_Answer | None], _Key] = {}
        early: set[asyncio.Task[_Answer | None]] = set()  # renewals this caller waits for
        loop = asyncio.get_running_loop()
        deadline = loop.time() + (NEEDED_SECONDS if needed else PATIENCE_SECONDS)
        while ask or pending:
            while ask and len(pending) < MAX_LOOKUPS and loop.time() < deadline:
                key = ask.pop()
                task = self._start(key)
                pending[task] = key
                if task in self._early:
                    early.add(task)
            if not pending:
                unchecked = True
                break
            # ``wait`` leaves lookups running for others when this caller goes away.
            done, _ = await asyncio.wait(
                pending,
                timeout=max(0.0, deadline - loop.time()),
                return_when=asyncio.FIRST_COMPLETED,
            )
            if not done:
                unchecked = True
                break
            for task in done:
                key, answer = pending.pop(task), task.result()
                if answer is None and task in early:
                    ask.append(key)  # that renewal failed, so this caller asks itself
                elif answer is None or self._overtaken(key, answer):
                    unchecked = True
                elif answer.write:
                    return _Found(key, answer)
                else:
                    refused.append((key, answer))
        # Another call may have renewed a no into a yes while this one waited, also when
        # the wait for another repository ran out.
        for key, _ in refused:
            known, answer = self._remembered(key)
            if known and answer is not None and answer.write:
                return _Found(key, answer)
        # Another call may have seen a repository replaced while this one waited.
        return _Found(unchecked=unchecked or any(self._overtaken(*no) for no in refused))

    def renew(self, keys: Iterable[_Key]) -> None:
        """Ask again, without a wait, for the answers that will soon be too old to use.

        An answer nobody has asked for yet is not looked up. Beside a yes, a no from
        another repository decides nothing, so only the yes is renewed. Call it after
        ``check``, whose lookups come first: with those still running, one call has at
        most ``MAX_LOOKUPS``. The oldest answers go first.
        """
        keys = list(keys)
        kept = [(key, answer) for key in keys if (answer := self._answers.get(key))]
        decisive = [(key, answer) for key, answer in kept if answer.write] or kept
        now = self.clock()
        due = [
            (answer.checked_at, key)
            for key, answer in decisive
            if now - answer.checked_at >= RENEW_SECONDS
            and key not in self._running
            and not self._paused(key, now)
        ]
        due.sort(key=lambda item: item[0])
        room = MAX_LOOKUPS - sum(key in self._running for key in keys)
        for checked_at, key in due[: max(0, room)]:
            self._start(key, early=now - checked_at < FRESH_SECONDS)

    def _paused(self, key: _Key, now: float) -> bool:
        """Whether a lookup of ``key`` failed too recently to renew it."""
        failures = (self._failed.get(key), self._renew_failed.get(key))
        return any(at is not None and now - at < RETRY_SECONDS for at in failures)

    def _remembered(self, key: _Key) -> tuple[bool, _Answer | None]:
        """Whether GitHub need not be asked now, and the answer to use then.

        An old answer is used only after a lookup failed, never while one runs.
        """
        now = self.clock()
        answer = self._answers.get(key)
        if answer is not None and now - answer.checked_at < FRESH_SECONDS:
            return True, answer
        failed = self._failed.get(key)
        if failed is None or now - failed >= RETRY_SECONDS:
            return False, None
        return True, self._old(key)

    def _old(self, key: _Key) -> _Answer | None:
        answer = self._answers.get(key)
        if answer is None or self.clock() - answer.checked_at >= STALE_SECONDS:
            return None
        return answer

    def _forget(self, repository: tuple[str, str]) -> None:
        """Drop every account's answer: GitHub says another repository has the name.

        The answer of a lookup that is still running will not count either.
        """
        self._replaced[repository] = self._replaced.get(repository, 0) + 1
        for key in [key for key in self._answers if key.repository == repository]:
            del self._answers[key]

    def _times_replaced(self, key: _Key) -> int:
        return self._replaced.get(key.repository, 0)

    def _overtaken(self, key: _Key, answer: _Answer) -> bool:
        return answer.replaced != self._times_replaced(key)

    def _start(self, key: _Key, *, early: bool = False) -> asyncio.Task[_Answer | None]:
        """The lookup for ``key`` that is running, or a new one."""
        task = self._running.get(key)
        if task is None or task.get_loop() is not asyncio.get_running_loop():
            task = asyncio.create_task(self._refresh(key, early=early))
            self._running[key] = task
            if early:
                self._early.add(task)
                task.add_done_callback(self._early.discard)
        return task

    async def _refresh(self, key: _Key, *, early: bool = False) -> _Answer | None:
        """Ask GitHub. With ``early`` the remembered answer is still fresh: a failure then
        gives None and leaves that answer its own ten minutes."""
        # Age counts from the question, so a slow reply is never kept too long.
        started, replaced = self.clock(), self._times_replaced(key)
        asked_again, confirming = False, None
        limit = asyncio.timeout(LOOKUP_SECONDS)
        try:
            # Another call may have asked while this one was waiting its turn.
            known, remembered = self._remembered(key)
            if known and not early:
                return remembered
            async with limit:
                while True:
                    try:
                        write = await self._lookup(key)
                        break
                    except RepositoryMismatch:
                        if replaced == self._times_replaced(key):
                            raise
                    # Too old to end newer answers, but it may be the first sign of
                    # yet another replacement: only a current answer can tell.
                    asked_again, replaced = True, self._times_replaced(key)
                    if confirming is None:
                        other = self._confirming.get(key.repository)
                        if other is None:
                            confirming = self._confirming[key.repository] = asyncio.Event()
                        else:
                            await other.wait()
                            if replaced != self._times_replaced(key):
                                return None  # confirmed, so no older answer is left
                    started = self.clock()
            if replaced != self._times_replaced(key):
                return None  # not a failure, so the next call may ask at once
        except Exception as exc:
            logger.warning(
                "GitHub write access lookup failed: %s: %s", type(exc).__name__, str(exc)[:200]
            )
            if replaced != self._times_replaced(key) or (asked_again and limit.expired()):
                return None  # too old to begin a pause, or a late reply used up the time
            if isinstance(exc, RepositoryMismatch):
                self._forget(key.repository)
            if early:
                _keep(self._renew_failed, key, self.clock())
                return None
            _keep(self._failed, key, self.clock())
            return self._old(key)
        else:
            answer = _Answer(write, started, replaced)
            _keep(self._answers, key, answer)
            self._failed.pop(key, None)
            self._renew_failed.pop(key, None)
            return answer
        finally:
            if confirming is not None:
                del self._confirming[key.repository]
                confirming.set()
            if self._running.get(key) is asyncio.current_task():
                del self._running[key]


def _keep(kept: dict[_Key, _T], key: _Key, value: _T) -> None:
    """Store ``value`` as the newest entry, dropping the oldest of a full map."""
    kept.pop(key, None)
    while len(kept) >= MAX_ANSWERS:
        del kept[next(iter(kept))]
    kept[key] = value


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
        raise RuntimeError("the GitHub App is not installed on this repository")
    return record.installation_id


async def _ask_github(key: _Key) -> bool:
    from mira.providers.github import GitHubProvider

    if _app_auth is None:
        raise RuntimeError("no GitHub App is configured")
    repository_id, name = key.repository
    owner, repo = name.split("/")
    # The database read ends before the first request to GitHub.
    installation = await asyncio.to_thread(_installation_id, owner, repo)
    provider = GitHubProvider(partial(_app_auth.get_installation_token, installation))
    account_id, permission = await provider.get_account_permission(
        owner, repo, key.login, repository_id
    )
    # A login can be renamed and then taken by someone else; the id cannot.
    return permission == "write" and account_id == key.account_id


_write_access = WriteAccess(_ask_github)


def set_write_access(access: WriteAccess | None) -> None:
    """Swap the remembered answers and their lookup (tests)."""
    global _write_access
    _write_access = access or WriteAccess(_ask_github)


def _repositories() -> tuple[tuple[str, str], ...]:
    policy = current_policy()
    return policy.github_access_repositories if policy is not None else ()


async def admit(actor: Actor, *, history: bool) -> Actor:
    """The caller, with any GitHub write access found. Refuses a marked caller without it.

    ``history`` says whether this call can read the corpus. Without it, only a
    marked caller is looked up; for others it renews an answer they already have.
    An unmarked caller is never refused: whatever GitHub says, it keeps the access
    it has without this check.
    """
    caller = actor.github
    if caller is None:
        return actor
    repositories = _repositories()
    if caller.required:
        if not repositories:
            raise GitHubAccessRefused(NO_POLICY)
        if not caller.account_id:
            raise GitHubAccessRefused(NO_ACCOUNT)
    elif not caller.account_id or context_for_actor(actor).has_corpus:
        return actor
    write_access = _write_access
    login = caller.login.lower()
    keys = [_Key(repository, caller.account_id, login) for repository in repositories]
    if not (history or caller.required):
        write_access.renew(keys)
        return actor
    found = await write_access.check(keys, needed=caller.required)
    write_access.renew(keys)
    # Read again: the policy may have changed or expired during the lookup.
    current = _repositories()
    if found.key is not None and found.key.repository in current:
        granted = _granted(caller, found.key.repository, found.answer, write_access.clock())
        return replace(actor, github=granted)
    if not caller.required:
        return actor
    if found.unchecked or found.key is not None or not set(current) <= set(repositories):
        raise GitHubAccessUnchecked(UNCHECKED)
    raise GitHubAccessRefused(no_write(caller.login))


def _granted(
    caller: GitHubCaller, repository: tuple[str, str], answer: _Answer | None, now: float
) -> GitHubCaller:
    policy = current_policy()
    if policy is None or answer is None:
        return caller
    # Answers age on another clock than expiries.
    until = min(policy.expires_at, time.time() - now + answer.checked_at + STALE_SECONDS)
    return replace(caller, write_repository=repository, write_until=until)


async def refuse_stream(ws: WebSocket, exc: GitHubAccessRefused, seconds: float) -> None:
    """Accept, say why, then close. A refused handshake would carry no text."""
    retry = isinstance(exc, GitHubAccessUnchecked)
    code, reason = (CLOSE_BUSY, "busy") if retry else (CLOSE_FORBIDDEN, "forbidden")
    await ws.accept()
    with contextlib.suppress(Exception):
        async with asyncio.timeout(seconds):
            await ws.send_json({"type": "error", "error": str(exc), "code": reason})
    with contextlib.suppress(Exception):
        async with asyncio.timeout(seconds):
            await ws.close(code=code, reason=reason)
