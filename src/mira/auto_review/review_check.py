"""Keep one GitHub check on each reviewed commit in line with its review.

``commit_statuses`` decides the state. This module only maps it to a check run
and writes the difference between that and what was last posted. A restart, a
lost reply or a cleared finding therefore needs no code of its own: the next
pass sees a difference and corrects it.

The executor starts a pass in the background and never waits for it, so GitHub
cannot delay or fail a review. The GitHub App's ``Checks: write`` permission is
the on switch.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

import httpx

from mira.auto_review.status import ReviewState, ReviewStatus, commit_statuses
from mira.auto_review.store import AutoReviewStore, ReviewedCommit, StoredCheck
from mira.db import naming

logger = logging.getLogger(__name__)

# Other tools find the check by this exact name. Do not change it.
CHECK_NAME = "Kory Source review"

# A commit with no check yet gets one only while its review is live or changed
# this recently. An existing check is kept up to date at any age.
FIRST_CHECK_MAX_AGE_SECONDS = 24 * 3600.0
PASS_SECONDS = 5.0
# A normal pass reads what changed in this window. It is longer than the time a
# finished review's counts take to be stored.
RECENT_SECONDS = 120.0
# A full pass finds what a normal one missed, such as changes made while no
# instance was running.
FULL_PASS_SECONDS = 300.0
PERMISSION_RECHECK_SECONDS = 600.0
RETRY_BASE_SECONDS = 10.0
RETRY_MAX_SECONDS = 3600.0
MAX_COMMITS_PER_PASS = 20
# GitHub asks for a second between writes.
WRITE_GAP_SECONDS = 1.0
REQUEST_SECONDS = 10.0
LOCK_KEY = "review-checks"
LOCK_SECONDS = 60.0
# After taking over, wait until the previous publisher's last request has ended.
TAKEOVER_WAIT_SECONDS = REQUEST_SECONDS + 5.0

# state -> (check status, conclusion)
CHECK_STATES: dict[ReviewState, tuple[str, str]] = {
    "queued": ("queued", ""),
    "waiting": ("queued", ""),
    "reviewing": ("in_progress", ""),
    "retrying": ("in_progress", ""),
    "passed": ("completed", "success"),
    "blockers": ("completed", "failure"),
    "skipped": ("completed", "action_required"),
    "superseded": ("completed", "neutral"),
}
FINAL_STATES = tuple(state for state, (status, _) in CHECK_STATES.items() if status == "completed")
# Pull requests that share a commit share its check, which shows the first of
# these that any of them is in.
ATTENTION_ORDER: tuple[ReviewState, ...] = (
    "blockers",
    "skipped",
    "reviewing",
    "retrying",
    "waiting",
    "queued",
    "passed",
    "superseded",
)

_REPLACED = {
    "status": "completed",
    "conclusion": "neutral",
    "output": {
        "title": "Replaced by a newer check on this commit.",
        "summary": "Read the newest check with this name.",
    },
}


class _Refused(Exception):
    """GitHub will not apply this change to this check run."""


class _Forbidden(Exception):
    """A 403 that is not a rate limit."""


class _Paused(Exception):
    """GitHub asked the whole installation to slow down."""

    def __init__(self, seconds: float) -> None:
        super().__init__(f"rate limited for {seconds:.0f}s")
        self.seconds = seconds


class _NotPublisher(Exception):
    """Another instance publishes now."""


@dataclass
class _Installation:
    app_id: int = 0
    allowed: bool = False
    # When to read the permission again, or when a rate limit ends.
    next_at: float = 0.0


def _shown_state(status: ReviewStatus) -> ReviewState:
    """The state whose check shows ``status``.

    A review with a ``retry_at`` failed again right after its first retry. It shows as
    failed while the next retry waits, because a repeated failure can need a person.
    """
    return "skipped" if status.retry_at else status.state


def check_payload(owner: str, repo: str, status: ReviewStatus) -> dict[str, Any]:
    """The check run fields that show ``status``."""
    state, conclusion = CHECK_STATES[_shown_state(status)]
    payload: dict[str, Any] = {
        "status": state,
        "details_url": f"{_web_url()}/{owner}/{repo}/pull/{status.pr_number}",
        "output": {"title": status.reason, "summary": status.next_step},
    }
    if conclusion:
        payload["conclusion"] = conclusion
    if conclusion == "action_required" and status.failed_at:
        # Tells one failure from the next. GitHub's own time would be the time of the
        # write, and a check that goes from one failure to the next can keep the old one.
        payload["completed_at"] = status.failed_at.replace("+00:00", "Z")
    if status.started_at and state != "queued":
        payload["started_at"] = status.started_at.replace("+00:00", "Z")
    return payload


def most_urgent(statuses: Iterable[ReviewStatus]) -> ReviewStatus | None:
    known = [status for status in statuses if status.state in CHECK_STATES]
    return min(
        known,
        key=lambda status: (
            ATTENTION_ORDER.index(_shown_state(status)),
            bool(status.retry_at),  # A review that gave up comes before one that retries.
            -status.pr_number,
        ),
        default=None,
    )


def _api_url() -> str:
    return os.environ.get("MIRA_GITHUB_API_URL", "https://api.github.com").rstrip("/")


def _web_url() -> str:
    api = _api_url()
    return "https://github.com" if api == "https://api.github.com" else api.removesuffix("/api/v3")


def _digest(payload: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


class ReviewCheckPublisher:
    """Writes the checks for one executor. ``run`` never raises."""

    def __init__(
        self,
        store: AutoReviewStore,
        holder: str,
        client: Callable[[], httpx.AsyncClient] = httpx.AsyncClient,
    ) -> None:
        self.store = store
        self.holder = holder
        self._client = client
        self._task: asyncio.Task[None] | None = None
        self._next_pass = 0.0
        self._next_full = 0.0
        self._write_from = 0.0
        self._publishing = False
        self._installations: dict[int, _Installation] = {}
        self._logged_off: set[int] = set()

    def kick(self, auth: Any) -> None:
        """Start a pass unless one is running or none is due. Returns at once."""
        now = time.monotonic()
        if auth is None or now < self._next_pass or (self._task and not self._task.done()):
            return
        self._next_pass = now + PASS_SECONDS
        self._task = asyncio.create_task(self.run(auth))

    @property
    def tasks(self) -> list[asyncio.Task[None]]:
        return [self._task] if self._task is not None else []

    def release(self) -> None:
        """Let another instance publish at once. Cancel ``tasks`` first."""
        try:
            self.store.release_publication_lock(LOCK_KEY, self.holder)
        except Exception:
            logger.warning("review check lock not released", exc_info=True)

    @naming.as_job("review-checks")
    async def run(self, auth: Any) -> None:
        try:
            if await self._is_publisher() and time.monotonic() >= self._write_from:
                await self._pass(auth)
        except _NotPublisher:
            self._publishing = False
            logger.info("review checks: another instance publishes now")
        except Exception:
            logger.warning("review check pass failed", exc_info=True)

    async def _is_publisher(self) -> bool:
        """One instance publishes, and never one that a newer release has replaced."""
        held = await asyncio.to_thread(self._hold)
        if held and not self._publishing:
            self._write_from = time.monotonic() + TAKEOVER_WAIT_SECONDS
            self._next_full = 0.0
        self._publishing = held
        return held

    def _hold(self) -> bool:
        if self.store.runner_replaced(self.holder):
            if self._publishing:
                self.store.release_publication_lock(LOCK_KEY, self.holder)
            return False
        return self.store.acquire_publication_lock(LOCK_KEY, self.holder, LOCK_SECONDS)

    async def _pass(self, auth: Any) -> None:
        started = time.monotonic()
        full = started >= self._next_full
        if full:
            self._next_full = started + FULL_PASS_SECONDS
        window = FIRST_CHECK_MAX_AGE_SECONDS if full else RECENT_SECONDS
        due = await asyncio.to_thread(self._due, time.time() - window, full)
        written = 0
        async with self._client() as client:
            for commit, stored, payload, state in due:
                if written >= MAX_COMMITS_PER_PASS:
                    # The rest may be outside the next normal pass's window.
                    self._next_full = 0.0
                    break
                access = await self._access(auth, client, commit.installation_id)
                if access is None:
                    continue
                if written:
                    await asyncio.sleep(WRITE_GAP_SECONDS)
                written += 1
                await self._publish(auth, client, access, commit, stored, payload, state)

    def _due(
        self, since: float, full: bool
    ) -> list[tuple[ReviewedCommit, StoredCheck | None, dict[str, Any], str]]:
        """Commits whose check differs from their review, latest activity first."""
        from mira.core.repository_control import RepositoryKey, repository_work_allowed

        now = time.time()
        by_repo: dict[tuple[str, str], list[ReviewedCommit]] = {}
        for commit in self.store.commits_for_checks(since, FINAL_STATES, unfinished=full, now=now):
            by_repo.setdefault((commit.owner, commit.repo), []).append(commit)
        due: list[tuple[ReviewedCommit, StoredCheck | None, dict[str, Any], str]] = []
        for (owner, repo), commits in by_repo.items():
            stored = self.store.stored_checks(owner, repo, [c.head_sha for c in commits])
            statuses = self._statuses(owner, repo, commits)
            allowed = repository_work_allowed(
                RepositoryKey("github", owner, repo), controls=self.store._db
            )
            for commit in commits:
                check = stored.get(commit.head_sha)
                status = most_urgent(statuses[commit.head_sha])
                if status is None or (check and check.retry_at > now):
                    continue
                if not (check and check.check_run_id) and not (
                    allowed
                    and (commit.live or commit.active_at >= now - FIRST_CHECK_MAX_AGE_SECONDS)
                ):
                    continue
                payload = check_payload(owner, repo, status)
                if check is None or check.posted_digest != _digest(payload):
                    due.append((commit, check, payload, status.state))
        due.sort(key=lambda item: item[0].active_at, reverse=True)
        return due

    def _statuses(
        self, owner: str, repo: str, commits: list[ReviewedCommit]
    ) -> dict[str, list[ReviewStatus]]:
        """Each commit's status in every pull request that holds it."""
        heads_by_pr: dict[int, list[str]] = {}
        for commit in commits:
            for number in commit.pr_numbers:
                heads_by_pr.setdefault(number, []).append(commit.head_sha)
        found: dict[str, list[ReviewStatus]] = {commit.head_sha: [] for commit in commits}
        for statuses in commit_statuses(self.store, owner, repo, heads_by_pr).values():
            for status in statuses:
                found[status.head_sha].append(status)
        return found

    async def _access(
        self, auth: Any, client: httpx.AsyncClient, installation_id: int
    ) -> _Installation | None:
        """The installation if it may write checks now. Reads GitHub at most every 10 minutes."""
        if not installation_id:
            return None
        known = self._installations.setdefault(installation_id, _Installation())
        now = time.monotonic()
        if now < known.next_at:
            return None
        if known.allowed:
            return known
        known.next_at = now + PERMISSION_RECHECK_SECONDS
        try:
            async with asyncio.timeout(REQUEST_SECONDS):
                reply = await client.get(
                    f"{_api_url()}/app/installations/{installation_id}", headers=auth.app_headers()
                )
            if reply.status_code == 404:
                body: dict[str, Any] = {}
            else:
                reply.raise_for_status()
                body = reply.json()
        except Exception as exc:
            logger.warning("review check permission not read: %s", _describe(exc))
            known.next_at = now + LOCK_SECONDS
            return None
        if (body.get("permissions") or {}).get("checks") != "write":
            if installation_id not in self._logged_off:
                self._logged_off.add(installation_id)
                logger.info(
                    "review checks are off for installation %s: the GitHub App has no "
                    "Checks write permission",
                    installation_id,
                )
            return None
        # A cached token can still carry the permissions from before the grant.
        auth.forget_installation_token(installation_id)
        known.app_id, known.allowed, known.next_at = int(body.get("app_id") or 0), True, 0.0
        self._logged_off.discard(installation_id)
        # Commits passed over while the permission was missing are due now.
        self._next_full = 0.0
        return known

    async def _publish(
        self,
        auth: Any,
        client: httpx.AsyncClient,
        access: _Installation,
        commit: ReviewedCommit,
        stored: StoredCheck | None,
        payload: dict[str, Any],
        state: str,
    ) -> None:
        """Bring one commit's check up to date. A failure is stored for a later try."""
        where = (commit.owner, commit.repo, commit.head_sha)
        # Until GitHub confirms the write, what it shows is unknown.
        await asyncio.to_thread(self.store.begin_check, *where)
        try:
            token = await auth.get_installation_token(commit.installation_id)
            github = _Checks(client, token, commit, access.app_id, self._confirm_publisher)
            run_id = await github.apply(stored.check_run_id if stored else 0, payload)
        except _NotPublisher:
            raise
        except Exception as exc:
            attempts = (stored.attempts if stored else 0) + 1
            delay = min(RETRY_MAX_SECONDS, RETRY_BASE_SECONDS * 2 ** min(attempts - 1, 10))
            if isinstance(exc, _Paused):
                delay = max(delay, exc.seconds)
                access.next_at = time.monotonic() + exc.seconds
            elif isinstance(exc, _Forbidden):
                # The permission may be gone. Reading it again decides.
                access.allowed = False
            logger.warning(
                "review check not posted repo=%s/%s head=%s attempt=%d retry_in=%.0fs: %s",
                *where,
                attempts,
                delay,
                _describe(exc),
            )
            await asyncio.to_thread(self.store.defer_check, *where, attempts, time.time() + delay)
            return
        await asyncio.to_thread(self.store.record_check, *where, run_id, state, _digest(payload))

    async def _confirm_publisher(self) -> None:
        if not await asyncio.to_thread(self._hold):
            raise _NotPublisher


