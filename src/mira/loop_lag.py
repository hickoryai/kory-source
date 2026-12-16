"""Event-loop stall probe: logs whenever the HTTP event loop stops answering.

One blocked loop stalls every request on the instance at once. A probe sleeps
``INTERVAL_SECONDS`` and measures how late it woke. A wake later than
``WARN_SECONDS`` logs one warning with the delay and the MCP tools in flight,
so the call that held the loop is named in production logs.
"""

from __future__ import annotations

import asyncio
import logging
import time

from mira.registry import tool_memory

logger = logging.getLogger(__name__)

INTERVAL_SECONDS = 0.25
WARN_SECONDS = 1.0


async def watch(*, interval: float = INTERVAL_SECONDS, warn: float = WARN_SECONDS) -> None:
    """Run until cancelled."""
    while True:
        started = time.monotonic()
        await asyncio.sleep(interval)
        late = time.monotonic() - started - interval
        if late >= warn:
            tools = ", ".join(tool_memory.in_flight()) or "none"
            logger.warning("Event loop blocked %.2fs; MCP tools in flight: %s", late, tools)
