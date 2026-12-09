"""Deprecated router-acp names that still work, each with a one-time warning.

Kory Source once called its seat provider "router-acp", after the router that
became the kory CLI. The kory names replace them. The old names below keep
working so an upgrade breaks nothing; each logs one deprecation warning per
process. When both the old and the new name are set, the new name wins.
"""

from __future__ import annotations

import logging
import os
import threading

logger = logging.getLogger("mira.deprecation")

KORY_PROVIDER = "kory"
LEGACY_PROVIDERS = frozenset({"router-acp", "router_acp"})
KORY_PROVIDERS = frozenset({KORY_PROVIDER, *LEGACY_PROVIDERS})

# Environment variables: new name -> old name.
ENV_ALIASES: dict[str, str] = {
    "MIRA_KORY_URL": "MIRA_ROUTER_ACP_URL",
    "MIRA_KORY_TOKEN": "MIRA_ROUTER_ACP_TOKEN",
    "MIRA_KORY_SESSION": "MIRA_ROUTER_ACP_SESSION",
    "MIRA_KORY_ALLOW_UNTRACED": "MIRA_ROUTER_ACP_ALLOW_UNTRACED",
    # Benchmark harness settings (tests/benchmarks).
    "MIRA_KORY_RELAY_ENTRY": "MIRA_ROUTER_ACP_RELAY_ENTRY",
    "MIRA_KORY_PORT": "MIRA_ROUTER_ACP_PORT",
    "MIRA_KORY_BENCH_LIMIT": "MIRA_ROUTER_ACP_BENCH_LIMIT",
}

# ``llm`` config keys: old name -> new name.
CONFIG_KEY_ALIASES: dict[str, str] = {
    f"router_acp_{suffix}": f"kory_{suffix}"
    for suffix in (
        "url",
        "token",
        "session",
        "timeout_seconds",
        "max_retries",
        "priority",
        "conversations",
        "conversation_idle_seconds",
    )
}

_LEGACY_CODE_PREFIX = "router_acp_"
_warned: set[str] = set()
_lock = threading.Lock()


def warn_deprecated(old: str, new: str) -> None:
    """Log once per process that ``old`` is deprecated in favor of ``new``."""
    with _lock:
        if old in _warned:
            return
        _warned.add(old)
    logger.warning("%s is deprecated; use %s instead.", old, new)


def env(name: str) -> str | None:
    """Read a kory environment variable, falling back to its deprecated name."""
    value = os.environ.get(name)
    if value:
        return value
    old = ENV_ALIASES.get(name)
    if old is None:
        return value
    legacy = os.environ.get(old)
    if legacy:
        warn_deprecated(old, name)
        return legacy
    return value


def is_kory_provider(provider: str | None) -> bool:
    """True for ``kory`` and its deprecated spellings."""
    return provider in KORY_PROVIDERS


def canonical_provider(provider: str) -> str:
    if provider in LEGACY_PROVIDERS:
        warn_deprecated(f"llm.provider {provider!r}", f"llm.provider {KORY_PROVIDER!r}")
        return KORY_PROVIDER
    return provider


def canonical_code(code: str) -> str:
    """Map a stored or matched ``router_acp_*`` error code to its ``kory_*`` name."""
    if code.startswith(_LEGACY_CODE_PREFIX):
        return "kory_" + code[len(_LEGACY_CODE_PREFIX) :]
    return code
