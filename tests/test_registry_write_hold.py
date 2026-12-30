"""A writer that keeps working cannot hold its locks without limit."""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch

import psycopg
import pytest

from mira.registry import Actor, busy
from mira.registry import db as registry_db
from mira.registry.busy import RegistryBusy
from mira.registry.db import RegistryDB, WriteHeldTooLong
from mira.registry.migrations import ADVISORY_LOCK_KEY
from mira.registry.repository_scope import _OWNERSHIP_LOCK
from mira.registry.service import Registry
from tests import registry_policy as rp
from tests.server_db import SERVERS, fresh_database
from tests.test_decision_registry import claim
from tests.test_postgres_reconnect import _registry_db, _RegistryConnection

AGENT = Actor("agent", rp.READER_SUB, model="m")
_INSERT = "INSERT INTO registry_sync_state (source_system, stream) VALUES ('test', ?)"


@pytest.fixture(params=SERVERS)
def server(request) -> Iterator[SimpleNamespace]:
    with fresh_database(request.param) as url, rp.policy():
        reg = Registry(RegistryDB(url=url))
        reg.db.limit_lock_waits(busy.LOCK_WAIT_SECONDS)
        writer = reg.db.sibling()
        try:
            yield SimpleNamespace(kind=request.param, url=url, reg=reg, writer=writer)
        finally:
            writer.close_quietly()
            reg.db.close()


def _rows(db: RegistryDB) -> int:
    return db.execute("SELECT COUNT(*) FROM registry_sync_state WHERE source_system = 'test'")[0][0]


def test_a_long_writer_is_rolled_back_and_the_waiting_save_is_stored(
    server, monkeypatch, caplog
) -> None:
    monkeypatch.setattr(registry_db, "WRITE_HOLD_SECONDS", 2.0)
    holding = threading.Event()
    ended: list[BaseException] = []

    def write_on_and_on() -> None:
        try:
            with server.writer.transaction():
                server.writer.execute("SELECT pg_advisory_xact_lock(?)", (_OWNERSHIP_LOCK,))
                server.writer.execute(_INSERT, ("long",))
                holding.set()
                give_up = time.monotonic() + 20
                # Never idle, so only the limit on the whole hold can end it.
                while time.monotonic() < give_up:
                    server.writer.execute("SELECT 1")
                    time.sleep(0.05)
        except BaseException as exc:  # noqa: BLE001 - asserted below
            ended.append(exc)

    thread = threading.Thread(target=write_on_and_on, daemon=True)
    with caplog.at_level(logging.WARNING, registry_db.logger.name):
        thread.start()
        assert holding.wait(10)
        started = time.monotonic()
        stored = asyncio.run(server.reg.put_object(claim(title="waited"), AGENT))["object"]
        waited = time.monotonic() - started
        thread.join(10)

    assert not thread.is_alive()
    assert [type(exc) for exc in ended] == [WriteHeldTooLong]
    assert 1.0 < waited < 10.0
    assert server.reg.get(stored["id"])["title"] == "waited"
    assert _rows(server.reg.db) == 0
    assert "transaction passed" in caplog.text
    # The writer's connection serves its next write.
    with server.writer.transaction():
        server.writer.execute(_INSERT, ("next",))
    assert _rows(server.reg.db) == 1


def test_a_write_that_passes_the_limit_between_statements_does_not_commit(
    server, monkeypatch
) -> None:
    monkeypatch.setattr(registry_db, "WRITE_HOLD_SECONDS", 0.5)

    with pytest.raises(WriteHeldTooLong), server.writer.transaction():
        server.writer.execute(_INSERT, ("late",))
        time.sleep(1)

    assert _rows(server.reg.db) == 0


def test_one_long_statement_is_cancelled_at_the_limit(server, monkeypatch) -> None:
    if server.kind != "postgres":
        pytest.skip("PostgreSQL only: MySQL checks the limit between statements")
    monkeypatch.setattr(registry_db, "WRITE_HOLD_SECONDS", 1.0)
    started = time.monotonic()

    with pytest.raises(WriteHeldTooLong), server.writer.transaction():
        server.writer.execute("SELECT pg_sleep(15)")

    assert time.monotonic() - started < 10
    assert server.writer.execute("SELECT 1") == [(1,)]


def test_a_late_statement_gets_only_the_time_left(server, monkeypatch) -> None:
    if server.kind != "postgres":
        pytest.skip("PostgreSQL only: MySQL checks the limit between statements")
    monkeypatch.setattr(registry_db, "WRITE_HOLD_SECONDS", 4.0)
    started = time.monotonic()

    with pytest.raises(WriteHeldTooLong), server.writer.transaction():
        time.sleep(3)
        server.writer.execute("SELECT pg_sleep(15)")

    # A second full limit would end it after seven seconds.
    assert time.monotonic() - started < 6


def test_a_connection_lost_during_commit_is_not_reported_as_rolled_back(monkeypatch) -> None:
    monkeypatch.setattr(registry_db, "WRITE_HOLD_SECONDS", 0.2)

    class LostAtCommit(_RegistryConnection):
        broken = False

        @contextmanager
        def transaction(self):
            yield self
            time.sleep(0.4)
            self.broken = True
            raise psycopg.OperationalError("lost during commit")

    db, factory, _opened = _registry_db(LostAtCommit(1))

    with (
        patch("mira.db.postgres.connect", side_effect=factory),
        pytest.raises(psycopg.OperationalError, match="lost during commit"),
        db.transaction(),
    ):
        db.execute("SELECT 1")


def test_the_schema_lock_limit_does_not_carry_into_the_migrations(server) -> None:
    if server.kind != "postgres":
        pytest.skip("PostgreSQL only: MySQL lifts its limit on the connection")
    setting = "SELECT current_setting('lock_timeout')"

    with server.writer.transaction(bounded=False):
        before = server.writer.execute(setting)
        server.writer._lock_schema(ADVISORY_LOCK_KEY)
        assert server.writer.execute(setting) == before


def test_snapshots_and_unbounded_writes_have_no_limit(server, monkeypatch) -> None:
    monkeypatch.setattr(registry_db, "WRITE_HOLD_SECONDS", 0.2)

    with server.writer.transaction(bounded=False):
        server.writer.execute(_INSERT, ("migration",))
        time.sleep(0.5)
        server.writer.execute("SELECT 1")
    with server.writer.transaction(snapshot=True):
        time.sleep(0.5)
        assert _rows(server.writer) == 1


@pytest.mark.parametrize("kind", SERVERS)
def test_startup_gives_up_on_a_held_schema_lock(kind, monkeypatch) -> None:
    monkeypatch.setattr(registry_db, "SCHEMA_WAIT_SECONDS", 1.0)
    with fresh_database(kind) as url:
        first = RegistryDB(url=url)
        try:
            with first.transaction():
                first.execute("SELECT pg_advisory_xact_lock(?)", (ADVISORY_LOCK_KEY,))
                started = time.monotonic()
                outcome: list[BaseException] = []

                def start_another() -> None:
                    try:
                        RegistryDB(url=url).close()
                    except BaseException as exc:  # noqa: BLE001 - asserted below
                        outcome.append(exc)

                thread = threading.Thread(target=start_another, daemon=True)
                thread.start()
                thread.join(15)
                assert not thread.is_alive()
                assert [type(exc) for exc in outcome] == [RegistryBusy], repr(outcome)
                assert time.monotonic() - started < 10
            RegistryDB(url=url).close()
        finally:
            first.close()
