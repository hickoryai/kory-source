"""A workstation's account headroom report and its owner's personal reserve.

A workstation may add a ``headroom`` object to a check-in: how much of each
coding account's plan is used, and the overall numbers it computed itself.
Source stores the last good report and shows it, with the reserve, only to the
workstation's owner and dashboard administrators. The payload is described in
``docs/worker-pool-headroom.md``.

A report never carries a credential. Only the fields named here are read, so
anything else a workstation sends is dropped before storage.

The reserve is the percentage of its accounts an owner keeps for their own use.
A dedicated workstation, named by ``KORY_SOURCE_DEDICATED_WORKSTATIONS``, has
none.
"""

from __future__ import annotations

import json
import math
import os
import re
from typing import TYPE_CHECKING, Any

from mira.registry.model import Forbidden, NotFound, RegistryError

if TYPE_CHECKING:
    from mira.registry.workstations import Workstations

DEDICATED_ENV = "KORY_SOURCE_DEDICATED_WORKSTATIONS"
DEFAULT_RESERVE_PERCENT = 50
REPORT_VERSION = 1
MAX_REPORT_BYTES = 48 * 1024
MAX_ACCOUNTS = 32
MAX_WINDOWS = 12
MAX_MODELS = 64
# A provider can report slightly more than 100% used.
MAX_USED_PERCENT = 1000
MAX_WINDOW_MINUTES = 10 * 366 * 24 * 60
# Unix seconds. A time in milliseconds is past this and is refused.
MAX_TIME = 100_000_000_000
RESERVE_KINDS = ("session", "weekly")
# A clock this little ahead still counts as right. Without it, one far-ahead
# report would shut out a workstation whose corrected clock runs slightly fast.
CLOCK_ALLOWANCE_SECONDS = 30

_PROVIDER = re.compile(r"[a-z][a-z0-9_-]{0,39}")


class ReportRefused(RegistryError):
    """A headroom report Source did not store. The message names the field."""


def dedicated_workstations() -> frozenset[str]:
    """The workstation ids that are a dedicated pool, from the environment."""
    return frozenset(
        key.strip() for key in os.environ.get(DEDICATED_ENV, "").split(",") if key.strip()
    )


def _object(value: Any, name: str) -> dict:
    if not isinstance(value, dict):
        raise ReportRefused(f"{name} must be an object")
    return value


def _list(value: Any, name: str, limit: int) -> list:
    if not isinstance(value, list) or len(value) > limit:
        raise ReportRefused(f"{name} must be a list of at most {limit} entries")
    return value


def _text(value: Any, name: str, limit: int, *, required: bool = False) -> str:
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise ReportRefused(f"{name} must be a string")
    value = value.strip()
    if len(value) > limit:
        raise ReportRefused(f"{name} is longer than {limit} characters")
    if any("\ud800" <= c <= "\udfff" for c in value):
        raise ReportRefused(f"{name} is not valid text")
    if required and not value:
        raise ReportRefused(f"{name} is required")
    return value


def _number(value: Any, name: str, low: float, high: float) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, int | float)
        or not low <= value <= high
        or not math.isfinite(value)
    ):
        raise ReportRefused(f"{name} must be a number from {low} to {high}")
    return value


def _flag(value: Any, name: str) -> bool:
    if not isinstance(value, bool):
        raise ReportRefused(f"{name} must be true or false")
    return value


def _overall(value: Any, name: str) -> dict | None:
    if value is None:
        return None
    entry = _object(value, name)
    return {
        "percent": _number(entry.get("percent"), f"{name}.percent", 0, MAX_USED_PERCENT),
        "estimated": _flag(entry.get("estimated", False), f"{name}.estimated"),
    }


