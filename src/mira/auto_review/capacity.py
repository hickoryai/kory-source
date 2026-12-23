"""How many review calls a relay worker's machine can run at once.

Each review call runs its own router process on the relay's machine, and a kept
conversation holds its process between turns. ``ReviewPlaces`` counts those
processes: one place for a one-off call, and one for a kept conversation
however many turns it takes. When no place is free the worker asks only for
work that needs no new one, and the other calls wait in the service's queue.

Standalone judgments and history imports take no place and are never held back.
"""

from __future__ import annotations

import logging
import os
import re
import time
from collections.abc import Callable
from typing import Any

logger = logging.getLogger(__name__)

ENV_REVIEW_LIMIT = "KORY_SOURCE_WORKER_REVIEW_LIMIT"
# A router process tree peaks below 1 GiB. Half the memory stays free for
# everything else on the machine, so each place needs 2 GiB of the total.
BYTES_PER_PLACE = 2 * 1024**3


def total_memory_bytes() -> int:
    """Physical memory of this machine, or 0 when it cannot be read."""
    try:
        return max(0, os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES"))
    except (AttributeError, OSError, ValueError):
        return 0


def review_limit() -> int:
    """Places on this machine: the environment's number, or one per 2 GiB."""
    raw = os.environ.get(ENV_REVIEW_LIMIT, "").strip()
    if re.fullmatch(r"[0-9]+", raw) and int(raw) > 0:
        return int(raw)
    if raw:
        logger.warning(
            "%s is not a positive integer; using this machine's memory", ENV_REVIEW_LIMIT
        )
    memory = total_memory_bytes()
    if not memory:
        logger.warning("could not read this machine's memory; set %s", ENV_REVIEW_LIMIT)
    return max(1, memory // BYTES_PER_PLACE)


class ReviewPlaces:
    """The review router processes one relay worker accounts for.

    ``idle_seconds`` is how long the relay keeps an unused conversation. A
    conversation whose close never arrives gives its place back after that.
    """

    def __init__(
        self,
        limit: int,
        idle_seconds: float,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.limit = limit
        self._idle_seconds = idle_seconds
        self._monotonic = monotonic
        # Work id to its conversation id, or "" for a one-off call.
        self._running: dict[str, str] = {}
        # Conversation id to when its last turn ended.
        self._kept: dict[str, float] = {}
        self._waiting = False

    def start(self, item: dict[str, Any]) -> None:
        """Count one received item. Work that needs no place is ignored."""
        body = item.get("body") or {}
        if not item.get("request_id") or item.get("kind") == "corpus_import" or body.get("close"):
            return
        conversation = str(body.get("conversation_id") or "")
        self._running[item["work_id"]] = conversation
        if conversation:
            self._kept[conversation] = self._monotonic()

    def finish(self, work_id: str, *, dropped: bool = False) -> None:
        """A call ended. Safe to repeat.

        A kept conversation keeps its place, because its process still runs.
        ``dropped`` means the connection to the relay ended without a reply,
        and the relay stops the process of a caller that is gone.
        """
        conversation = self._running.pop(work_id, "")
        if conversation in self._kept:
            self._kept[conversation] = self._monotonic()
            if dropped:
                self.close(conversation)

    def close(self, conversation: str) -> None:
        """The relay stopped this conversation's process."""
        self._kept.pop(conversation, None)

    def conversations(self) -> list[str]:
        """Conversations that hold a place. One idle past the limit is dropped."""
        busy = set(self._running.values())
        oldest = self._monotonic() - self._idle_seconds
        self._kept = {
            key: ended for key, ended in self._kept.items() if key in busy or ended > oldest
        }
        return list(self._kept)

    def used(self) -> int:
        kept = self.conversations()
        # A call still running on a closed conversation holds its place.
        return len(kept) + sum(
            1 for conversation in self._running.values() if conversation not in self._kept
        )

    def poll_fields(self) -> dict[str, Any]:
        """What a poll adds so the service offers only work that fits."""
        used = self.used()
        full = used >= self.limit
        if full and not self._waiting:
            self._waiting = True
            self._log("review calls are at this machine's limit; new ones wait in the queue", used)
        return {"new_reviews": not full, "conversations": self.conversations()}

    def nothing_offered(self) -> None:
        """An empty poll. With a free place, no review call is waiting for one."""
        used = self.used()
        if self._waiting and used < self.limit:
            self._waiting = False
            self._log("review calls are below this machine's limit again", used)

    def _log(self, message: str, used: int) -> None:
        logger.info(
            "%s places=%d limit=%d running=%d conversations=%d",
            message,
            used,
            self.limit,
            len(self._running),
            len(self._kept),
        )
