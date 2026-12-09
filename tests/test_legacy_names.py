"""The deprecated router-acp names keep working and warn once."""

from __future__ import annotations

import importlib
import sys

import pytest

from mira import legacy_names
from mira.exceptions import LLMError


def test_env_reads_new_name_then_old_name_with_one_warning(monkeypatch, caplog):
    monkeypatch.delenv("MIRA_KORY_URL", raising=False)
    monkeypatch.setenv("MIRA_ROUTER_ACP_URL", "http://relay.old:8790")
    with caplog.at_level("WARNING", logger="mira.deprecation"):
        assert legacy_names.env("MIRA_KORY_URL") == "http://relay.old:8790"
        assert legacy_names.env("MIRA_KORY_URL") == "http://relay.old:8790"
    assert caplog.text.count("MIRA_ROUTER_ACP_URL is deprecated; use MIRA_KORY_URL") == 1

    monkeypatch.setenv("MIRA_KORY_URL", "http://relay.new:8790")
    assert legacy_names.env("MIRA_KORY_URL") == "http://relay.new:8790"


def test_env_without_either_name_is_unset(monkeypatch):
    for name in ("MIRA_KORY_TOKEN", "MIRA_ROUTER_ACP_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    assert not legacy_names.env("MIRA_KORY_TOKEN")


@pytest.mark.parametrize("old", ["0", "1"])
def test_allow_untraced_new_name_wins(monkeypatch, old):
    from mira.llm import kory

    monkeypatch.setenv("MIRA_ROUTER_ACP_ALLOW_UNTRACED", old)
    monkeypatch.setenv("MIRA_KORY_ALLOW_UNTRACED", "1")
    assert kory._untraced_allowed() is True
    monkeypatch.delenv("MIRA_KORY_ALLOW_UNTRACED")
    assert kory._untraced_allowed() is (old == "1")


def test_relay_headers_fall_back_to_old_env_names(monkeypatch):
    from mira.config import LLMConfig
    from mira.llm.kory import KoryProvider

    for name in ("MIRA_KORY_TOKEN", "MIRA_KORY_SESSION"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("MIRA_ROUTER_ACP_TOKEN", "synthetic-token")
    monkeypatch.setenv("MIRA_ROUTER_ACP_SESSION", "synthetic-session")
    headers = KoryProvider(LLMConfig(provider="kory"))._headers()
    assert headers["Authorization"] == "Bearer synthetic-token"
    assert headers["X-Kory-Agent-Session"] == "synthetic-session"


def test_legacy_provider_names_are_kory():
    from mira.config import LLMConfig

    assert LLMConfig(provider="router-acp").provider == "kory"
    assert LLMConfig(provider="router_acp").provider == "kory"
    assert legacy_names.is_kory_provider("router-acp")
    assert not legacy_names.is_kory_provider("openai")


def test_stored_router_acp_error_codes_still_read():
    exc = LLMError("router_acp_timeout", seconds=5)
    assert exc.code == "kory_timeout"
    assert exc.safe_message == "Router completion timed out"
    assert legacy_names.canonical_code("router_acp_bad_response") == "kory_bad_response"
    assert legacy_names.canonical_code("seat_exhausted") == "seat_exhausted"


def test_retryable_history_markers_cover_old_and_new_codes():
    from mira.registry.repository_history import _retryable

    assert _retryable("kory_timeout: Router completion timed out")
    assert _retryable("router_acp_timeout: Router completion timed out")
    assert not _retryable("kory_code_session transcript was malformed")


def test_old_module_paths_are_the_new_modules(caplog):
    for name in ("mira.llm.router_acp", "mira.registry.router_acp_export"):
        sys.modules.pop(name, None)
    with caplog.at_level("WARNING", logger="mira.deprecation"):
        old = importlib.import_module("mira.llm.router_acp")
        old_export = importlib.import_module("mira.registry.router_acp_export")
    from mira.llm import kory
    from mira.registry import kory_export

    assert old is kory
    assert old.RouterAcpProvider is kory.KoryProvider
    assert old_export is kory_export
    assert old_export.export_router_acp is kory_export.export_kory
    assert "mira.llm.router_acp is deprecated; use mira.llm.kory" in caplog.text


def test_router_acp_default_is_still_unpinned():
    from mira.auto_review import local_seat
    from mira.llm import kory

    for name in ("kory-default", "router-acp-default"):
        assert name in kory.UNPINNED_MODELS
        assert name in local_seat.UNPINNED


def test_kory_cli_env_names_reach_the_router():
    from mira.auto_review.local_seat import child_environment

    names = {
        "KORY_HELPER_EXE": "/opt/kory/helper",
        "KORY_MCP_DIR": "/opt/kory/mcp",
        "KORY_MCP_CATALOGS": "/opt/kory/catalogs",
        "KORY_OPERATOR_TOOL_WAIT_MS": "1000",
    }
    assert child_environment(names) == names


def test_legacy_config_attributes_and_copy_updates_reach_the_kory_fields(caplog):
    from mira.config import LLMConfig

    config = LLMConfig(provider="kory")
    with caplog.at_level("WARNING", logger="mira.deprecation"):
        config.router_acp_priority = "interactive"
    assert config.kory_priority == "interactive"
    assert "LLMConfig.router_acp_priority is deprecated" in caplog.text

    copied = config.model_copy(update={"router_acp_max_retries": 0})
    assert copied.kory_max_retries == 0
    assert "router_acp_max_retries" not in copied.__dict__
    # The new name wins when an update carries both.
    both = config.model_copy(update={"router_acp_timeout_seconds": 1, "kory_timeout_seconds": 2})
    assert both.kory_timeout_seconds == 2
