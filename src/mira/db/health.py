"""The database connection the ``/health`` probe runs ``SELECT 1`` on.

The probe used to open and close a new connection on every request. It now
keeps one connection of its own per database URL and reuses it, reconnecting
once when the server closed it while idle. It does not share the application
database's connection: a long query there would otherwise hold up the probe,
which runs on the event loop.
"""

from __future__ import annotations

import threading
from contextlib import contextmanager, suppress
from typing import Any

_lock = threading.Lock()
_connections: dict[str, Any] = {}


class _ProbeConnection:
    def __init__(self, url: str) -> None:
        self._url = url

    @contextmanager
    def cursor(self) -> Any:
        from mira.db.postgres import ReconnectingCursor, reconnect
        from mira.db.postgres import connect as open_connection

        with _lock:
            conn = _connections.get(self._url)
            if conn is None:
                conn = _connections[self._url] = open_connection(self._url)

            def refresh() -> Any:
                _connections.pop(self._url, None)
                fresh = reconnect(self._url, conn)
                _connections[self._url] = fresh
                return fresh

            try:
                with ReconnectingCursor(conn.cursor(), on_reconnect=refresh) as cur:
                    yield cur
            except BaseException:
                # A failed probe leaves no half-broken connection behind.
                broken = _connections.pop(self._url, None)
                if broken is not None:
                    with suppress(Exception):
                        broken.close()
                raise

    def close(self) -> None:
        """The probe connection is kept for the next request."""


def connect(db_url: str) -> Any:
    """The probe connection for ``db_url``. Its ``close()`` keeps it open."""
    return _ProbeConnection(db_url)


def reset() -> None:
    """Close every probe connection (tests, shutdown)."""
    with _lock:
        for conn in _connections.values():
            with suppress(Exception):
                conn.close()
        _connections.clear()
