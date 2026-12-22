"""Shared Jev settings and the process-local snapshot used by request paths."""

from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path

from fastapi import FastAPI

from mira.registry.db import RegistryDB

logger = logging.getLogger(__name__)
REFRESH_SECONDS = 15.0

_INSERT = (
    "INSERT INTO registry_jev_settings (id, token, revision) VALUES (1, ?, 1) "
    "ON CONFLICT (id) DO NOTHING"
)


@dataclass(frozen=True)
class _Setting:
    revision: int = 0
    token: str = field(default="", repr=False)


def _read(db: RegistryDB) -> _Setting:
    with db.reader(deadline=time.monotonic() + 3) as reader:
        rows = reader.execute("SELECT revision, token FROM registry_jev_settings WHERE id = 1")
    if rows:
        revision, token = rows[0]
        return _Setting(revision, token or "")
    return _Setting()


def revision(db: RegistryDB) -> int:
    return _read(db).revision


class ConcurrentUpdate(Exception):
    """Another writer committed since the admin began the update."""


class Settings:
    def __init__(self) -> None:
        self._current = _Setting()
        self._lock = threading.Lock()

    def key(self) -> str:
        return self._current.token

    def _remember(self, setting: _Setting) -> None:
        with self._lock:
            if setting.revision > self._current.revision:
                self._current = setting

    def refresh(self, db: RegistryDB) -> None:
        self._remember(_read(db))

    def initialize(self, db: RegistryDB, legacy_file: Path) -> None:
        setting = _read(db)
        self._remember(setting)
        try:
            original = legacy_file.stat()
            token = legacy_file.read_text(encoding="ascii").strip()
        except (OSError, UnicodeError):
            return
        if not token:
            return
        if not setting.revision:
            with db.transaction():
                db.execute(_INSERT, (token,))
            setting = _read(db)
            self._remember(setting)
        if setting.revision:
            try:
                # Leave a file replaced by an older instance during startup alone.
                current = legacy_file.stat()
                if (
                    os.path.samestat(original, current)
                    and original.st_ctime_ns == current.st_ctime_ns
                ):
                    legacy_file.unlink(missing_ok=True)
            except FileNotFoundError:
                pass  # Another instance may have removed the same file.
            except OSError:
                logger.warning("Could not remove the legacy Jev settings file.")

    def save(self, db: RegistryDB, token: str, expected_revision: int) -> None:
        with db.transaction():
            if expected_revision == 0:
                changed = db.execute_rowcount(_INSERT, (token or None,))
            else:
                changed = db.execute_rowcount(
                    "UPDATE registry_jev_settings SET token = ?, revision = revision + 1 "
                    "WHERE id = 1 AND revision = ?",
                    (token or None, expected_revision),
                )
            if changed != 1:
                raise ConcurrentUpdate
        self._remember(_Setting(expected_revision + 1, token))


settings = Settings()


def database() -> RegistryDB:
    from mira.registry import get_registry

    registry = get_registry()
    assert registry is not None
    return registry.db


def load(*, initialize: bool) -> bool:
    try:
        db = database()
        if initialize:
            index_dir = Path(os.environ.get("MIRA_INDEX_DIR", "/data/indexes"))
            settings.initialize(db, index_dir / ".jev-key")
        else:
            settings.refresh(db)
    except Exception:
        # Driver exceptions can contain SQL parameters or connection credentials.
        logger.warning("Could not load Jev settings from the registry database.")
        return False
    return True


async def refresh_forever(initialized: bool) -> None:
    while True:
        await asyncio.sleep(REFRESH_SECONDS)
        loaded = await asyncio.to_thread(load, initialize=not initialized)
        initialized = initialized or loaded


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    initialized = await asyncio.to_thread(load, initialize=True)
    task = asyncio.create_task(refresh_forever(initialized))
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
