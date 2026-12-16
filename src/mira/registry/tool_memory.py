"""Memory and timing for each MCP tool call, so an out-of-memory kill names its cause.

Each call logs one line with its tool, duration, response size, resident memory
before and after, and the process peak. A call that raises the process peak logs
a warning that also names the tool calls in flight with it, since concurrent calls
share the peak.
"""

from __future__ import annotations

import contextlib
import itertools
import logging
import os
import resource
import sys
import time
from collections.abc import Iterator
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)

_MIB = 1024 * 1024
# A rise in the process peak smaller than this logs at info, not as a warning.
PEAK_WARN_BYTES = 16 * _MIB
_PAGE = os.sysconf("SC_PAGE_SIZE") if hasattr(os, "sysconf") else 4096
_ids = itertools.count(1)
_in_flight: dict[int, str] = {}


def rss_bytes() -> int | None:
    """Current resident memory, or ``None`` where ``/proc`` is unavailable."""
    try:
        with open("/proc/self/statm") as f:
            return int(f.read().split()[1]) * _PAGE
    except (OSError, ValueError, IndexError):
        return None


def peak_bytes() -> int:
    """The process's peak resident memory so far."""
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak if sys.platform == "darwin" else peak * 1024


def _mib(value: int | None) -> str:
    return "?" if value is None else f"{value / _MIB:.0f}"


@dataclass
class ToolCall:
    """What a tool call reports when it ends; set ``response_bytes`` once known."""

    name: str
    response_bytes: int | None = None
    error: str | None = None
    others: list[str] = field(default_factory=list)


def in_flight() -> list[str]:
    """The MCP tools running right now."""
    return sorted(_in_flight.values())


@contextlib.contextmanager
def measured(name: str) -> Iterator[ToolCall]:
    """Log one tool call's time, response size and memory when it ends."""
    call = ToolCall(name)
    call_id = next(_ids)
    _in_flight[call_id] = name
    started = time.monotonic()
    rss_before, peak_before = rss_bytes(), peak_bytes()
    try:
        yield call
    except BaseException as exc:
        call.error = type(exc).__name__
        raise
    finally:
        _in_flight.pop(call_id, None)
        call.others = sorted(_in_flight.values())
        _log(call, time.monotonic() - started, rss_before, peak_before)


def _log(call: ToolCall, seconds: float, rss_before: int | None, peak_before: int) -> None:
    try:
        peak_after = peak_bytes()
        line = (
            f"MCP tool {call.name}: {seconds:.2f}s, "
            f"{'?' if call.response_bytes is None else call.response_bytes} response bytes, "
            f"rss {_mib(rss_before)}->{_mib(rss_bytes())} MiB, peak {_mib(peak_after)} MiB"
        )
        if call.error:
            line += f", raised {call.error}"
        if peak_after - peak_before >= PEAK_WARN_BYTES:
            others = ", ".join(call.others) or "none"
            logger.warning(
                "%s; new process peak (+%s MiB) with other tools in flight: %s",
                line,
                _mib(peak_after - peak_before),
                others,
            )
        else:
            logger.info(line)
    except Exception:  # logging must never fail the call
        logger.debug("tool memory log failed", exc_info=True)
