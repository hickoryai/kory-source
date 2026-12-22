"""Database-backed Jev settings. Use only synthetic keys."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, contextmanager
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mira.registry import install, jev, jev_settings, mcp
from mira.registry.db import RegistryDB
from mira.registry.model import RegistryError
from tests.server_db import BACKENDS, fresh_database

pytestmark = pytest.mark.usefixtures("jev_wrapping_secret")


@pytest.fixture(params=BACKENDS)
def connect(request, tmp_path):
    with ExitStack() as stack:
        location = (
            {"path": str(tmp_path / "registry.db")}
            if request.param == "sqlite"
            else {"url": stack.enter_context(fresh_database(request.param))}
        )

        def open_db():
            return stack.enter_context(closing(RegistryDB(**location)))

        yield open_db, location


def test_registry_lifespan_loads_jev_before_serving(monkeypatch, tmp_path):
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    legacy = tmp_path / ".jev-key"
    legacy.write_text("startup-example", encoding="ascii")
    with closing(RegistryDB(path=str(tmp_path / "registry.db"))) as db:
        monkeypatch.setattr(jev_settings, "settings", jev_settings.Settings())
        monkeypatch.setattr(jev_settings, "database", lambda: db)
        app = FastAPI()
        install(app)
        with TestClient(app):
            assert jev.key() == "startup-example"
            assert not legacy.exists()
        assert jev_settings.revision(db) == 1


def test_legacy_startups_race_and_disable_blocks_a_stale_file(connect, tmp_path):
    open_db, _ = connect
    first, second = open_db(), open_db()
    paths = [tmp_path / name / ".jev-key" for name in ("first", "second")]
    for i, path in enumerate(paths):
        path.parent.mkdir()
        path.write_text(f"legacy-{i}\n", encoding="ascii")
    ready = threading.Barrier(2)

    def start(db, path):
        settings = jev_settings.Settings()
        ready.wait(timeout=5)
        settings.initialize(db, path)
        assert not path.exists()
        return settings.key()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(start, (first, second), paths))
    assert results[0] == results[1]
    assert results[0] in {"legacy-0", "legacy-1"}
    assert jev_settings.revision(first) == 1

    settings = jev_settings.Settings()
    settings.save(first, "", 1)
    paths[0].write_text("stale-key", encoding="ascii")
    replacement = jev_settings.Settings()
    replacement.initialize(second, paths[0])
    assert not replacement.key()
    assert not paths[0].exists()
    assert jev_settings.revision(second) == 2


def test_legacy_file_survives_failed_write_and_failed_commit_confirmation(
    monkeypatch, tmp_path, caplog
):
    legacy = tmp_path / ".jev-key"
    legacy.write_text("legacy-example", encoding="ascii")
    with closing(RegistryDB(path=str(tmp_path / "registry.db"))) as db:
        settings = jev_settings.Settings()
        monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
        monkeypatch.setattr(jev_settings, "database", lambda: db)
        monkeypatch.setattr(jev_settings, "settings", settings)

        def fail(*args):
            raise RuntimeError("legacy-example")

        with monkeypatch.context() as patch:
            patch.setattr(db, "execute", fail)
            assert not jev_settings.load(initialize=True)
        assert legacy.exists() and not settings.key()
        assert jev_settings.revision(db) is None

        read = jev_settings._read

        def fail_after_commit(db):
            setting = read(db)
            if setting.revision:
                fail()
            return setting

        with monkeypatch.context() as patch:
            patch.setattr(jev_settings, "_read", fail_after_commit)
            assert not jev_settings.load(initialize=True)
        assert legacy.exists() and not settings.key()
        assert jev_settings.revision(db) == 1

        assert jev_settings.load(initialize=True)
        assert not legacy.exists()
        assert settings.key() == "legacy-example"
        assert "legacy-example" not in caplog.text


def test_fresh_process_reads_shared_settings_with_empty_index_dir(connect, tmp_path):
    open_db, location = connect
    first = open_db()
    writer = jev_settings.Settings()
    writer.save(first, "saved-example", None)
    empty_index = tmp_path / "empty-index"
    empty_index.mkdir()
    subprocess.run(
        [
            sys.executable,
            "-c",
            "import os; from pathlib import Path; from mira.registry import jev, jev_settings; "
            "from mira.registry.db import RegistryDB; "
            "db = RegistryDB(url=os.environ.get('JEV_TEST_DB_URL'), "
            "path=os.environ.get('JEV_TEST_DB_PATH')); "
            "jev_settings.settings.initialize(db, Path(os.environ['MIRA_INDEX_DIR']) / '.jev-key'); "
            "assert jev.key() == 'saved-example'; db.close()",
        ],
        env={
            **os.environ,
            "MIRA_INDEX_DIR": str(empty_index),
            **{f"JEV_TEST_DB_{name.upper()}": value for name, value in location.items()},
        },
        check=True,
        timeout=30,
    )
    assert not list(empty_index.iterdir())


async def test_polling_keeps_previous_value_on_failure_and_invalidates_cursors(
    connect, monkeypatch, caplog
):
    open_db, _ = connect
    writer_db, reader_db = open_db(), open_db()
    writer, replica = jev_settings.Settings(), jev_settings.Settings()
    writer.save(writer_db, "first-example", None)
    replica.refresh(reader_db)
    monkeypatch.setattr(jev_settings, "settings", replica)
    monkeypatch.setattr(jev_settings, "REFRESH_SECONDS", 0)
    assert jev.key() == "first-example"
    cursor = mcp._encode_cursor(1, "filter", "a" * 64, ["decision"])
    assert mcp._decode_cursor(cursor, "filter")[2] == ["decision"]

    writer.save(writer_db, "second-example", 1)
    assert replica.key() == "first-example"

    def unavailable():
        raise RuntimeError("sensitive synthetic value")

    monkeypatch.setattr(jev_settings, "database", unavailable)
    assert not jev_settings.load(initialize=False)
    assert replica.key() == "first-example"
    assert "sensitive synthetic value" not in caplog.text

    monkeypatch.setattr(jev_settings, "database", lambda: reader_db)
    refresh = asyncio.create_task(jev_settings.refresh_forever(True))
    try:
        async with asyncio.timeout(5):
            while replica.key() != "second-example":
                await asyncio.sleep(0.01)
        with pytest.raises(RegistryError, match="restart without a cursor"):
            mcp._decode_cursor(cursor, "filter")
        cursor = mcp._encode_cursor(1, "filter", "a" * 64, ["decision"])
        writer.save(writer_db, "", 2)
        async with asyncio.timeout(5):
            while replica.key():
                await asyncio.sleep(0.01)
        with pytest.raises(RegistryError, match="restart without a cursor"):
            mcp._decode_cursor(cursor, "filter")
    finally:
        refresh.cancel()
        with pytest.raises(asyncio.CancelledError):
            await refresh


def test_stale_inflight_refresh_cannot_undo_a_committed_save(connect, monkeypatch):
    open_db, _ = connect
    writer_db, reader_db = open_db(), open_db()
    settings = jev_settings.Settings()
    settings.save(writer_db, "first-example", None)
    read = jev_settings._read
    started, release = threading.Event(), threading.Event()

    def delayed(db):
        snapshot = read(db)
        started.set()
        assert release.wait(5)
        return snapshot

    monkeypatch.setattr(jev_settings, "_read", delayed)
    with ThreadPoolExecutor(max_workers=2) as pool:
        refresh = pool.submit(settings.refresh, reader_db)
        try:
            assert started.wait(5)
            save = pool.submit(settings.save, writer_db, "second-example", 1)
            assert settings.key() == "first-example"
        finally:
            release.set()
        refresh.result(timeout=5)
        save.result(timeout=5)
    assert settings.key() == "second-example"


@contextmanager
def _table_writer(db):
    with db.transaction():
        if not db.postgres:
            yield db
            return
        role = f"jev_test_{uuid4().hex}"
        db.execute(f"CREATE ROLE {role}")
        db.execute(f"GRANT SELECT, UPDATE ON registry_jev_settings TO {role}")
        db.execute(f"SET LOCAL ROLE {role}")
        yield db
        db.execute("RESET ROLE")
        db.execute(f"REVOKE ALL ON registry_jev_settings FROM {role}")
        db.execute(f"DROP ROLE {role}")


@pytest.mark.parametrize("alter", ["plaintext", "ciphertext", "revision", "null"])
def test_table_writer_cannot_replace_a_key(connect, caplog, alter):
    open_db, _ = connect
    service, writer = open_db(), open_db()
    settings = jev_settings.Settings()
    settings.save(service, "owner-example", None)
    with _table_writer(writer):
        [(stored,)] = writer.execute(
            "SELECT encrypted_token FROM registry_jev_settings WHERE id = 1"
        )
        assert stored.startswith("v1:") and "owner-example" not in stored
        if alter == "revision":
            writer.execute("UPDATE registry_jev_settings SET revision = 2 WHERE id = 1")
        else:
            replacement = {
                "plaintext": "forged-example",
                "ciphertext": stored[:3] + ("A" if stored[3] != "A" else "B") + stored[4:],
                "null": None,
            }[alter]
            writer.execute(
                "UPDATE registry_jev_settings SET encrypted_token = ? WHERE id = 1", (replacement,)
            )
    settings.refresh(service)
    settings.refresh(service)
    assert not settings.key()
    assert "enter the typesafe api key again" in str(settings.status()["warning"]).lower()
    assert caplog.text.count("Could not decrypt the saved Jev key.") == 1
    assert all(
        value not in caplog.text + str(settings.status())
        for value in (stored, "owner-example", "forged-example", "synthetic-jev-wrapper")
    )

    settings.save(service, "replacement-example", jev_settings.revision(service))
    settings.refresh(service)
    assert settings.key() == "replacement-example"
    assert settings.status() == {"enabled": True}


def test_changed_runtime_secret_disables_jev_and_preserves_a_legacy_file(
    connect, tmp_path, monkeypatch, caplog
):
    open_db, _ = connect
    writer_db, reader_db = open_db(), open_db()
    settings = jev_settings.Settings()
    settings.save(writer_db, "original-example", None)
    legacy = tmp_path / ".jev-key"
    legacy.write_text("legacy-example", encoding="ascii")
    monkeypatch.setenv("MIRA_WEBHOOK_SECRET", "synthetic-rotated-wrapper")

    replica = jev_settings.Settings()
    replica.initialize(reader_db, legacy)
    replica.refresh(reader_db)
    settings.refresh(writer_db)
    for instance in (replica, settings):
        assert not instance.key()
        assert "enter the typesafe api key again" in str(instance.status()["warning"]).lower()
    assert legacy.exists()
    assert "synthetic-rotated-wrapper" not in caplog.text
    assert jev_settings.revision(reader_db) == 1


def test_no_service_secret_preserves_the_legacy_file_and_cannot_store_plaintext(
    connect, tmp_path, monkeypatch
):
    open_db, _ = connect
    db = open_db()
    legacy = tmp_path / ".jev-key"
    legacy.write_text("legacy-example", encoding="ascii")
    monkeypatch.delenv("MIRA_WEBHOOK_SECRET")

    settings = jev_settings.Settings()
    settings.initialize(db, legacy)
    assert legacy.exists()
    assert settings.status() == {
        "enabled": False,
        "warning": jev_settings.MISSING_SECRET_MESSAGE,
    }
    with pytest.raises(jev_settings.WrappingUnavailable):
        settings.save(db, "new-example", None)
    assert jev_settings.revision(db) is None
