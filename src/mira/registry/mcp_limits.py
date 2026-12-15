"""Limits that keep one MCP caller from taking the service down for everyone.

* Every tool answer has a size limit. An answer over it is replaced by an error
  that tells the caller to narrow the query or page.
* Heavy read tools share a fixed number of slots per process. A call that finds
  them full is refused at once instead of queueing, so memory cannot climb until
  the kernel kills the container. Writes and server reviews are never refused.

Both limits are read from the environment on each call, so an operator changes
them without a code change.
"""

from __future__ import annotations

import logging
import os

logger = logging.getLogger(__name__)

MAX_RESPONSE_BYTES_ENV = "MIRA_MCP_MAX_RESPONSE_BYTES"
MAX_HEAVY_CALLS_ENV = "MIRA_MCP_MAX_HEAVY_CALLS"
DEFAULT_MAX_RESPONSE_BYTES = 1_000_000
DEFAULT_MAX_HEAVY_CALLS = 4

# Reads that can scan or return many records, or run model work over them.
HEAVY_TOOLS = frozenset(
    {
        "ask_source_question",
        "explain_pr_decisions",
        "get_context",
        "get_decision_chain",
        "get_live_decisions",
        "get_pair_comparisons",
        "list_missing_plain_summaries",
        "search_decisions",
        "session_conflicts",
    }
)


def _positive_int(env: str, default: int) -> int:
    raw = os.environ.get(env, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        value = 0
    if value <= 0:
        logger.warning("%s=%r is not a positive integer; using %d", env, raw, default)
        return default
    return value


def max_response_bytes() -> int:
    return _positive_int(MAX_RESPONSE_BYTES_ENV, DEFAULT_MAX_RESPONSE_BYTES)


def max_heavy_calls() -> int:
    return _positive_int(MAX_HEAVY_CALLS_ENV, DEFAULT_MAX_HEAVY_CALLS)


class HeavySlots:
    """Per-process count of heavy calls in flight. Used only on the event loop."""

    def __init__(self) -> None:
        self.in_flight = 0

    def try_acquire(self) -> bool:
        if self.in_flight >= max_heavy_calls():
            return False
        self.in_flight += 1
        return True

    def release(self) -> None:
        self.in_flight = max(0, self.in_flight - 1)


heavy_slots = HeavySlots()


def busy_text(name: str) -> str:
    return (
        f"Kory Source is busy: {heavy_slots.in_flight} heavy calls are already running, "
        f"the most this server runs at once. {name} was not run. Retry in a few seconds."
    )


def oversize_text(name: str, size: int, limit: int) -> str:
    return (
        f"The {name} answer is {size} bytes, over the {limit}-byte limit, so it was not "
        "returned. Narrow the query (more specific terms or filters, a smaller limit) "
        "or page with next_cursor where the tool offers it."
    )
