"""A lock holder can be found: connections are named and write transactions logged."""

from __future__ import annotations

import logging
import re
import sys
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mira.dashboard.route_timing import JobMiddleware
from mira.db import mysql, naming, write_log
from mira.db.postgres import connect
from mira.db.write_log import write_transaction
from mira.registry.db import RegistryDB
from tests.server_db import SERVERS, fresh_database

SHOWN = "SELECT current_setting('application_name')"
WRITE_LOG = "mira.db.write_log"


@pytest.fixture(params=SERVERS[:1])
def postgres_url(request):
    with fresh_database(request.param) as url:
        yield url


def _lines(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == WRITE_LOG]


def test_the_name_says_process_and_job(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["/usr/bin/mira", "serve", "--port", "8000"])
    with naming.job("conflict-recheck"):
        assert naming.connection_name() == "kory:serve:conflict-recheck"
    with naming.job("x" * 100):
        assert len(naming.connection_name()) == 63


@pytest.mark.parametrize(
    ("argv", "process"),
    [
        (["/site-packages/mira/__main__.py", "serve"], "serve"),
        (["/site-packages/tool/__main__.py", "check"], "tool"),
        (["-c"], "python"),
    ],
)
def test_the_process_is_named_however_it_was_started(monkeypatch, argv, process):
    monkeypatch.setattr(sys, "argv", argv)
    assert naming.process_name() == process


def test_a_request_is_named_by_its_route_and_never_its_path():
    app = FastAPI()
    app.add_middleware(JobMiddleware)

    @app.get("/items/{item_id}")
    def item(item_id: str) -> str:
        return naming.current_job()

    client = TestClient(app)
    assert client.get("/items/ABC-123").json() == "GET /items/{item_id}"


def test_a_connection_and_its_write_transaction_are_named(postgres_url):
    with naming.job("registry-jobs"):
        db = RegistryDB(url=postgres_url)
    try:
        opened_as = db.execute(SHOWN)[0][0]
        assert opened_as.endswith(":registry-jobs")
        for bounded in (True, False):
            with naming.job("conflict-recheck"), db.transaction(bounded=bounded):
                assert db.execute(SHOWN)[0][0].endswith(":conflict-recheck")
            assert db.execute(SHOWN)[0][0] == opened_as
    finally:
        db.close()


def test_a_name_in_the_url_does_not_replace_the_job(postgres_url):
    separator = "&" if "?" in postgres_url else "?"
    with naming.job("registry-jobs"):
        conn = connect(f"{postgres_url}{separator}application_name=shared")
    try:
        assert conn.execute(SHOWN).fetchone()[0].endswith(":registry-jobs")
    finally:
        conn.close()


def test_a_mysql_connection_carries_the_name(monkeypatch):
    import pymysql

    seen: dict = {}

    def refuse(**kwargs):
        seen.update(kwargs)
        raise OSError("no server")

    monkeypatch.setattr(pymysql, "connect", refuse)
    with naming.job("search-words"), pytest.raises(OSError):
        mysql.connect("mysql://user@localhost/registry")
    assert seen["program_name"].endswith(":search-words")


@pytest.mark.parametrize("server", SERVERS)
def test_a_write_transaction_logs_when_it_opens_and_ends(server, caplog):
    with fresh_database(server) as url:
        db = RegistryDB(url=url)
        try:
            caplog.set_level(logging.INFO, logger=WRITE_LOG)
            with naming.job("conflict-recheck"), db.transaction(), db.transaction():
                db.execute("SELECT 1")
            opened, ended = _lines(caplog)
            ids = re.fullmatch(
                r"write opened (txn=\d+-\d+ db_session=\d+ job=conflict-recheck)", opened
            )
            assert ids
            assert re.fullmatch(
                rf"write ended {ids[1]} seconds=\d+\.\d{{3}} result=committed", ended
            )

            caplog.clear()
            with pytest.raises(RuntimeError), db.transaction():
                raise RuntimeError("a value that must not be logged")
            assert _lines(caplog)[1].endswith("result=rolled_back")
            assert "must not be logged" not in caplog.text

            caplog.clear()
            with db.transaction(snapshot=True):
                db.execute("SELECT 1")
            db.execute("SELECT 1")
            assert _lines(caplog) == []
        finally:
            db.close()


def test_other_stores_log_their_write_transactions(postgres_url, caplog):
    caplog.set_level(logging.INFO, logger=WRITE_LOG)
    conn = connect(postgres_url)
    try:
        with naming.job("api-review"), write_transaction(conn):
            assert conn.execute(SHOWN).fetchone()[0].endswith(":api-review")
    finally:
        conn.close()
    opened, ended = _lines(caplog)
    assert "job=api-review" in opened and ended.endswith("result=committed")


@pytest.mark.parametrize(("value", "lines"), [("off", 0), ("0", 0), (" No ", 0), ("", 2)])
def test_the_write_lines_have_a_switch(monkeypatch, caplog, value, lines):
    monkeypatch.setenv(write_log.LOG_SWITCH, value)
    conn = SimpleNamespace(info=SimpleNamespace(backend_pid=7))
    with caplog.at_level(logging.INFO, logger=WRITE_LOG):
        write_log.WriteLog(conn).ended("committed")
    assert len(_lines(caplog)) == lines
