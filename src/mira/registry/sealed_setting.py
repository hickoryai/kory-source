"""One secret an administrator saves, encrypted in one row of the registry database.

The wrapping key comes from the server's webhook secret, which the database never
holds. Each secret has its own table and its own derivation context, and the table
and revision are authenticated, so no ciphertext opens in another place.
"""

from __future__ import annotations

import base64
import os
import time
from dataclasses import dataclass, field

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from mira.registry.db import RegistryDB

_NONCE_BYTES = 12
_READ_SECONDS = 3
_WEBHOOK_SECRETS = (
    "MIRA_WEBHOOK_SECRET",
    "MIRA_FORGEJO_WEBHOOK_SECRET",
    "MIRA_GITLAB_WEBHOOK_SECRET",
)


class ConcurrentUpdate(Exception):
    """Another writer committed since the admin began the update."""


class WrappingUnavailable(Exception):
    """No service-only secret is configured for wrapping the saved secret."""


@dataclass(frozen=True)
class Setting:
    revision: int | None = None
    token: str = field(default="", repr=False)
    unreadable: bool = False


def _wrapping_secret() -> str:
    for name in _WEBHOOK_SECRETS:
        value = os.environ.get(name, "")
        if value and not value.isspace():
            return value
    return ""


def wrapping_available() -> bool:
    return bool(_wrapping_secret())


class SealedSetting:
    """Row 1 of ``table``. Both arguments are constants in the calling module."""

    def __init__(self, table: str, context: bytes) -> None:
        self._table = table
        self._context = context
        # Revision 1, unless a row exists.
        self.insert_sql = (
            f"INSERT INTO {table} (id, encrypted_token, revision) VALUES (1, ?, 1) "  # noqa: S608
            "ON CONFLICT (id) DO NOTHING"
        )

    def _cipher(self) -> AESGCM:
        secret = _wrapping_secret()
        if not secret:
            raise WrappingUnavailable
        key = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=self._context).derive(
            secret.encode()
        )
        return AESGCM(key)

    def _associated_data(self, revision: int) -> bytes:
        return f"{self._table}:1:{revision}".encode("ascii")

    def encrypt(self, token: str, revision: int) -> str:
        nonce = os.urandom(_NONCE_BYTES)
        encrypted = self._cipher().encrypt(
            nonce, token.encode("ascii"), self._associated_data(revision)
        )
        return "v1:" + base64.b64encode(nonce + encrypted).decode("ascii")

    def read(self, db: RegistryDB) -> Setting:
        with db.reader(deadline=time.monotonic() + _READ_SECONDS) as reader:
            rows = reader.execute(
                f"SELECT revision, encrypted_token FROM {self._table} WHERE id = 1"  # noqa: S608
            )
        if not rows:
            return Setting()
        rev, stored = rows[0]
        if stored is None and not wrapping_available():
            return Setting(rev)  # A disabled setting saved without a wrapping secret.
        try:
            if not isinstance(stored, str) or not stored.startswith("v1:"):
                raise ValueError("Unknown sealed setting format")
            payload = base64.b64decode(stored[3:], validate=True)
            token = (
                self._cipher()
                .decrypt(payload[:_NONCE_BYTES], payload[_NONCE_BYTES:], self._associated_data(rev))
                .decode("ascii")
            )
        except (ValueError, InvalidTag, WrappingUnavailable):
            return Setting(rev, unreadable=True)
        return Setting(rev, token)

    def revision(self, db: RegistryDB) -> int | None:
        with db.reader(deadline=time.monotonic() + _READ_SECONDS) as reader:
            rows = reader.execute(
                f"SELECT revision FROM {self._table} WHERE id = 1"  # noqa: S608
            )
        return rows[0][0] if rows else None

    def save(self, db: RegistryDB, token: str, expected_revision: int | None) -> Setting:
        """Replace the value, or raise ``ConcurrentUpdate`` when the row has moved on."""
        rev = 1 if expected_revision is None else expected_revision + 1
        stored = self.encrypt(token, rev) if token or wrapping_available() else None
        with db.transaction():
            if expected_revision is None:
                changed = db.execute_rowcount(self.insert_sql, (stored,))
            else:
                changed = db.execute_rowcount(
                    f"UPDATE {self._table} SET encrypted_token = ?, revision = ? "  # noqa: S608
                    "WHERE id = 1 AND revision = ?",
                    (stored, rev, expected_revision),
                )
            if changed != 1:
                raise ConcurrentUpdate
        return Setting(rev, token)
