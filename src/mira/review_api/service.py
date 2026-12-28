"""Process-wide review-API wiring, built by the server lifespan."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import partial
from typing import Any

from mira.review_api.executor import ReviewExecutor
from mira.review_api.runner import ReaderFactory
from mira.review_api.settings import ReviewApiSettings, load_settings
from mira.review_api.snapshot import SnapshotError, SnapshotReader
from mira.review_api.store import ReviewJobStore

logger = logging.getLogger(__name__)


def _default_seat_factory() -> Any:
    """The in-process router seat for server jobs, or ``None`` when unusable."""
    from mira.auto_review import local_seat

    if not local_seat.reviewer_available():
        return None
    return local_seat.LocalSeat()


@dataclass
class ReviewService:
    settings: ReviewApiSettings
    store: ReviewJobStore
    reader_factory: ReaderFactory | None
    executor: ReviewExecutor | None
    # Builds the router seat that answers server jobs' calls. ``None`` uses
    # ``_default_seat_factory``.
    seat_factory: Callable[[], Any] | None = None
    _seat: Any = field(default=None, repr=False)

    def server_seat(self) -> Any:
        """The one seat this service owns for server jobs, made on first use.

        ``None`` when this host has no usable router; a later job tries again.
        """
        if self._seat is None:
            self._seat = (self.seat_factory or _default_seat_factory)()
        return self._seat

    async def close_seat(self) -> None:
        seat, self._seat = self._seat, None
        if seat is not None and hasattr(seat, "close_all"):
            await seat.close_all()


_service: ReviewService | None = None


def current() -> ReviewService | None:
    return _service


def github_reader_factory(app_auth: Any, transport: Any = None) -> ReaderFactory:
    """Readers authenticate as the GitHub App installation that owns the repo."""

    async def factory(owner: str, repo: str) -> SnapshotReader:
        from mira.dashboard.api import _app_db

        record = _app_db.get_repo(owner, repo, platform="github")
        if record is None or not record.installation_id:
            raise SnapshotError(
                "repo_not_installed", f"{owner}/{repo} has no GitHub App installation"
            )
        token = partial(app_auth.get_installation_token, record.installation_id)
        return SnapshotReader(owner, repo, token, transport=transport)

    return factory


def warn_untraced_router() -> None:
    """Say once at startup that kory calls cannot be traced.

    The server lifespan reaches this through ``start``.
    """
    try:
        from mira.config import load_config
        from mira.llm.kory import untraced_startup_warning

        message = untraced_startup_warning(load_config().llm.provider)
    except Exception:
        logger.debug("router tracing startup check skipped", exc_info=True)
        return
    if message:
        logger.warning(message)


async def start(
    app_auth: Any,
    *,
    settings: ReviewApiSettings | None = None,
    reader_factory: ReaderFactory | None = None,
    seat_factory: Callable[[], Any] | None = None,
) -> ReviewService:
    """Create the job table and, when enabled, the executor.

    The executor starts without a GitHub App too: a server-mode local snapshot
    reads nothing from GitHub. Pull-request jobs and requester-mode local
    snapshots still need the app, and the submit route refuses them without it.
    """
    global _service
    from mira.dashboard.api import _app_db
    from mira.registry import github_access

    github_access.configure(app_auth)
    warn_untraced_router()
    settings = settings or load_settings()
    store = ReviewJobStore(_app_db)
    if reader_factory is None and app_auth is not None:
        reader_factory = github_reader_factory(app_auth)
    executor = None
    if settings.enabled:
        executor = ReviewExecutor(store, settings, reader_factory)
        await executor.start()
        logger.info(
            "review API executor %s started (max_running=%d, server_execution=%s)",
            executor.worker_id,
            settings.max_running,
            settings.server_execution,
        )
        if reader_factory is None:
            logger.warning(
                "review API enabled but no GitHub App is configured; only server-mode "
                "local snapshots can run"
            )
    _service = ReviewService(settings, store, reader_factory, executor, seat_factory)
    return _service


async def stop() -> None:
    global _service
    service, _service = _service, None
    if service is None:
        return
    if service.executor is not None:
        await service.executor.stop()
    await service.close_seat()
