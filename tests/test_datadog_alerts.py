"""The alert files, and the script that puts them in Datadog."""

from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Any

import pytest

from mira.tracing.review_usage import HIGH_INPUT_TOKENS, METRICS

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import sync_datadog_monitors as sync  # noqa: E402

COPIES = {
    "call_slow",
    "call_p95",
    "call_timeout",
    "dashboard_slow_request",
    "dashboard_p95",
    "dashboard_timeout",
    "review_late",
    "review_queue_depth",
    "review_slow_pickup",
    "review_slow_run",
    "review_worker_blocked",
    "server_errors",
}
NEW = {
    "review_tokens_typical",
    "review_tokens_single",
    "review_tokens_missing",
    "review_decisions_unchecked",
}
ENV = {
    "DD_API_KEY": "example-api",
    "DD_APP_KEY": "example-app",
    "ALERTS_ENV": "example",
    "ALERTS_PROJECT_ID": "example-project",
    "ALERTS_GATEWAY_METRICS": "example.gateway",
    "ALERTS_NOTIFY": "@example-urgent",
    "ALERTS_NOTIFY_LOW": "@example-low",
    "ALERTS_NOTIFY_OWNER": "@example-owner",
}


def _rendered() -> dict[str, dict[str, Any]]:
    values = sync.settings(ENV)
    return {key: sync.monitor(key, alert, values, ENV) for key, alert in sync.load().items()}


def test_every_alert_is_present_and_fills_in() -> None:
    monitors = _rendered()
    assert monitors.keys() == COPIES | NEW
    for body in monitors.values():
        assert "${" not in body["query"] + body["message"]
        assert "Check first" in body["message"]
        assert "@example" in body["message"]


def test_our_own_metrics_in_the_alerts_are_ones_kory_source_sends() -> None:
    used = {
        key: set(re.findall(r"kory_source\.review\.\w+", alert["query"]))
        for key, alert in sync.load().items()
    }
    assert {key for key, names in used.items() if names} == NEW
    assert set().union(*used.values()) <= METRICS


def test_the_token_limits_match_the_code_and_the_words() -> None:
    alerts = sync.load()
    assert f"{HIGH_INPUT_TOKENS:,}" in alerts["review_tokens_typical"]["name"]
    single = alerts["review_tokens_single"]
    assert (single["critical"], "1,000,000" in single["name"]) == (1_000_000, True)


def test_priorities_choose_who_is_told() -> None:
    monitors = _rendered()
    assert monitors["review_late"]["message"].endswith("@example-urgent @example-owner")
    assert monitors["review_slow_run"]["message"].endswith("@example-low @example-owner")
    assert monitors["server_errors"]["message"].endswith("latest deploy.\n\n@example-urgent")


class _Datadog:
    """Datadog's monitor API, in memory."""

    def __init__(self, *rows: dict[str, Any], refuse: str = "") -> None:
        self.rows, self.refuse = list(rows), refuse
        self.calls: list[tuple[str, str]] = []

    def __call__(self, method: str, path: str, body: Any = None) -> Any:
        self.calls.append((method, path.split("?")[0]))
        if method == "GET":
            page = int(re.search(r"page=(\d+)", path)[1])  # type: ignore[index]
            return self.rows[page * 100 : page * 100 + 100]
        if path.endswith("validate"):
            if self.refuse and self.refuse in body["tags"]:
                raise sync.SyncError("HTTP 400")
        elif method == "POST":
            self.rows.append({**body, "id": 1000 + len(self.rows)})
        else:
            [row] = [row for row in self.rows if f"monitor/{row['id']}" == path]
            row.update(body)
        return {}

    @property
    def writes(self) -> list[tuple[str, str]]:
        return [call for call in self.calls if call[0] != "GET" and "validate" not in call[1]]


def _run(monkeypatch: pytest.MonkeyPatch, datadog: _Datadog, env: dict[str, str] = ENV) -> int:
    monkeypatch.setattr(sync, "client", lambda *_args: datadog)
    return sync.main([], env)


def test_a_second_run_updates_what_the_first_created(monkeypatch: pytest.MonkeyPatch) -> None:
    other = [{"id": n, "tags": ["managed-by:terraform", "alert:review_late"]} for n in range(150)]
    datadog = _Datadog(*other)
    assert _run(monkeypatch, datadog) == 0
    assert datadog.writes == [("POST", "monitor")] * 16
    datadog.calls.clear()
    assert _run(monkeypatch, datadog) == 0
    assert len(datadog.writes) == 16 and {method for method, _ in datadog.writes} == {"PUT"}
    # Alerts that are not ours were neither changed nor removed.
    assert datadog.rows[:150] == other and len(datadog.rows) == 166


def test_one_refused_alert_writes_nothing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    datadog = _Datadog(refuse="alert:review_late")
    assert _run(monkeypatch, datadog) == 1
    assert datadog.writes == []
    assert "review_late: HTTP 400" in capsys.readouterr().out


def test_a_removed_alert_is_reported_and_kept(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    old = {"id": 7, "tags": [sync.OWNER_TAG, "env:example", "alert:retired"]}
    datadog = _Datadog(old)
    assert _run(monkeypatch, datadog) == 0
    assert "retired is in Datadog but not in alerts/" in capsys.readouterr().out
    assert old in datadog.rows and not any(method == "DELETE" for method, _ in datadog.calls)


def test_two_alerts_with_one_key_stop_the_run(monkeypatch: pytest.MonkeyPatch) -> None:
    tags = [sync.OWNER_TAG, "env:example", "alert:review_late"]
    datadog = _Datadog({"id": 1, "tags": tags}, {"id": 2, "tags": tags})
    assert _run(monkeypatch, datadog) == 1
    assert datadog.writes == []


def test_another_environment_is_left_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    beta = {"id": 1, "tags": [sync.OWNER_TAG, "env:beta", "alert:review_late"]}
    datadog = _Datadog(dict(beta))
    assert _run(monkeypatch, datadog) == 0
    assert datadog.rows[0] == beta


def test_missing_settings(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    datadog = _Datadog()
    assert _run(monkeypatch, datadog, {}) == 0
    assert "alerts are off" in capsys.readouterr().out
    assert _run(monkeypatch, datadog, {**ENV, "ALERTS_NOTIFY": " "}) == 1
    assert "set ALERTS_NOTIFY" in capsys.readouterr().out
    assert _run(monkeypatch, datadog, {**ENV, "ALERTS_ENV": "a} by {b"}) == 1
    assert datadog.calls == []
    assert _run(monkeypatch, datadog, {**ENV, "ALERTS_GATEWAY_METRICS": ""}) == 0
    assert "call_slow is not synced: set ALERTS_GATEWAY_METRICS" in capsys.readouterr().out
    assert len(datadog.writes) == 13


@pytest.mark.parametrize("site", ["example.com", "datadoghq.com.example.com", "datadoghq.com/x"])
def test_the_keys_go_only_to_datadog(site: str) -> None:
    with pytest.raises(sync.SyncError, match="not a Datadog site"):
        sync.client(site, "a", "b")
