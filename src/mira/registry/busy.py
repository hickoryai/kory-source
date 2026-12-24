"""What a write does when another transaction holds a lock it needs.

Every registry write of a server process shares one connection, so a write that
waits there makes all the others wait with it. A server therefore waits for a
lock only ``LOCK_WAIT_SECONDS`` at a time (``RegistryDB.limit_lock_waits``). The
database then refuses the statement, the transaction rolls back and
``RegistryBusy`` is raised. The write gives the connection up, pauses and starts
again, for as long as its caller can wait:

* a request: ``REQUEST_SECONDS`` (``put_decision`` has its own ``SaveBudget``);
* a webhook or background job: until it succeeds, because nobody would retry it.

A command-line job has a connection of its own and waits as long as it needs to.
It gets ``RegistryBusy`` only when the database ends a deadlock.
"""

from __future__ import annotations

import functools
import math
import random
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, TypeVar

F = TypeVar("F", bound=Callable[..., Any])

# Shorter than PostgreSQL's one-second deadlock check, so that a server gives
# way to a long import before the database has to pick one of the two.
LOCK_WAIT_SECONDS = 0.5
REQUEST_SECONDS = 15.0
_FIRST_PAUSE = 0.1
_LONGEST_PAUSE = 2.0

# When the caller stops waiting, on the monotonic clock. None: not decided yet.
_until: ContextVar[float | None] = ContextVar("mira_registry_busy_until", default=None)


class RegistryBusy(Exception):
    """Another transaction holds a lock this one needs. This one was rolled back.

    Not a ``RegistryError``: an importer records that one as a bad item and goes
    on to the next, and the record would be lost.
    """

    def __init__(self) -> None:
        super().__init__("The registry is busy with another write. Try again in a moment.")


class Retry:
    """The pauses between attempts. ``wait`` is False once the caller's time is up."""

    def __init__(self, seconds: float = REQUEST_SECONDS) -> None:
        until = _until.get()
        self.until = time.monotonic() + seconds if until is None else until
        self._pause = _FIRST_PAUSE

    def wait(self) -> bool:
        pause = self._pause * random.uniform(0.75, 1.25)  # noqa: S311 - jitter
        if time.monotonic() + pause >= self.until:
            return False
        time.sleep(pause)
        self._pause = min(self._pause * 2, _LONGEST_PAUSE)
        return True


@contextmanager
def patience(seconds: float) -> Iterator[None]:
    """How long the writes inside may keep trying. An outer ``patience`` wins."""
    if _until.get() is not None:
        yield
        return
    token = _until.set(time.monotonic() + seconds)
    try:
        yield
    finally:
        _until.reset(token)


def wait_forever() -> None:
    """For this task or thread, and those it starts: keep trying until it works."""
    _until.set(math.inf)


def call(db: Any, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Run ``fn``, and run it again from its start whenever it meets a held lock.

    ``fn`` must be safe to repeat: one transaction, or several that each leave
    nothing to do once they have committed. Inside an open transaction it runs
    once, because only the outermost caller can start again.
    """
    if db.held_by_this_thread:
        return fn(*args, **kwargs)
    retry = Retry()
    while True:
        try:
            return fn(*args, **kwargs)
        except RegistryBusy:
            if not retry.wait():
                raise


def retried(seconds: float = REQUEST_SECONDS) -> Callable[[F], F]:
    """``call`` for a method of an object that has a ``db``."""

    def decorate(method: F) -> F:
        @functools.wraps(method)
        def run(self: Any, *args: Any, **kwargs: Any) -> Any:
            with patience(seconds):
                return call(self.db, method, self, *args, **kwargs)

        return run  # type: ignore[return-value]

    return decorate


def is_refused_lock(exc: BaseException, *, statement_limit: bool = False) -> bool:
    """Whether the database ended a lock wait or a deadlock with ``exc``.

    With ``statement_limit``, also a statement that ran past its time limit.
    """
    from mira.db import mysql

    state = getattr(exc, "sqlstate", None)
    if state in ("55P03", "40P01") or mysql.is_refused_lock(exc):
        return True
    return statement_limit and (state == "57014" or mysql.is_statement_timeout(exc))
