"""Structured stdout lines that measure the automatic review line.

Each line is a single JSON object that a log collector (for example Cloud
Logging, which reads it as ``jsonPayload``) can turn into a metric:

    {"event": "review_queue", "queued_reviews": 3, "running_reviews": 2,
     "oldest_review_age_seconds": 184.2, "waiting_calls": 1,
     "oldest_call_wait_seconds": 12.5}
    {"event": "review_finished", "role": "gate", "outcome": "posted",
     "queued_to_finished_seconds": 412.7, "run_seconds": 398.1}

``REVIEW_QUEUE_FIELDS`` and ``REVIEW_FINISHED_FIELDS`` are the contract a
log-based metric filters on. Change them only together with whatever reads
them, and with ``docs/review-queue-metrics.md``. A finished review also writes
one ``review_usage`` line (``mira.tracing.review_usage``).

The lines hold numbers, the reviewer role and the outcome. They never name a
repository, a pull request, a person or a request. A failed write is swallowed.
"""

from __future__ import annotations

import json
import logging
import sys
from dataclasses import asdict, dataclass
from typing import Any

from mira.tracing.review_usage import ReviewUsage, publish

logger = logging.getLogger(__name__)

QUEUE_EVENT = "review_queue"
FINISHED_EVENT = "review_finished"
REVIEW_QUEUE_FIELDS = (
    "event",
    "queued_reviews",
    "running_reviews",
    "oldest_review_age_seconds",
    "waiting_calls",
    "oldest_call_wait_seconds",
)
REVIEW_FINISHED_FIELDS = (
    "event",
    "role",
    "outcome",
    "queued_to_finished_seconds",
    "run_seconds",
)


@dataclass(frozen=True)
class QueueSnapshot:
    queued_reviews: int
    running_reviews: int
    oldest_review_age_seconds: float
    waiting_calls: int
    oldest_call_wait_seconds: float


def review_usage(usage: ReviewUsage, *, role: str, outcome: str) -> None:
    """Write what one ended review sent to and got from its models, and send its metrics."""
    _emit(publish(usage, role=role, outcome=outcome))


def _emit(record: dict[str, Any]) -> None:
    try:
        sys.stdout.write(json.dumps(record, separators=(",", ":")) + "\n")
        sys.stdout.flush()
    except Exception:
        logger.debug("%s line not written", record.get("event"), exc_info=True)


def review_queue(snapshot: QueueSnapshot) -> None:
    """Write the state of the line for one minute."""
    record = asdict(snapshot)
    for name in ("oldest_review_age_seconds", "oldest_call_wait_seconds"):
        record[name] = round(record[name], 1)
    _emit({"event": QUEUE_EVENT, **record})


def review_call_offered(seconds: float) -> None:
    """Measure from queue insertion to the server building the worker's response."""
    _emit({"event": "review_call_offered", "ready_to_offer_seconds": round(max(0.0, seconds), 3)})


def review_finished(
    *, role: str, outcome: str, queued_at: float, started_at: float, finished_at: float
) -> None:
    """Write one finished review. ``started_at`` is 0 for a review that never ran."""
    run = finished_at - started_at if started_at > 0 else 0.0
    _emit(
        {
            "event": FINISHED_EVENT,
            "role": role,
            "outcome": outcome,
            "queued_to_finished_seconds": round(max(0.0, finished_at - queued_at), 1),
            "run_seconds": round(max(0.0, run), 1),
        }
    )
