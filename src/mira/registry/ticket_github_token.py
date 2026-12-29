"""The ticket dispatcher's read-only GitHub token: saved on the Settings page, or
``KORY_SOURCE_TICKET_GITHUB_TOKEN`` while none is saved.

Nothing is cached. Each use reads the database, so a new token works at once on
every server. A saved token that cannot be read is an error, never a reason to use
the environment's.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping

import httpx

from mira.registry.db import RegistryDB
from mira.registry.github_history import API as GITHUB_API
from mira.registry.sealed_setting import SealedSetting, Setting

logger = logging.getLogger(__name__)

TOKEN_ENV = "KORY_SOURCE_TICKET_GITHUB_TOKEN"
MISSING_SECRET_MESSAGE = "Configure a server webhook secret, then enter the GitHub token."
_MISSING_MESSAGE = "Ticket dispatch cannot read GitHub until a token is set."
_REENTER_MESSAGE = (
    "The saved GitHub token could not be decrypted, so ticket dispatch cannot read GitHub. "
    "Enter the token again."
)

_sealed = SealedSetting("registry_ticket_github_token", b"kory-source/ticket-github-token/v1")

revision = _sealed.revision


class TokenUnavailable(Exception):
    """No usable token. The message is fixed text and never holds a value."""


def database() -> RegistryDB:
    from mira.registry import get_registry

    registry = get_registry()
    assert registry is not None
    return registry.db


def _unreadable(setting: Setting) -> bool:
    # This page never saves an empty token, so a row without one was altered.
    return setting.revision is not None and not setting.token


def resolve(environ: Mapping[str, str] | None = None) -> str:
    """The token to use now. Raises ``TokenUnavailable``, after logging why."""
    environ = os.environ if environ is None else environ
    try:
        setting = _sealed.read(database())
    except Exception:
        # Driver exceptions can contain SQL parameters or connection credentials.
        reason = "the saved GitHub token could not be read from the registry database"
    else:
        if _unreadable(setting):
            reason = "the saved GitHub token could not be decrypted; enter it again in Settings"
        else:
            token = setting.token or environ.get(TOKEN_ENV, "")
            if token:
                return token
            reason = f"no GitHub token is saved in Settings and {TOKEN_ENV} is not set"
    logger.warning("Ticket dispatch: %s", reason)
    raise TokenUnavailable(reason)


def status(db: RegistryDB) -> dict[str, bool | str]:
    setting = _sealed.read(db)
    if _unreadable(setting):
        return {"set": False, "warning": _REENTER_MESSAGE}
    if setting.token or os.environ.get(TOKEN_ENV, ""):
        return {"set": True}
    return {"set": False, "warning": _MISSING_MESSAGE}


def save(db: RegistryDB, token: str, expected_revision: int | None) -> None:
    if not token:
        raise ValueError("a GitHub token is required")
    _sealed.save(db, token, expected_revision)


def accepted(token: str) -> bool:
    """Whether GitHub knows ``token``. Raises ``httpx.HTTPError`` when it does not say."""
    # This request needs no permission and does not count against the rate limit.
    response = httpx.get(
        f"{GITHUB_API}/rate_limit",
        headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
        timeout=5,
        follow_redirects=False,
    )
    if response.status_code == 401:
        return False
    if response.status_code != 200:
        raise httpx.HTTPError("GitHub did not check the token")
    return True
