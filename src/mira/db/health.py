"""The database connection the ``/health`` probe runs ``SELECT 1`` on.

The probe opened and closed a new connection on every request. When the
application database already holds a connection to the same server, the probe
uses that one instead, through the cursor that reconnects once after an idle
drop, so a probe opens nothing new and closing it keeps the connection open.
When that database fell back to SQLite at startup or names another URL, a new
connection is opened as before.
"""

from __future__ import annotations

from typing import Any


class _SharedConnection:
    def __init__(self, app_db: Any) -> None:
        self._app_db = app_db

    def cursor(self) -> Any:
        return self._app_db.server_cursor()

    def close(self) -> None:
        """The connection belongs to the application database; it stays open."""


def connect(db_url: str) -> Any:
    """A connection to ``db_url`` for one probe. Its ``close()`` is always safe."""
    from mira.dashboard.api import _app_db

    if _app_db.server_url and _app_db.server_url == db_url:
        return _SharedConnection(_app_db)

    from mira.db.postgres import connect as open_connection

    return open_connection(db_url)
