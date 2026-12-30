"""Server database connections (PostgreSQL or MySQL) and stale-connection recovery.

``connect`` picks the driver from the URL scheme. MySQL connections come from
:mod:`mira.db.mysql` and accept the same SQL the Postgres branches send.
"""

from __future__ import annotations

import logging
import socket
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from typing import Any

from mira.db import naming
from mira.db.url import backend
from mira.tracing import datadog

logger = logging.getLogger(__name__)

# PostgreSQL ends a session that sits this long inside a transaction without
# sending a statement, which frees every lock the transaction holds. A client
# that stopped running would otherwise hold them until its socket is noticed.
IDLE_IN_TRANSACTION_SECONDS = 60


def connect(url: str, *, timeout: int | None = None, connect_timeout: int | None = None) -> Any:
    """Open a connection. ``timeout`` also limits MySQL's later reads and writes;
    ``connect_timeout`` limits only the connecting."""
    kind = backend(url)
    with datadog.span("mira.db.connect", tags={"mira.backend": kind}):
        if kind == "mysql":
            from mira.db import mysql

            if timeout is not None:
                return mysql.connect(url, timeout=timeout)
            if connect_timeout is not None:
                return mysql.connect(url, connect_timeout=connect_timeout)
            return mysql.connect(url)

        import psycopg

        limit = timeout if timeout is not None else connect_timeout
        kwargs: dict[str, Any] = {} if limit is None else {"connect_timeout": limit}
        started = time.monotonic()
        # Shown in ``pg_stat_activity`` and the server's log; wins over the URL's.
        kwargs["application_name"] = naming.connection_name()
        conn = psycopg.connect(url, autocommit=True, **kwargs)
        try:
            # One limit covers both. A connection made at its very end still
            # gets a second for the statement.
            left = None if limit is None else max(1.0, limit - (time.monotonic() - started))
            _limit_idle_transactions(conn, left)
        except BaseException:
            conn.close()
            raise
        return conn


def _limit_idle_transactions(conn: Any, seconds: float | None) -> None:
    """Set the idle-in-transaction limit of ``conn``'s session, within ``seconds``.

    Sent as a statement, not a startup option: a connection pooler may refuse one,
    and it would replace the options the URL already carries.
    """
    sock = None if seconds is None else pin_socket(conn)
    timer = None
    if sock is not None and seconds is not None:
        # A server that stops answering here must not outlast the caller's limit.
        timer = threading.Timer(seconds, _shut_down, (sock,))
        timer.daemon = True
        timer.start()
    try:
        conn.execute(f"SET idle_in_transaction_session_timeout = '{IDLE_IN_TRANSACTION_SECONDS}s'")
    finally:
        if timer is not None:
            timer.cancel()
            timer.join()
        if sock is not None:
            sock.close()


def _shut_down(sock: socket.socket) -> None:
    with suppress(OSError):
        sock.shutdown(socket.SHUT_RDWR)


def pin_socket(conn: Any) -> socket.socket | None:
    """A duplicate of ``conn``'s socket, or None when the connection is closed.

    Another thread can shut it down to make a stalled call on ``conn`` fail; the
    connection object itself is not safe to close while a thread uses it. Only
    the thread that uses ``conn`` may call this, so the descriptor is still its own.
    """
    try:
        raw = getattr(conn, "raw", None)
        fd = conn.fileno() if raw is None else raw._sock.fileno()
        return socket.fromfd(fd, socket.AF_INET, socket.SOCK_STREAM)
    except Exception:
        return None


def reconnect(url: str, conn: Any | None, *, connect_timeout: int | None = None) -> Any:
    """Close a stale handle and open a fresh connection."""
    logger.warning("Database connection stale, reconnecting")
    with datadog.span("mira.db.reconnect"):
        if conn is not None:
            with suppress(Exception):
                conn.close()
        return (
            connect(url)
            if connect_timeout is None
            else connect(url, connect_timeout=connect_timeout)
        )


def shut_down_after(conn: Any, seconds: float) -> Callable[[], None]:
    """End any call on ``conn`` that still waits for the server after ``seconds``.

    A server's own statement limit does not end the wait for an answer that never comes.
    Returns how to call it off. The connection is of no more use once it was shut down.
    """
    sock = pin_socket(conn)
    if sock is None:
        return lambda: None
    timer = threading.Timer(max(0.0, seconds), _shut_down, (sock,))
    timer.daemon = True
    timer.start()

    def call_off() -> None:
        timer.cancel()
        timer.join()
        sock.close()

    return call_off


def is_lost_connection(exc: BaseException) -> bool:
    """True when ``exc`` means the server connection is gone and a reconnect may help.

    Postgres keeps its existing rule (any ``OperationalError``), except for a
    refused lock, a deadlock and a cancelled statement: those leave the
    connection in working order. MySQL retries
    only lost-connection errors, never a deadlock or lock-wait timeout, and
    never one the connection refused to recover from (inside a transaction or
    while it held a session lock).
    """
    try:
        import psycopg
    except ImportError:  # pragma: no cover - MySQL-only install
        psycopg = None  # type: ignore[assignment]
    if psycopg is not None and isinstance(exc, psycopg.OperationalError):
        return exc.sqlstate not in ("55P03", "40P01", "57014")
    from mira.db import mysql

    return mysql.is_lost_connection(exc) and not mysql.refuses_reconnect(exc)


class ReconnectingCursor:
    """Cursor wrapper that reconnects once when the connection was lost."""

    def __init__(
        self,
        cur: Any,
        *,
        on_reconnect: Callable[[], Any],
    ) -> None:
        self._cur = cur
        self._on_reconnect = on_reconnect

    def _retry(self, method: str, *args: Any, **kwargs: Any) -> Any:
        datadog.connection_wait(self._cur)
        try:
            return getattr(self._cur, method)(*args, **kwargs)
        except Exception as exc:
            if not is_lost_connection(exc):
                raise
            self._cur = self._on_reconnect().cursor()
            return getattr(self._cur, method)(*args, **kwargs)

    def execute(self, *args: Any, **kwargs: Any) -> Any:
        return self._retry("execute", *args, **kwargs)

    def fetchone(self, *args: Any, **kwargs: Any) -> Any:
        return self._cur.fetchone(*args, **kwargs)

    def fetchall(self, *args: Any, **kwargs: Any) -> Any:
        return self._cur.fetchall(*args, **kwargs)

    def fetchmany(self, *args: Any, **kwargs: Any) -> Any:
        return self._cur.fetchmany(*args, **kwargs)

    def executemany(self, *args: Any, **kwargs: Any) -> Any:
        return self._retry("executemany", *args, **kwargs)

    def close(self) -> None:
        self._cur.close()

    def __enter__(self) -> ReconnectingCursor:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._cur, name)
