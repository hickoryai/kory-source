"""One run at a time for an operator command, across processes.

The lock is a private row of ``registry_sync_state``, written with the same
compare-and-set as the import cursors. Its value is ``<owner>@<expiry epoch>``; empty is
free. A run that crashed leaves a lock that expires, and one later run takes it over.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

from mira.registry import imports

LOCK_MIN_TTL = 15 * 60.0


def _lock_stream(corpus: str) -> str:
    return f"{corpus}:run_lock"


def lock_ttl(timeout: float) -> float:
    """How long a lock outlives its last renewal: 15 minutes or 3x the timeout."""
    return max(LOCK_MIN_TTL, 3 * timeout)


def _lock_expiry(value: str) -> float:
    """A value this module did not write counts as expired, so it cannot wedge runs."""
    try:
        return float(value.rpartition("@")[2])
    except ValueError:
        return 0.0


class RunLock:
    """Every write is a compare-and-set against the value this run last saw, so of
    two runs that find the same free or expired lock, only one takes it.

    ``held`` makes the error for a lock that another run holds or took over.
    """

    def __init__(
        self, registry: Any, source: str, corpus: str, ttl: float, *, held: Callable[[], Exception]
    ) -> None:
        self.registry = registry
        self.source = source
        self.corpus = corpus
        self.ttl = ttl
        self.owner = uuid.uuid4().hex
        self.held = ""
        self._refused = held

    def _set(self, expected: str, value: str) -> bool:
        return imports.record_cursor(
            self.registry,
            self.source,
            _lock_stream(self.corpus),
            watermark=self.registry.clock(),
            cursor=value,
            expected_cursor=expected,
        )

    def _value(self) -> str:
        return f"{self.owner}@{self.registry.clock() + self.ttl:.3f}"

    def claim(self) -> None:
        streams = imports.read_cursors(self.registry, self.source)
        current = streams.get(_lock_stream(self.corpus), {}).get("cursor", "")
        if current and _lock_expiry(current) > self.registry.clock():
            raise self._refused()
        value = self._value()
        if not self._set(current, value):
            raise self._refused()
        self.held = value

    def renew(self) -> None:
        """Before each model call; a run whose lock was taken over stops for good."""
        value = self._value()
        # Without ``held`` it was lost, and a lock that is free again is not this run's.
        if not self.held or not self._set(self.held, value):
            self.held = ""
            raise self._refused()
        self.held = value

    @contextmanager
    def fenced(self) -> Iterator[None]:
        """One transaction that commits only while this run still holds the lock."""
        before = self.held
        try:
            with self.registry.db.transaction():
                self.renew()
                yield
        except BaseException:
            # The renewal was rolled back with the rest, so the stored value is the old one.
            self.held = self.held and before
            raise

    def release(self) -> None:
        if self.held and self._set(self.held, ""):
            self.held = ""
