"""Ask the local relay to take the tickets Kory Source assigns to this workstation.

The relay claims tickets, starts their sessions and reports on them, but only
when it is asked. The review worker is the clock: every 20 seconds it posts
``{}`` to the relay's loopback route, then posts each assignment ID that comes
back. It never claims a ticket, never calls Source's ticket routes and never
starts a session itself.

It runs beside review polling with its own tasks and time limits, so a slow
relay answer here delays no review. ``KORY_SOURCE_WORKER_TICKETS=0`` stops it.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import os
import re
import time
from collections.abc import Callable
from functools import partial
from typing import Any
from urllib.parse import urlsplit

import httpx

logger = logging.getLogger(__name__)

ENV_TICKETS = "KORY_SOURCE_WORKER_TICKETS"
TICKET_PATH = "/api/internal/ticket-dispatch"
ROUND_SECONDS = 20.0
# A relay that is not set up for tickets is asked less often.
NOT_READY_SECONDS = 60.0
LIST_TIMEOUT = 30.0
ASSIGNMENT_TIMEOUT = 180.0
MAX_OPEN = 4
# The relay needs Source for every step, so it is not asked during an outage.
SOURCE_FRESH_SECONDS = 120.0
_ASSIGNMENT_ID = re.compile(r"[0-9a-f]{32}")


def tickets_on() -> bool:
    """On by default. Any value other than ``1`` stops it, also a mistyped one."""
    return os.environ.get(ENV_TICKETS, "1").strip() == "1"


def is_loopback(url: str) -> bool:
    host = urlsplit(url).hostname or ""
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class SourceSeen:
    """When Source last answered a review poll."""

    def __init__(self) -> None:
        self._at: float | None = None

    def note(self) -> None:
        self._at = time.monotonic()

    def recent(self) -> bool:
        return self._at is not None and time.monotonic() - self._at <= SOURCE_FRESH_SECONDS


class TicketLoop:
    """One round every 20 seconds. No round waits for an assignment request."""

    def __init__(
        self,
        http: httpx.AsyncClient,
        relay: str,
        association: Callable[[], dict[str, str]],
        source: SourceSeen,
    ) -> None:
        self._http = http
        self._url = f"{relay}{TICKET_PATH}"
        self._association = association
        self._source = source
        self._open: dict[str, asyncio.Task[None]] = {}
        # IDs that found no free place, oldest first.
        self._waiting: dict[str, None] = {}
        self._said: dict[str, str] = {}
        self._stopping = False

    async def run(self) -> None:
        try:
            while True:
                try:
                    pause = await self._round()
                except Exception:
                    logger.exception("ticket round failed")
                    pause = ROUND_SECONDS
                await asyncio.sleep(pause)
        finally:
            self._stopping = True
            for task in self._open.values():
                task.cancel()
            await asyncio.gather(*self._open.values(), return_exceptions=True)

    def _say(self, about: str, text: str, level: int = logging.WARNING) -> None:
        """Log a state when it starts or changes, not on every round."""
        if self._said.get(about) != text:
            self._said[about] = text
            logger.log(level, "ticket dispatch %s: %s", about, text)

    async def _post(self, body: dict[str, str], limit: float) -> tuple[int, Any] | None:
        """The relay's status and JSON body, or None without an association."""
        headers = self._association()
        if not headers:
            return None
        # A total limit. The client's own limit is per read.
        async with asyncio.timeout(limit):
            response = await self._http.post(
                self._url, headers=headers, json=body, timeout=limit, follow_redirects=False
            )
        try:
            return response.status_code, response.json()
        except ValueError:
            return response.status_code, None

    async def _round(self) -> float:
        """Ask once and start what fits. Returns how long to wait for the next round."""
        if not self._source.recent():
            return ROUND_SECONDS
        try:
            answer = await self._post({}, LIST_TIMEOUT)
        except (TimeoutError, httpx.HTTPError) as exc:
            self._say("relay", f"no answer ({type(exc).__name__})")
            return ROUND_SECONDS
        if answer is None:
            return ROUND_SECONDS  # The association reader logs why.
        status, payload = answer
        if status in (404, 503):
            self._say("relay", f"not set up for tickets (http {status})", logging.INFO)
            return NOT_READY_SECONDS
        listed = payload.get("assignments") if isinstance(payload, dict) else None
        if status != 200 or not isinstance(listed, list):
            self._say("relay", f"unusable answer (http {status})")
            return ROUND_SECONDS
        self._say("relay", "ready", logging.INFO)
        valid = (
            each for each in listed if isinstance(each, str) and _ASSIGNMENT_ID.fullmatch(each)
        )
        self._start(list(dict.fromkeys(valid)))
        return ROUND_SECONDS

    def _start(self, ids: list[str]) -> None:
        self._said = {
            key: text
            for key, text in self._said.items()
            if key == "relay" or key in ids or key in self._open
        }
        # Keep the order of those already waiting, and add the new ones behind them.
        self._waiting = {
            key: None for key in (*self._waiting, *ids) if key in ids and key not in self._open
        }
        self._fill()

    def _fill(self) -> None:
        """Start waiting IDs while there is a free place."""
        if self._stopping or not self._source.recent():
            return
        for key in list(self._waiting)[: MAX_OPEN - len(self._open)]:
            del self._waiting[key]
            task = asyncio.create_task(self._hand_over(key))
            self._open[key] = task
            task.add_done_callback(partial(self._ended, key))

    def _ended(self, key: str, _task: asyncio.Task[None]) -> None:
        """Give the place of a finished request to the next ID, not to the next round."""
        self._open.pop(key, None)
        self._fill()

    async def _hand_over(self, assignment_id: str) -> None:
        """Pass one assignment to the relay. A later round asks again after any failure."""
        try:
            answer = await self._post({"assignment_id": assignment_id}, ASSIGNMENT_TIMEOUT)
        except (TimeoutError, httpx.HTTPError) as exc:
            self._say(assignment_id, f"no answer ({type(exc).__name__})")
            return
        except Exception:
            logger.exception("ticket assignment %s failed", assignment_id)
            return
        if answer is None:
            return
        status, payload = answer
        if status in (200, 202):
            state = payload.get("status") if isinstance(payload, dict) else None
            known = state if state in ("started", "shipped", "pending") else "answered"
            self._say(assignment_id, known, logging.INFO)
        else:
            self._say(assignment_id, f"refused (http {status})")
