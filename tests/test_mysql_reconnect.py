"""MySQL connections survive a server that closed an idle session.

The adapter reconnects once on a lost connection outside a transaction,
applies the session settings again and retries the statement. It never
probes the connection before a query. The live test needs
``REGISTRY_TEST_MYSQL_URL``.
"""

from __future__ import annotations

import pytest

pymysql = pytest.importorskip("pymysql")

from mira.db import mysql  # noqa: E402

GONE = pymysql.err.OperationalError(2006, "MySQL server has gone away")


class _FakeCursor:
    def __init__(self, raw: _FakeRaw) -> None:
        self._raw = raw
        self.description = None
        self.rowcount = 0
        self.lastrowid = None
        self._rows: list[tuple] = []

    def execute(self, sql: str, args: object = None) -> None:
        raw = self._raw
        raw.executed.append(sql)
        if raw.fail_setup and sql == mysql.SESSION_SETUP[1]:
            raw.fail_setup = False
            raise pymysql.err.OperationalError(1231, "Variable can't be set")
        if raw.fail_next:
            raw.fail_next.pop(0)
            raw.open = False
            # A new error object each time, as PyMySQL raises.
            raise type(raw.failure)(*raw.failure.args)
        if sql.startswith("SELECT CONCAT("):
            self.description, self._rows = (("name",),), [("mira:k:lock",)]
        elif sql.startswith("SELECT GET_LOCK"):
            self.description, self._rows = (("got",),), [(1,)]
        elif sql.startswith("SELECT"):
            self.description, self._rows = (("v",),), [(1,)]
        else:
            self.description, self._rows = None, []
        self.rowcount = len(self._rows)

    def fetchone(self) -> tuple | None:
        return self._rows.pop(0) if self._rows else None

    def fetchall(self) -> list[tuple]:
        rows, self._rows = self._rows, []
        return rows

    def __enter__(self) -> _FakeCursor:
        return self

    def __exit__(self, *exc: object) -> None:
        pass


class _FakeRaw:
    def __init__(self) -> None:
        self.open = True
        self.executed: list[str] = []
        self.pings: list[bool] = []
        self.fail_next: list[bool] = []
        self.failure: BaseException = GONE
        self.fail_setup = False

    def cursor(self) -> _FakeCursor:
        return _FakeCursor(self)

    def ping(self, reconnect: bool = True) -> None:
        self.pings.append(reconnect)
        self.open = True

    def begin(self) -> None:
        self.executed.append("BEGIN")

    def commit(self) -> None:
        self.executed.append("COMMIT")

    def rollback(self) -> None:
        self.executed.append("ROLLBACK")

    def close(self) -> None:
        self.open = False


def _conn() -> tuple[mysql.MySQLConnection, _FakeRaw]:
    raw = _FakeRaw()
    return mysql.MySQLConnection(raw), raw


def test_lost_connection_reconnects_replays_session_and_retries() -> None:
    conn, raw = _conn()
    raw.fail_next = [True]
    cur = conn.execute("SELECT 1")
    assert cur.fetchone() == (1,)
    assert raw.pings == [True]
    after = raw.executed[1:]
    assert after[: len(mysql.SESSION_SETUP)] == list(mysql.SESSION_SETUP)
    assert any("PIPES_AS_CONCAT" in s for s in after)
    assert any("utf8mb4_0900_bin" in s for s in after)
    assert after[-1] == "SELECT 1"
    assert raw.executed.count("SELECT 1") == 2


def test_no_probe_before_queries() -> None:
    conn, raw = _conn()
    for _ in range(3):
        conn.execute("SELECT 1")
    assert raw.pings == []
    assert raw.executed == ["SELECT 1"] * 3


def test_only_one_retry() -> None:
    conn, raw = _conn()
    raw.fail_next = [True, True]
    with pytest.raises(pymysql.err.OperationalError):
        conn.execute("SELECT 1")
    assert raw.pings == [True]


def test_no_reconnect_inside_a_transaction() -> None:
    conn, raw = _conn()
    with pytest.raises(pymysql.err.OperationalError), conn.transaction():
        raw.fail_next = [True]
        conn.execute("SELECT 1")
    assert raw.pings == []


def test_no_reconnect_while_a_session_lock_is_held() -> None:
    conn, raw = _conn()
    (locked,) = conn.execute("SELECT pg_try_advisory_lock(%s)", (7,)).fetchone()
    assert locked is True
    raw.fail_next = [True]
    with pytest.raises(pymysql.err.OperationalError):
        conn.execute("SELECT 1")
    assert raw.pings == []


def test_a_tried_transaction_lock_ends_with_its_transaction() -> None:
    conn, raw = _conn()
    with conn.transaction():
        (locked,) = conn.execute("SELECT pg_try_advisory_xact_lock(%s)", (7,)).fetchone()
        assert locked is True
        assert len(conn._xact_locks) == 1
    assert conn._xact_locks == []
    # Unlike a session lock, it does not stop a later reconnect.
    raw.fail_next = [True]
    conn.execute("SELECT 1")
    assert raw.pings


def test_no_reconnect_after_close() -> None:
    conn, raw = _conn()
    conn.close()
    raw.fail_next = [True]
    with pytest.raises(pymysql.err.OperationalError):
        conn.execute("SELECT 1")
    assert raw.pings == []


def test_read_only_session_is_replayed() -> None:
    conn, raw = _conn()
    conn.execute("SET default_transaction_read_only = on")
    raw.executed.clear()
    raw.fail_next = [True]
    conn.execute("SELECT 1")
    assert raw.executed[-2:] == ["SET SESSION TRANSACTION READ ONLY", "SELECT 1"]


