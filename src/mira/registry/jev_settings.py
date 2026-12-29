"""Shared Jev settings and the process-local snapshot used by request paths."""

from __future__ import annotations

import asyncio
import logging
import os
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from pathlib import Path

from fastapi import FastAPI

from mira.db import naming
from mira.registry.db import RegistryDB
from mira.registry.sealed_setting import (
    ConcurrentUpdate,
    SealedSetting,
    Setting,
    WrappingUnavailable,
    wrapping_available,
)

__all__ = ["ConcurrentUpdate", "WrappingUnavailable", "wrapping_available"]

logger = logging.getLogger(__name__)
REFRESH_SECONDS = 15.0

MISSING_SECRET_MESSAGE = "Configure a server webhook secret, then enter the TypeSafe API key."
_REENTER_KEY_MESSAGE = "The saved Jev key could not be decrypted. Enter the TypeSafe API key again."

_sealed = SealedSetting("registry_jev_settings", b"kory-source/jev-settings/v1")

_read = _sealed.read
revision = _sealed.revision


class Settings:
    def __init__(self) -> None:
        self._current = Setting()
        # Serialize database reads and writes on this instance so an in-flight
        # refresh cannot overwrite a later save. Key lookups read only the snapshot.
        self._lock = threading.Lock()

    def key(self) -> str:
        return self._current.token

    def status(self) -> dict[str, bool | str]:
        current = self._current
        status: dict[str, bool | str] = {"enabled": bool(current.token)}
        if not wrapping_available():
            status["warning"] = MISSING_SECRET_MESSAGE
        elif current.unreadable:
            status["warning"] = _REENTER_KEY_MESSAGE
        return status

    def _remember(self, setting: Setting) -> None:
        if setting.unreadable and not self._current.unreadable:
            logger.warning("Could not decrypt the saved Jev key. Re-enter it in Settings.")
        self._current = setting

    def refresh(self, db: RegistryDB) -> None:
        with self._lock:
            self._remember(_read(db))

    def initialize(self, db: RegistryDB, legacy_file: Path) -> None:
        with self._lock:
            self._initialize(db, legacy_file)

    def _initialize(self, db: RegistryDB, legacy_file: Path) -> None:
        setting = _read(db)
        self._remember(setting)
        if setting.unreadable or (setting.revision is None and not wrapping_available()):
            return
        try:
            original = legacy_file.stat()
            token = legacy_file.read_text(encoding="ascii").strip()
        except (OSError, UnicodeError):
            return
        if not token:
            return
        if setting.revision is None:
            with db.transaction():
                db.execute(_sealed.insert_sql, (_sealed.encrypt(token, 1),))
            setting = _read(db)
            self._remember(setting)
        if setting.revision is not None and not setting.unreadable:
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

    def save(self, db: RegistryDB, token: str, expected_revision: int | None) -> None:
        with self._lock:
            self._remember(_sealed.save(db, token, expected_revision))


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


@naming.as_job("jev-settings")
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
