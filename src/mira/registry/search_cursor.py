"""Continuation cursors shared by registry search tools."""

from __future__ import annotations

import base64
import hmac
import json
from typing import Any

from mira.registry import jev
from mira.registry.model import RegistryError


def _cursor_mac(payload: dict) -> str:
    token = jev.key()
    if not token:
        raise RegistryError("decision search results changed; restart without a cursor")
    message = b"jev-search-v1\0" + json.dumps(payload, sort_keys=True).encode()
    return hmac.digest(token.encode(), message, "sha256").hex()


def decode_cursor(cursor: Any, filters_hash: str) -> tuple[int, str | None, list[str] | None]:
    """The offset, view hash and Jev-promoted ids of a cursor (all None-ish without one)."""
    if cursor is None:
        return 0, None, None
    if not isinstance(cursor, str) or len(cursor) > 1024:
        raise RegistryError("invalid decision search cursor")
    try:
        payload = json.loads(base64.b64decode(cursor, altchars=b"-_", validate=True))
    except ValueError as exc:
        raise RegistryError("invalid decision search cursor") from exc
    if not isinstance(payload, dict) or not (
        {"offset", "filters", "view"}
        <= set(payload)
        <= {"offset", "filters", "view", "promoted", "mac"}
    ):
        raise RegistryError("invalid decision search cursor")
    mac = payload.pop("mac", None)
    if ("promoted" in payload or mac is not None) and (
        not isinstance(mac, str)
        or not mac.isascii()
        or not hmac.compare_digest(mac, _cursor_mac(payload))
    ):
        raise RegistryError("invalid decision search cursor; restart without a cursor")
    promoted = payload.get("promoted", [])
    if (
        not isinstance(promoted, list)
        or len(promoted) > jev.MAX_PROMOTED
        or not all(isinstance(oid, str) and 0 < len(oid) <= 64 for oid in promoted)
    ):
        raise RegistryError("invalid decision search cursor")
    offset = payload["offset"]
    if type(offset) is not int or not 0 < offset < 2**63:
        raise RegistryError("invalid decision search cursor")
    if payload["filters"] != filters_hash:
        raise RegistryError("decision search cursor does not match the search filters")
    view = payload["view"]
    if not isinstance(view, str) or len(view) != 64:
        raise RegistryError("invalid decision search cursor")
    return offset, view, promoted


def encode_cursor(offset: int, filters_hash: str, view: str, promoted: list[str]) -> str:
    payload: dict[str, Any] = {"offset": offset, "filters": filters_hash, "view": view}
    if promoted:
        payload["promoted"] = promoted
        payload["mac"] = _cursor_mac(payload)
    return base64.urlsafe_b64encode(json.dumps(payload).encode()).decode()
