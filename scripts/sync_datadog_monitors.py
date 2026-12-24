#!/usr/bin/env python3
"""Create and update this project's Datadog alerts from ``alerts/*.yml``.

    python scripts/sync_datadog_monitors.py --check   # read the files, send nothing
    python scripts/sync_datadog_monitors.py           # validate all, then write

Each alert it writes carries ``managed-by:kory-source``, ``alert:<key>`` and
``env:<environment>``. It finds its own alerts by those tags, so it never
changes another one, and it never deletes: an alert whose file entry is gone is
reported for a person to remove. Datadog validates every alert before the first
is written. Setup is in docs/datadog-alerts.md.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import yaml

ALERTS = Path(__file__).resolve().parent.parent / "alerts"
OWNER_TAG = "managed-by:kory-source"
# Placeholder in the files -> the environment variable that fills it.
SETTINGS = {
    "ENV": "ALERTS_ENV",
    "PROJECT_ID": "ALERTS_PROJECT_ID",
    "GATEWAY_METRICS": "ALERTS_GATEWAY_METRICS",
}
REQUIRED_KEYS = {"name", "priority", "query", "critical", "message"}
OPTIONAL_KEYS = {
    "critical_recovery",
    "evaluation_delay",
    "notify_owner",
    "on_missing_data",
    "require_full_window",
    "signal",
}
_PLACEHOLDER = re.compile(r"\$\{(\w+)\}")
_VALUES = {
    "ENV": re.compile(r"[a-z0-9][a-z0-9_.\-]*"),
    "PROJECT_ID": re.compile(r"[a-z0-9][a-z0-9:.\-]*"),
    "GATEWAY_METRICS": re.compile(r"[a-zA-Z][\w.]*\w"),
}
_SITE = re.compile(r"([a-z0-9]+\.)?(datadoghq\.(com|eu)|ddog-gov\.com)")
_PAGE = 100

Request = Callable[[str, str, Any], Any]


class SyncError(Exception):
    """The alerts could not be synced. The text is safe to print."""


def load(folder: Path = ALERTS) -> dict[str, dict[str, Any]]:
    """Every alert in the files, by key."""
    found: dict[str, dict[str, Any]] = {}
    for path in sorted(folder.glob("*.yml")):
        for key, alert in (yaml.safe_load(path.read_text(encoding="utf-8")) or {}).items():
            if key in found:
                raise SyncError(f"{path.name}: {key} is defined twice")
            if not isinstance(alert, dict):
                raise SyncError(f"{path.name}: {key} is not a set of fields")
            missing, unknown = (
                REQUIRED_KEYS - alert.keys(),
                alert.keys() - REQUIRED_KEYS - OPTIONAL_KEYS,
            )
            if missing or unknown:
                raise SyncError(
                    f"{path.name}: {key} lacks {sorted(missing)}, has unknown {sorted(unknown)}"
                )
            if not re.search(rf"[<>]=? {re.escape(str(alert['critical']))}$", alert["query"]):
                raise SyncError(f"{path.name}: {key} has a query that does not end with its limit")
            found[key] = alert
    if not found:
        raise SyncError(f"no alerts in {folder}")
    return found


def settings(env: Mapping[str, str]) -> dict[str, str]:
    values = {}
    for name, variable in SETTINGS.items():
        value = env.get(variable, "").strip()
        if value and not _VALUES[name].fullmatch(value):
            raise SyncError(f"{variable} has characters that do not belong in a Datadog query")
        if value:
            values[name] = value
    return values


def missing_settings(alert: dict[str, Any], values: Mapping[str, str]) -> list[str]:
    used = set(_PLACEHOLDER.findall(alert["query"] + alert["message"]))
    if unknown := used - SETTINGS.keys():
        raise SyncError(f"unknown setting {sorted(unknown)}")
    return sorted(SETTINGS[name] for name in used - values.keys())


def monitor(
    key: str, alert: dict[str, Any], values: Mapping[str, str], env: Mapping[str, str]
) -> dict[str, Any]:
    """The Datadog monitor for one alert."""

    def fill(text: str) -> str:
        return _PLACEHOLDER.sub(lambda match: values[match.group(1)], text)

    urgent = env.get("ALERTS_NOTIFY", "").strip()
    handles = [urgent if alert["priority"] <= 2 else env.get("ALERTS_NOTIFY_LOW", "") or urgent]
    if alert.get("notify_owner", True):
        handles.append(env.get("ALERTS_NOTIFY_OWNER", ""))
    notify = " ".join(handle.strip() for handle in handles if handle.strip())
    thresholds = {"critical": alert["critical"]}
    if "critical_recovery" in alert:
        thresholds["critical_recovery"] = alert["critical_recovery"]
    options: dict[str, Any] = {
        "thresholds": thresholds,
        "require_full_window": alert.get("require_full_window", False),
        "include_tags": True,
    }
    for name in ("evaluation_delay", "on_missing_data"):
        if name in alert:
            options[name] = alert[name]
    extra = [tag.strip() for tag in env.get("ALERTS_TAGS", "").split(",") if tag.strip()]
    return {
        "name": alert["name"],
        "type": "query alert",
        "query": fill(alert["query"]),
        "message": f"{fill(alert['message'])}\n\n{notify}".strip(),
        "priority": alert["priority"],
        "tags": [
            *_own_tags(values),
            f"alert:{key}",
            "service:kory-source",
            f"signal:{alert.get('signal', key)}",
            *extra,
        ],
        "options": options,
    }


def _own_tags(values: Mapping[str, str]) -> list[str]:
    return [OWNER_TAG, f"env:{values['ENV']}"]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect would send the keys to another address."""

    def redirect_request(self, *_args: Any, **_kwargs: Any) -> None:
        return None


