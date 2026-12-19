"""Keep the repository identity and enqueue time across webhook handlers."""

from __future__ import annotations

import inspect
import time
from contextvars import ContextVar
from dataclasses import dataclass

from mira.core.repository_control import RepositoryKey, repository_work_allowed
from mira.tracing import datadog

_current_work: ContextVar[RepositoryWork | None] = ContextVar("repository_work", default=None)


class RepositoryWorkStopped(Exception):
    """The repository was disabled after this work was queued."""


@dataclass(frozen=True)
class RepositoryWork:
    key: RepositoryKey
    queued_at: float

    @classmethod
    def from_slug(cls, platform: str, slug: str) -> RepositoryWork | None:
        owner, sep, repo = slug.rpartition("/")
        if not (owner and sep and repo):
            return None
        return cls(RepositoryKey(platform, owner, repo), time.time())

    def allowed(self) -> bool:
        return repository_work_allowed(self.key, started_at=self.queued_at)

    async def run(self, handler, *args) -> None:
        if not self.allowed():
            return
        token = _current_work.set(self)
        try:
            await handler(*args)
        except RepositoryWorkStopped:
            return
        finally:
            _current_work.reset(token)


def webhook_work_allowed() -> bool:
    work = _current_work.get()
    return work is None or work.allowed()


def check_webhook_work() -> None:
    if not webhook_work_allowed():
        raise RepositoryWorkStopped


async def _traced_work(link, work: RepositoryWork | None, handler, *args) -> None:
    """Run webhook work as its own trace, linked to the delivery that queued it."""
    with datadog.span("mira.background", resource="webhook_work", link=link, detached=True):
        if work is None:
            await handler(*args)
        else:
            await work.run(handler, *args)


def add_repository_task(tasks, work: RepositoryWork | None, handler, *args) -> None:
    if datadog.enabled() and (work is not None or inspect.iscoroutinefunction(handler)):
        tasks.add_task(_traced_work, datadog.capture(), work, handler, *args)
    elif work is None:
        tasks.add_task(handler, *args)
    else:
        tasks.add_task(work.run, handler, *args)