def _window(value: Any, name: str) -> dict:
    entry = _object(value, name)
    window_id = _text(entry.get("id"), f"{name}.id", 100, required=True)
    minutes, resets_at = entry.get("window_minutes"), entry.get("resets_at")
    kind = entry.get("reserve_kind")
    if kind is not None and kind not in RESERVE_KINDS:
        raise ReportRefused(f"{name}.reserve_kind must be session, weekly or null")
    return {
        "id": window_id,
        "label": _text(entry.get("label"), f"{name}.label", 200) or window_id,
        "percent": _number(entry.get("percent"), f"{name}.percent", 0, MAX_USED_PERCENT),
        "window_minutes": None
        if minutes is None
        else _number(minutes, f"{name}.window_minutes", 1, MAX_WINDOW_MINUTES),
        "resets_at": None
        if resets_at is None
        else _number(resets_at, f"{name}.resets_at", 0, MAX_TIME),
        "scope": _text(entry.get("scope"), f"{name}.scope", 200) or None,
        "reserve_kind": kind,
    }


def _account(value: Any, name: str) -> dict:
    entry = _object(value, name)
    provider = entry.get("provider")
    if not isinstance(provider, str) or not _PROVIDER.fullmatch(provider):
        raise ReportRefused(
            f"{name}.provider must be 1-40 lowercase letters, digits, '_' or '-', "
            "starting with a letter"
        )
    account_id = _text(entry.get("id"), f"{name}.id", 200, required=True)
    reserve = _object(entry.get("reserve", {}), f"{name}.reserve")
    windows = [
        _window(w, f"{name}.windows[{i}]")
        for i, w in enumerate(_list(entry.get("windows", []), f"{name}.windows", MAX_WINDOWS))
    ]
    if len({(w["id"], w["scope"]) for w in windows}) != len(windows):
        raise ReportRefused(f"{name}.windows names one window twice")
    return {
        "provider": provider,
        "id": account_id,
        "label": _text(entry.get("label"), f"{name}.label", 200) or account_id,
        "plan": _text(entry.get("plan"), f"{name}.plan", 100),
        "signed_in": _flag(entry.get("signed_in"), f"{name}.signed_in"),
        "models": [
            _text(m, f"{name}.models[{i}]", 200, required=True)
            for i, m in enumerate(_list(entry.get("models", []), f"{name}.models", MAX_MODELS))
        ],
        "reserve": {
            kind: _number(reserve.get(kind, 0), f"{name}.reserve.{kind}", 0, 100)
            for kind in RESERVE_KINDS
        },
        "windows": windows,
    }


def parse_report(value: Any) -> dict:
    """A headroom report, validated, bounded and reduced to the known fields.

    Errors name the field and never repeat its value.
    """
    report = _object(value, "headroom")
    try:
        size = len(
            json.dumps(report, separators=(",", ":"), ensure_ascii=False).encode(
                "utf-8", "surrogatepass"
            )
        )
    except RecursionError:
        raise ReportRefused("headroom is nested too deeply") from None
    if size > MAX_REPORT_BYTES:
        raise ReportRefused(f"headroom is larger than {MAX_REPORT_BYTES} bytes")
    version = report.get("version")
    if isinstance(version, bool) or version != REPORT_VERSION:
        raise ReportRefused(f"headroom.version must be {REPORT_VERSION}")
    overall = _object(report.get("overall", {}), "headroom.overall")
    accounts = [
        _account(a, f"headroom.accounts[{i}]")
        for i, a in enumerate(_list(report.get("accounts"), "headroom.accounts", MAX_ACCOUNTS))
    ]
    if len({(a["provider"], a["id"]) for a in accounts}) != len(accounts):
        raise ReportRefused("headroom.accounts names one account twice")
    return {
        "version": REPORT_VERSION,
        "read_at": _number(report.get("read_at"), "headroom.read_at", 1, MAX_TIME),
        "overall": {
            key: _overall(overall.get(key), f"headroom.overall.{key}")
            for key in ("session", "week")
        },
        "accounts": accounts,
    }