@pytest.mark.parametrize(
    "error",
    [
        pymysql.err.OperationalError(1213, "Deadlock found"),
        pymysql.err.OperationalError(1205, "Lock wait timeout exceeded"),
    ],
)
def test_deadlocks_and_lock_waits_are_not_retried(error: BaseException) -> None:
    conn, raw = _conn()
    raw.failure = error
    raw.fail_next = [True]
    with pytest.raises(pymysql.err.OperationalError):
        conn.execute("SELECT 1")
    assert raw.pings == []
    assert raw.executed == ["SELECT 1"]


def test_severed_session_on_a_live_server() -> None:
    """Kill the session from a second connection; the next query reconnects."""
    from tests.server_db import server_url

    url = server_url("mysql")
    if not url:
        pytest.skip("REGISTRY_TEST_MYSQL_URL not set")
    conn = mysql.connect(url)
    killer = mysql.connect(url)
    try:
        (session_id,) = conn.execute("SELECT CONNECTION_ID()").fetchone()
        with killer.raw.cursor() as cur:
            cur.execute(f"KILL {int(session_id)}")
        (new_id,) = conn.execute("SELECT CONNECTION_ID()").fetchone()
        assert new_id != session_id
        with conn.raw.cursor() as cur:
            cur.execute("SELECT @@sql_mode, @@collation_connection, @@time_zone")
            sql_mode, collation, tz = cur.fetchone()
        assert "PIPES_AS_CONCAT" in sql_mode
        assert collation == "utf8mb4_0900_bin"
        assert tz == "+00:00"
    finally:
        conn.close()
        killer.close()


def test_a_lost_session_lock_fails_once_then_reconnects() -> None:
    conn, raw = _conn()
    conn.execute("SELECT pg_try_advisory_lock(%s)", (7,))
    raw.fail_next = [True]
    with pytest.raises(pymysql.err.OperationalError) as lost:
        conn.execute("SELECT 1")
    assert mysql.refuses_reconnect(lost.value)
    assert raw.pings == []
    # The server released the lock with the session; later statements recover.
    raw.fail_next = [True]
    assert conn.execute("SELECT 1").fetchone() == (1,)
    assert raw.pings == [True]


def _wrapped(conn: mysql.MySQLConnection) -> tuple[object, list[int]]:
    from mira.db.postgres import ReconnectingCursor

    reopened: list[int] = []

    def reopen() -> mysql.MySQLConnection:
        reopened.append(1)
        return mysql.MySQLConnection(_FakeRaw())

    return ReconnectingCursor(conn.cursor(), on_reconnect=reopen), reopened


def test_outer_retry_does_not_reconnect_inside_a_transaction() -> None:
    conn, raw = _conn()
    cur, reopened = _wrapped(conn)
    with pytest.raises(pymysql.err.OperationalError), conn.transaction():
        raw.fail_next = [True]
        cur.execute("SELECT 1")
    assert reopened == []
    assert raw.pings == []


def test_outer_retry_does_not_reconnect_after_losing_a_session_lock() -> None:
    conn, raw = _conn()
    conn.execute("SELECT pg_try_advisory_lock(%s)", (7,))
    cur, reopened = _wrapped(conn)
    raw.fail_next = [True]
    with pytest.raises(pymysql.err.OperationalError):
        cur.execute("SELECT 1")
    assert reopened == []


def test_outer_retry_still_recovers_a_plain_idle_drop() -> None:
    conn, raw = _conn()
    cur, reopened = _wrapped(conn)
    raw.fail_next = [True, True]  # the adapter's own retry fails too
    cur.execute("SELECT 1")
    assert raw.pings == [True]
    assert reopened == [1]


def test_failed_session_replay_closes_the_new_socket() -> None:
    conn, raw = _conn()
    raw.fail_next = [True]
    raw.fail_setup = True
    with pytest.raises(pymysql.err.OperationalError):
        conn.execute("SELECT 1")
    assert raw.open is False
    # The next statement reconnects and replays every setting first.
    raw.executed.clear()
    raw.fail_next = [True]
    assert conn.execute("SELECT 1").fetchone() == (1,)
    assert raw.executed[1 : 1 + len(mysql.SESSION_SETUP)] == list(mysql.SESSION_SETUP)


@pytest.mark.parametrize("rollback", [False, True])
def test_review_queue_locks_mysql_until_transaction_ends(monkeypatch, rollback):
    from types import SimpleNamespace

    from mira.auto_review.store import AutoReviewStore

    conn, raw = _conn()
    monkeypatch.setattr(mysql, "connect", lambda url: conn)
    store = AutoReviewStore.__new__(AutoReviewStore)
    store._db = SimpleNamespace(_backend="mysql", _url="mysql://example")
    try:
        with store._queue_transaction("example", "project", 42) as cur:
            cur.execute("SELECT id FROM auto_review_requests WHERE pr_number = ?", (42,))
            if rollback:
                raise ValueError("abort reservation")
    except ValueError as exc:
        assert rollback and str(exc) == "abort reservation"
    assert raw.executed[0] == "BEGIN"
    assert raw.executed[1].startswith("SELECT CONCAT(")
    assert raw.executed[2] == "SELECT GET_LOCK(%s, -1)"
    assert raw.executed[3].endswith("pr_number = %s")
    assert raw.executed[4:] == ["ROLLBACK" if rollback else "COMMIT", "SELECT RELEASE_LOCK(%s)"]
    assert not any("pg_advisory" in sql or "hashtext" in sql for sql in raw.executed)