class _Checks:
    """The check run calls for one commit."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        token: str,
        commit: ReviewedCommit,
        app_id: int,
        before_write: Callable[[], Any],
    ) -> None:
        self._http = client
        self._headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        self._repo = f"{_api_url()}/repos/{commit.owner}/{commit.repo}"
        self._sha = commit.head_sha
        self._app_id = app_id
        self._before_write = before_write

    async def apply(self, run_id: int, payload: dict[str, Any]) -> int:
        """Show ``payload`` on the commit's check and return the check's id."""
        refused: list[int] = []
        if run_id:
            try:
                await self._update(run_id, payload)
                return run_id
            except _Refused as exc:
                refused.append(run_id)
                logger.warning(
                    "GitHub would not change check %s on %s (%s); using another",
                    run_id,
                    self._sha,
                    exc,
                )
        # A create whose reply was lost still made a check. Use that one.
        existing = await self._find()
        if existing and existing not in refused:
            try:
                await self._update(existing, payload)
            except _Refused:
                refused.append(existing)
            else:
                await self._retire(refused)
                return existing
        await self._retire(refused)
        body = {"name": CHECK_NAME, "head_sha": self._sha, **payload}
        return int((await self._write("POST", "/check-runs", body))["id"])

    async def _update(self, run_id: int, payload: dict[str, Any]) -> None:
        shown = await self._write("PATCH", f"/check-runs/{run_id}", payload)
        wanted = (payload["status"], payload.get("conclusion"))
        if (shown.get("status"), shown.get("conclusion")) != wanted:
            raise _Refused(f"it stayed {shown.get('status')}/{shown.get('conclusion')}")

    async def _retire(self, run_ids: list[int]) -> None:
        """Take the old result off each check that another one replaces."""
        for run_id in run_ids:
            try:
                await self._update(run_id, _REPLACED)
            except _Refused as exc:
                logger.warning("replaced check %s keeps its old result: %s", run_id, exc)

    async def _find(self) -> int:
        """This App's newest check with this name on the commit, or 0."""
        reply = await self._send(
            "GET",
            f"/commits/{self._sha}/check-runs",
            params={"check_name": CHECK_NAME, "filter": "all", "per_page": 100},
        )
        return max(
            (
                int(run["id"])
                for run in reply.get("check_runs") or []
                if (run.get("app") or {}).get("id") == self._app_id
            ),
            default=0,
        )

    async def _write(self, method: str, path: str, body: dict[str, Any]) -> dict[str, Any]:
        await self._before_write()
        return await self._send(method, path, json=body)

    async def _send(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        async with asyncio.timeout(REQUEST_SECONDS):
            reply = await self._http.request(
                method, self._repo + path, headers=self._headers, **kwargs
            )
        if reply.status_code in (403, 429):
            wait = _rate_limit_seconds(reply)
            if wait is not None:
                raise _Paused(wait)
            raise _Forbidden("GitHub answered 403")
        if method == "PATCH" and reply.status_code in (404, 422):
            raise _Refused(f"GitHub answered {reply.status_code}")
        reply.raise_for_status()
        return reply.json()


def _rate_limit_seconds(reply: httpx.Response) -> float | None:
    """How long GitHub asks to wait, or None when this is not a rate limit."""
    headers = reply.headers
    try:
        if "retry-after" in headers:
            return max(1.0, float(headers["retry-after"]))
        if headers.get("x-ratelimit-remaining") == "0":
            return max(1.0, float(headers.get("x-ratelimit-reset", 0)) - time.time())
    except ValueError:
        return 60.0
    if reply.status_code == 429 or "rate limit" in reply.text.lower():
        return 60.0
    return None


def _describe(exc: Exception) -> str:
    if isinstance(exc, httpx.HTTPStatusError):
        return f"GitHub answered {exc.response.status_code}"
    return f"{type(exc).__name__}: {exc}"[:200]
