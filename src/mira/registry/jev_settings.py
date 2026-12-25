"""Shared Jev settings and the process-local snapshot used by request paths."""

from __future__ import annotations

import asyncio
import base64
import logging
import os
import threading
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from fastapi import FastAPI

from mira.db import naming
from mira.registry.db import RegistryDB

logger = logging.getLogger(__name__)
REFRESH_SECONDS = 15.0

_WRAPPING_CONTEXT = b"kory-source/jev-settings/v1"
_NONCE_BYTES = 12
_WEBHOOK_SECRETS = (
    "MIRA_WEBHOOK_SECRET",
    "MIRA_FORGEJO_WEBHOOK_SECRET",
    "MIRA_GITLAB_WEBHOOK_SECRET",
)
MISSING_SECRET_MESSAGE = "Configure a server webhook secret, then enter the TypeSafe API key."
_REENTER_KEY_MESSAGE = "The saved Jev key could not be decrypted. Enter the TypeSafe API key again."

_INSERT = (
    "INSERT INTO registry_jev_settings (id, encrypted_token, revision) VALUES (1, ?, 1) "
    "ON CONFLICT (id) DO NOTHING"
)


@dataclass(frozen=True)
class _Setting:
    revision: int | None = None
    token: str = field(default="", repr=False)
    unreadable: bool = False


def wrapping_available() -> bool:
    return bool(_wrapping_secret())


def _wrapping_secret() -> str:
    for name in _WEBHOOK_SECRETS:
        value = os.environ.get(name, "")
        if value and not value.isspace():
            return value
    return ""


def _cipher() -> AESGCM:
    secret = _wrapping_secret()
    if not secret:
        raise WrappingUnavailable
    key = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=_WRAPPING_CONTEXT).derive(
        secret.encode()
    )
    return AESGCM(key)


def _associated_data(revision: int) -> bytes:
    return f"registry_jev_settings:1:{revision}".encode("ascii")


def _encrypt(token: str, revision: int) -> str:
    nonce = os.urandom(_NONCE_BYTES)
    encrypted = _cipher().encrypt(nonce, token.encode("ascii"), _associated_data(revision))
    return "v1:" + base64.b64encode(nonce + encrypted).decode("ascii")


def _read(db: RegistryDB) -> _Setting:
    with db.reader(deadline=time.monotonic() + 3) as reader:
        rows = reader.execute(
            "SELECT revision, encrypted_token FROM registry_jev_settings WHERE id = 1"
        )
    if not rows:
        return _Setting()
    rev, stored = rows[0]
    if stored is None and not wrapping_available():
        return _Setting(rev)  # A disabled setting saved without a wrapping secret.
    try:
        if not isinstance(stored, str) or not stored.startswith("v1:"):
            raise ValueError("Unknown Jev settings format")
        payload = base64.b64decode(stored[3:], validate=True)
        token = (
            _cipher()
            .decrypt(payload[:_NONCE_BYTES], payload[_NONCE_BYTES:], _associated_data(rev))
            .decode("ascii")
        )
    except (ValueError, InvalidTag, WrappingUnavailable):
        return _Setting(rev, unreadable=True)
    return _Setting(rev, token)


def revision(db: RegistryDB) -> int | None:
    with db.reader(deadline=time.monotonic() + 3) as reader:
        rows = reader.execute("SELECT revision FROM registry_jev_settings WHERE id = 1")
    return rows[0][0] if rows else None


class ConcurrentUpdate(Exception):
    """Another writer committed since the admin began the update."""


class WrappingUnavailable(Exception):
    """No service-only secret is configured for wrapping the Jev key."""


class Settings:
    def __init__(self) -> None:
        self._current = _Setting()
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

    def _remember(self, setting: _Setting) -> None:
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
                db.execute(_INSERT, (_encrypt(token, 1),))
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
        rev = 1 if expected_revision is None else expected_revision + 1
        stored = _encrypt(token, rev) if token or wrapping_available() else None
        with self._lock:
            with db.transaction():
                if expected_revision is None:
                    changed = db.execute_rowcount(_INSERT, (stored,))
                else:
                    changed = db.execute_rowcount(
                        "UPDATE registry_jev_settings SET encrypted_token = ?, revision = ? "
                        "WHERE id = 1 AND revision = ?",
                        (stored, rev, expected_revision),
                    )
                if changed != 1:
                    raise ConcurrentUpdate
            self._remember(_Setting(rev, token))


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