def store_report(service: Workstations, workstation_id: str, report: dict, now: float) -> None:
    """Under the lock: replace the workstation's last report. Keeps its reserve.

    A reading dated more than ``CLOCK_ALLOWANCE_SECONDS`` ahead of this server's
    clock is saved only when it is newer than every one before it, so a
    workstation whose clock ran ahead cannot make old numbers look new, even
    after a corrected reading. Any other time is always taken: it shows the
    reading's age, and the clock may have been corrected. The same reading sent
    again keeps the time it first arrived.
    """
    rows = service.db.execute(
        "SELECT read_at, received_at, ahead_read_at FROM registry_workstation_pools "
        "WHERE workstation_id = ?",
        (workstation_id,),
    )
    saved_read_at, first_received_at, ahead_read_at = rows[0] if rows else (0, 0, 0)
    latest = max(saved_read_at, ahead_read_at)
    if now + CLOCK_ALLOWANCE_SECONDS < report["read_at"] <= latest:
        return
    if report["read_at"] == saved_read_at:
        now = first_received_at
    service.db.execute(
        "INSERT INTO registry_workstation_pools "
        "(workstation_id, reserve_percent, report_json, read_at, received_at, ahead_read_at) "
        "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (workstation_id) DO UPDATE SET "
        "report_json = excluded.report_json, read_at = excluded.read_at, "
        "received_at = excluded.received_at, ahead_read_at = excluded.ahead_read_at",
        (
            workstation_id,
            DEFAULT_RESERVE_PERCENT,
            json.dumps(report, separators=(",", ":")),
            report["read_at"],
            now,
            max(latest, report["read_at"]),
        ),
    )


def _managed(service: Workstations, viewer: str, is_admin: bool, workstation_id: str) -> dict:
    """The workstation, if ``viewer`` is its owner or an administrator."""
    row = service._get(workstation_id)
    if row is None:
        raise NotFound("unknown workstation")
    if not (is_admin or (viewer and viewer == service._owner(row))):
        raise Forbidden("only the workstation's owner and administrators can see its accounts")
    return row


def _saved(service: Workstations, workstation_id: str) -> tuple[int, str, float]:
    rows = service.db.execute(
        "SELECT reserve_percent, report_json, received_at FROM registry_workstation_pools "
        "WHERE workstation_id = ?",
        (workstation_id,),
    )
    if not rows:
        return DEFAULT_RESERVE_PERCENT, "", 0.0
    return int(rows[0][0]), rows[0][1], float(rows[0][2])


def _view(service: Workstations, workstation_id: str) -> dict:
    reserve, report, received_at = _saved(service, workstation_id)
    dedicated = workstation_id in dedicated_workstations()
    return {
        "workstation_id": workstation_id,
        "dedicated": dedicated,
        "reserve_percent": None if dedicated else reserve,
        "report": {**json.loads(report), "received_at": received_at} if report else None,
        "now": service.clock(),
    }


def pool(service: Workstations, viewer: str, *, is_admin: bool, workstation_id: str) -> dict:
    """The reserve and the last report, for the owner or an administrator."""
    _managed(service, viewer, is_admin, workstation_id)
    return _view(service, workstation_id)


def set_reserve(
    service: Workstations, viewer: str, *, is_admin: bool, workstation_id: str, percent: Any
) -> dict:
    """Save the personal reserve. Every change is audited."""
    with service.net._locked():
        row = _managed(service, viewer, is_admin, workstation_id)
        if workstation_id in dedicated_workstations():
            raise RegistryError("a dedicated pool has no personal reserve")
        if isinstance(percent, bool) or not isinstance(percent, int) or not 0 <= percent <= 100:
            raise RegistryError("the reserve must be a whole number from 0 to 100")
        before = _saved(service, workstation_id)[0]
        if percent != before:
            service.db.execute(
                "INSERT INTO registry_workstation_pools "
                "(workstation_id, reserve_percent, report_json) VALUES (?, ?, '') "
                "ON CONFLICT (workstation_id) DO UPDATE SET "
                "reserve_percent = excluded.reserve_percent",
                (workstation_id, percent),
            )
            service._audit(
                "reserve_changed",
                workstation=row,
                requester=viewer,
                outcome=f"{before}% to {percent}%",
            )
    return _view(service, workstation_id)