def client(site: str, api_key: str, app_key: str) -> Request:
    if not _SITE.fullmatch(site):
        raise SyncError("DD_SITE is not a Datadog site, such as datadoghq.com")
    opener = urllib.request.build_opener(_NoRedirect)

    def request(method: str, path: str, body: Any = None) -> Any:
        call = urllib.request.Request(
            f"https://api.{site}/api/v1/{path}",
            data=None if body is None else json.dumps(body).encode(),
            method=method,
            headers={
                "Content-Type": "application/json",
                "DD-API-KEY": api_key,
                "DD-APPLICATION-KEY": app_key,
            },
        )
        # A create that failed late may still have worked. It is not repeated
        # here: the next run finds the alert by its tags.
        repeatable = method == "GET" or path.endswith("/validate")
        for attempt in range(3 if repeatable else 1):
            if attempt:
                time.sleep(2**attempt)
            try:
                with opener.open(call, timeout=30) as reply:
                    return json.loads(reply.read() or b"null")
            except urllib.error.HTTPError as exc:
                text = exc.read(2000).decode("utf-8", "replace")
                failure = f"{method} {path.split('?')[0]}: HTTP {exc.code} {text}"
                if exc.code != 429 and exc.code < 500:
                    break
            except (OSError, ValueError) as exc:
                failure = f"{method} {path.split('?')[0]}: {type(exc).__name__}"
        raise SyncError(failure)

    return request


def existing(request: Request, values: Mapping[str, str]) -> dict[str, int]:
    """The id of each alert this script owns, by key."""
    own = set(_own_tags(values))
    found: dict[str, int] = {}
    page = 0
    while True:
        query = urllib.parse.urlencode(
            {"monitor_tags": ",".join(sorted(own)), "page": page, "page_size": _PAGE}
        )
        rows = request("GET", f"monitor?{query}", None)
        for row in rows:
            tags = set(row.get("tags") or [])
            keys = [tag.removeprefix("alert:") for tag in tags if tag.startswith("alert:")]
            # Checked again here, so that a loose search never hands over another alert.
            if not own <= tags or len(keys) != 1:
                continue
            if keys[0] in found:
                raise SyncError(
                    f"two Datadog alerts are tagged alert:{keys[0]} "
                    f"({found[keys[0]]} and {row['id']}); delete the wrong one, then run again"
                )
            found[keys[0]] = row["id"]
        if len(rows) < _PAGE:
            return found
        page += 1


def sync(request: Request, monitors: dict[str, dict[str, Any]], values: Mapping[str, str]) -> None:
    ids = existing(request, values)
    refused = []
    for key, body in monitors.items():
        path = f"monitor/{ids[key]}/validate" if key in ids else "monitor/validate"
        try:
            request("POST", path, body)
        except SyncError as exc:
            refused.append(f"{key}: {exc}")
    if refused:
        raise SyncError("nothing was written; Datadog refused\n" + "\n".join(refused))
    for key, body in monitors.items():
        if key in ids:
            request("PUT", f"monitor/{ids[key]}", body)
        else:
            request("POST", "monitor", body)
        print(f"{'updated' if key in ids else 'created'} {key}")


def main(argv: list[str] | None = None, env: Mapping[str, str] = os.environ) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="read the files and send nothing")
    args = parser.parse_args(argv)
    try:
        alerts = load()
        values = settings(env)
        for alert in alerts.values():
            missing_settings(alert, values)
        if args.check:
            print(f"{len(alerts)} alerts are well formed")
            return 0
        api_key, app_key = env.get("DD_API_KEY", ""), env.get("DD_APP_KEY", "")
        if not api_key and not app_key:
            print("::notice::Datadog alerts are off: DD_API_KEY and DD_APP_KEY are not set.")
            return 0
        needed = {
            "DD_API_KEY": api_key,
            "DD_APP_KEY": app_key,
            "ALERTS_ENV": values.get("ENV"),
            "ALERTS_NOTIFY": env.get("ALERTS_NOTIFY", "").strip(),
        }
        if absent := [name for name, value in needed.items() if not value]:
            raise SyncError(f"set {', '.join(absent)}")
        monitors = {}
        for key, alert in alerts.items():
            if missing := missing_settings(alert, values):
                print(f"::warning::{key} is not synced: set {', '.join(missing)}.")
            else:
                monitors[key] = monitor(key, alert, values, env)
        request = client(env.get("DD_SITE", "").strip() or "datadoghq.com", api_key, app_key)
        sync(request, monitors, values)
        for key in sorted(existing(request, values).keys() - alerts.keys()):
            print(f"::warning::{key} is in Datadog but not in alerts/. Delete it there.")
        print(f"{len(monitors)} of {len(alerts)} alerts are in Datadog")
        return 0
    except SyncError as exc:
        print(f"::error::{str(exc).replace(chr(10), '%0A')}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
