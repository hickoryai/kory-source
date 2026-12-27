"""Queue the reviews of a push whose webhook never arrived.

GitHub does not send a refused delivery again, so a push made while no instance
could answer would stay unreviewed. This sweep lists the open pull requests
that changed lately and queues each newest commit that has no request on
record, as its webhook would have.

The executor starts a sweep in the background and never waits for it.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from contextlib import nullcontext

from mira.auto_review.config import ownership
from mira.auto_review.store import AutoReviewStore
from mira.core.repository_control import RepositoryKey, repository_work_allowed
from mira.db import naming
from mira.review_api.snapshot import OpenPull, SnapshotReader

logger = logging.getLogger(__name__)

SWEEP_SECONDS = 300.0
# Pull requests that changed longer ago than this are not looked at.
LOOKBACK_SECONDS = 24 * 3600.0
# A younger commit may still be on its way in its own webhook.
MIN_HEAD_AGE_SECONDS = 600.0
# One slow repository must not use up the sweep.
REPOSITORY_SECONDS = 60.0
LOCK_KEY = "missed-pushes"
# The holder renews this before each repository. It outlasts the gap between two
# sweeps, so one instance keeps the times it first saw each commit.
LOCK_SECONDS = 2 * SWEEP_SECONDS
# How often another instance asks whether it may take over.
TAKEOVER_SECONDS = 60.0


class MissedPushSweep:
    """Sweeps for one executor. ``run`` never raises."""

    def __init__(
        self,
        store: AutoReviewStore,
        holder: str,
        reader_factory: Callable[[str, str, int], Awaitable[SnapshotReader]],
        wake: Callable[[], None],
    ) -> None:
        self.store = store
        self.holder = holder
        self._reader_factory = reader_factory
        self._wake = wake
        self._task: asyncio.Task[None] | None = None
        self._next_at = 0.0
        # When this instance first saw a commit that has no request. GitHub does
        # not say when a commit was pushed, and a commit's own date can be older.
        self._first_seen: dict[tuple[str, str, int, str], float] = {}

    def kick(self) -> None:
        """Start a sweep unless one is running or none is due. Returns at once."""
        now = time.monotonic()
        if now < self._next_at or (self._task and not self._task.done()):
            return
        self._next_at = now + SWEEP_SECONDS
        self._task = asyncio.create_task(self.run())

    @property
    def tasks(self) -> list[asyncio.Task[None]]:
        return [self._task] if self._task is not None else []

    def release(self) -> None:
        """Let another instance sweep at once. Cancel ``tasks`` first."""
        try:
            self.store.release_publication_lock(LOCK_KEY, self.holder)
        except Exception:
            logger.warning("missed push sweep lock not released", exc_info=True)

    @naming.as_job("missed-pushes")
    async def run(self) -> None:
        try:
            if await asyncio.to_thread(self._hold):
                await self._sweep()
            else:
                self._next_at = time.monotonic() + TAKEOVER_SECONDS
        except Exception:
            logger.warning("missed push sweep failed", exc_info=True)

    def _hold(self) -> bool:
        """One instance sweeps, and never one that a newer release has replaced."""
        if self.store.runner_replaced(self.holder):
            self.store.release_publication_lock(LOCK_KEY, self.holder)
            return False
        return self.store.acquire_publication_lock(LOCK_KEY, self.holder, LOCK_SECONDS)

    async def _sweep(self) -> None:
        started = time.time()
        self._first_seen = {
            key: seen for key, seen in self._first_seen.items() if seen > started - LOOKBACK_SECONDS
        }
        recovered = 0
        try:
            for owner, repo, installation_id in await asyncio.to_thread(self._repositories):
                if not await asyncio.to_thread(self._hold):
                    return
                try:
                    async with asyncio.timeout(REPOSITORY_SECONDS):
                        reader = await self._reader_factory(owner, repo, installation_id)
                        for pull in await self._missed(reader, started):
                            # One failing pull request must not hold up the others.
                            try:
                                recovered += await self._queue(
                                    reader, pull, installation_id, started
                                )
                            except Exception as exc:
                                logger.warning(
                                    "missed push sweep skipped %s/%s#%s: %s: %s",
                                    owner,
                                    repo,
                                    pull.number,
                                    type(exc).__name__,
                                    exc,
                                )
                except Exception as exc:
                    logger.warning(
                        "missed push sweep skipped %s/%s: %s: %s",
                        owner,
                        repo,
                        type(exc).__name__,
                        exc,
                    )
        finally:
            if recovered:
                logger.info("auto review recovered missed pushes count=%d", recovered)

    def _repositories(self) -> list[tuple[str, str, int]]:
        db = self.store._db
        if ownership(db, "", "", 0) != "enqueue":
            return []
        with db._sqlite_lock if db._backend == "sqlite" else nullcontext():
            records = db.list_repos()
        return [
            (r.owner, r.repo, r.installation_id)
            for r in records
            if r.platform == "github"
            and r.installation_id
            and repository_work_allowed(RepositoryKey("github", r.owner, r.repo), controls=db)
        ]

    async def _missed(self, reader: SnapshotReader, started: float) -> list[OpenPull]:
        """Pull requests whose newest commit is old enough and has no request."""
        pulls = await reader.recent_open_pulls(started - LOOKBACK_SECONDS)
        by_name: dict[tuple[str, str], list[OpenPull]] = {}
        for pull in pulls:
            by_name.setdefault((pull.owner, pull.repo), []).append(pull)
        missed: list[OpenPull] = []
        for (owner, repo), group in by_name.items():
            on_record = await asyncio.to_thread(
                self.store.heads_on_record, owner, repo, [pull.number for pull in group]
            )
            for pull in group:
                if pull.head_sha in on_record[pull.number]:
                    continue
                key = (owner, repo, pull.number, pull.head_sha)
                seen = self._first_seen.setdefault(key, time.time())
                # A push updates the pull request, so the commit is at least as
                # old as the last update.
                if time.time() - min(seen, pull.updated_at) >= MIN_HEAD_AGE_SECONDS:
                    missed.append(pull)
        return missed

    async def _queue(
        self, reader: SnapshotReader, pull: OpenPull, installation_id: int, started: float
    ) -> bool:
        """Queue the commit's reviews if it is still the newest one."""
        where = (pull.owner, pull.repo)
        # Read before GitHub is asked again: a commit recorded after this came
        # from a webhook that is newer than GitHub's answer.
        on_record = await asyncio.to_thread(self.store.heads_on_record, *where, [pull.number])
        live = await reader.get_pull(pull.number)
        if live.state != "open" or live.head_sha != pull.head_sha:
            return False

        def enqueue() -> bool:
            db = self.store._db
            if ownership(db, *where, installation_id) != "enqueue" or not repository_work_allowed(
                RepositoryKey("github", *where), started_at=started, controls=db
            ):
                return False
            return self.store.enqueue_head(
                owner=pull.owner,
                repo=pull.repo,
                pr_number=pull.number,
                head_sha=live.head_sha,
                base_sha=live.base_sha,
                installation_id=installation_id,
                title=live.title,
                only_after=on_record[pull.number],
            )

        if not await asyncio.to_thread(enqueue):
            return False
        logger.info(
            "auto review queued missed push %s/%s#%s %s", *where, pull.number, live.head_sha
        )
        self._wake()
        return True
