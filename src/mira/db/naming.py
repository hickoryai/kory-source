"""Which process and job a database connection or write belongs to.

A lock holder is only findable when the database and the logs can name it. A
job label is a route pattern, a tool name or a fixed word, never a filled-in
path or anything a caller typed, so no key or person id reaches a connection
name or a log line.
"""

from __future__ import annotations

import re
import sys
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from pathlib import Path
from typing import Any

# PostgreSQL keeps 63 bytes of ``application_name``.
_NAME_BYTES = 63
_PREFIX = "kory"
_UNSAFE = re.compile(r"[^A-Za-z0-9_./{}: -]")
_COMMAND = re.compile(r"[a-z][a-z-]{0,30}")

# A callable is read when the label is needed: a request's route is matched only
# after the middleware that set it has passed the request on.
_job: ContextVar[str | Callable[[], str] | None] = ContextVar("mira_db_job", default=None)


def process_name() -> str:
    """``serve``, ``worker`` or whatever else started this process."""
    path = Path(sys.argv[0] if sys.argv else "")
    # ``python -m package`` runs the package's ``__main__.py``.
    program = path.parent.name if path.stem == "__main__" else path.stem
    if program.startswith("-"):  # ``python -c`` and ``python -m`` before it runs.
        program = ""
    if program == "mira" and len(sys.argv) > 1 and _COMMAND.fullmatch(sys.argv[1]):
        return sys.argv[1]
    return _UNSAFE.sub("", program).strip() or "python"


def current_job() -> str:
    """The job of this context, else the name of this thread."""
    job = _job.get()
    if callable(job):
        job = job()
    if not job:
        thread = threading.current_thread()
        job = "main" if thread is threading.main_thread() else thread.name
    return _UNSAFE.sub("_", job)


def connection_name() -> str:
    """What the database shows for a connection, or a transaction, opened now."""
    return f"{_PREFIX}:{process_name()}:{current_job()}"[:_NAME_BYTES]


@contextmanager
def job(label: str | Callable[[], str]) -> Iterator[None]:
    """Label the database work of this block, and of tasks started in it."""
    token = _job.set(label)
    try:
        yield
    finally:
        _job.reset(token)


def as_job(label: str) -> Callable[[Any], Any]:
    """``job`` around a coroutine function: a background loop."""

    def wrap(function: Any) -> Any:
        @wraps(function)
        async def run(*args: Any, **kwargs: Any) -> Any:
            with job(label):
                return await function(*args, **kwargs)

        return run

    return wrap
