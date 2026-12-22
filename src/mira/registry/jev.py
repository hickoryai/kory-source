"""Optional TypeSafe screening. Only local code maps scores back to records."""

from __future__ import annotations

import asyncio
import logging
import os
import tempfile
import threading
import time
from collections.abc import Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

import httpx

from mira.tracing import datadog

logger = logging.getLogger(__name__)

POOL_SIZE = 24
# Search may promote at most this many records. A cursor carries them.
MAX_PROMOTED = 8
# The longest a search may spend on Jev. The search deadline is extended by
# the time actually spent, so lexical work keeps its own budget.
SEARCH_SECONDS = 1.5
MAX_RESPONSE_BYTES = 1 << 20
THRESHOLD = 0.5
SEARCH = "Does this decision govern or directly apply to the request, even if phrased differently?"
CONFLICT = "Could the proposed change contradict, narrow or reverse this decision?"
_workers = ThreadPoolExecutor(max_workers=4, thread_name_prefix="jev")
_slots = threading.BoundedSemaphore(4)


@dataclass
class SearchPool:
    """Public excerpts to score after the search reader has closed."""

    public: list[dict] = field(repr=False)
    # The code-only answer: every word match, best first.
    word_ids: list[str] = field(default_factory=list)


@dataclass
class Call:
    """What one request did. Counts, scores and timings only, never its text."""

    mode: str = ""  # search | conflict
    outcome: str = ""  # ok | timeout | busy | error | skipped
    latency_ms: float = 0.0
    pool_size: int = 0
    # Each flagged id and its score.
    scores: dict[str, float] = field(default_factory=dict)


def _path() -> Path:
    return Path(os.environ.get("MIRA_INDEX_DIR", "/data/indexes")) / ".jev-key"


def key() -> str:
    try:
        return _path().read_text(encoding="ascii").strip()
    except (OSError, UnicodeError):
        return ""


@contextmanager
def settings_lock() -> Iterator[None]:
    """Reject overlapping updates across workers sharing the index volume."""
    import fcntl

    path = _path().with_suffix(".lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def save(value: str) -> None:
    """Atomic rotation on the private runtime volume. Disable removes the key."""
    path = _path()
    if not value:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        try:
            tmp.write(value.encode("ascii"))
            tmp.close()
            os.replace(tmp.name, path)
        finally:
            Path(tmp.name).unlink(missing_ok=True)


def _post(url: str, *, headers: dict, json: dict, timeout: float) -> httpx.Response:
    """POST bounded by ``timeout`` in total, not only per connect, read or write.

    A server that trickles bytes would otherwise keep a worker, and its slot,
    busy without limit.
    """
    deadline = time.monotonic() + timeout

    async def send() -> httpx.Response:
        # Cancel the transport even if it stops yielding chunks mid-response.
        async with (
            asyncio.timeout(deadline - time.monotonic()),
            httpx.AsyncClient(timeout=timeout) as client,
            client.stream("POST", url, headers=headers, json=json) as response,
        ):
            body = bytearray()
            async for chunk in response.aiter_bytes(chunk_size=65536):
                if time.monotonic() >= deadline:
                    raise httpx.ReadTimeout("Jev response exceeded its deadline")
                if len(chunk) > MAX_RESPONSE_BYTES - len(body):
                    raise ValueError("Jev response too large")
                body += chunk
            return httpx.Response(
                response.status_code, content=bytes(body), request=response.request
            )

    # Scoring and key validation both run on worker threads.
    try:
        return asyncio.run(send())
    except TimeoutError as exc:
        raise httpx.ReadTimeout("Jev response exceeded its deadline") from exc


def request_scores(
    token: str, state: str, instruction: str, texts: list[str], timeout: float
) -> list[float]:
    questions = {
        f"d{i}": {"type": "noul", "instructions": {"question": instruction, "decision": text}}
        for i, text in enumerate(texts)
    }
    response = _post(
        "https://api.typesafe.ai/v1/systemone",
        headers={"Authorization": f"Bearer {token}"},
        json={"model": "jev-latest", "state": state[:2000], "questions": questions},
        timeout=timeout,
    )
    response.raise_for_status()
    answers = response.json()["answers"]
    scores = []
    for name in questions:
        answer = answers[name]
        score = answer["noul"]
        if answer["type"] != "noul" or type(score) not in (int, float) or not 0 <= score <= 1:
            raise ValueError("Invalid Jev score")
        scores.append(float(score))
    return scores


def excerpt(row: dict) -> str:
    return "\n".join(str(row.get(k) or "") for k in ("title", "summary", "body"))[:1000]


_ERRORS = (TimeoutError, httpx.HTTPError, ValueError, LookupError, TypeError)


@contextmanager
def _measured(call: Call, public: list[dict]) -> Iterator[None]:
    """Fill in ``call`` and trace it. A failed request ends the block quietly."""
    call.pool_size = len(public)
    call.outcome = "error"
    began, at = time.monotonic(), time.time()
    try:
        yield
    except _ERRORS as exc:
        if isinstance(exc, (TimeoutError, httpx.TimeoutException)):
            call.outcome = "timeout"
    finally:
        call.latency_ms = (time.monotonic() - began) * 1000
        datadog.record_wait(
            "mira.jev.call", at, tags={"mira.kind": call.mode, "mira.outcome": call.outcome}
        )


def _submit(
    token: str, state: str, instruction: str, public: list[dict], budget: float, call: Call
) -> Future | None:
    if not public or budget <= 0:
        call.outcome = "skipped"
        return None
    if not _slots.acquire(blocking=False):
        logger.warning("Jev skipped: every request slot is busy")
        call.outcome = "busy"
        return None
    try:
        future = _workers.submit(
            request_scores, token, state, instruction, [excerpt(r) for r in public], budget
        )
    except RuntimeError:
        _slots.release()
        return None
    future.add_done_callback(lambda _: _slots.release())
    return future


def _flagged(public: list[dict], scores: list[float], call: Call) -> list[str]:
    order = sorted(range(len(scores)), key=scores.__getitem__, reverse=True)
    call.scores = {public[i]["id"]: scores[i] for i in order if scores[i] >= THRESHOLD}
    call.outcome = "ok"
    return list(call.scores)


def rank(
    token: str,
    state: str,
    instruction: str,
    public: list[dict],
    budget: float,
    call: Call | None = None,
) -> list[str]:
    """Ids scoring at least ``THRESHOLD``, best first. Any failure returns [].

    ``call``, when given, is filled in with what the request did.
    """
    call = call or Call()
    with _measured(call, public):
        future = _submit(token, state, instruction, public, budget, call)
        if future is not None:
            return _flagged(public, future.result(timeout=budget), call)
    return []


async def rank_async(
    token: str,
    state: str,
    instruction: str,
    public: list[dict],
    budget: float,
    call: Call | None = None,
) -> list[str]:
    """``rank`` without holding an event-loop executor thread while waiting."""
    call = call or Call()
    with _measured(call, public):
        future = _submit(token, state, instruction, public, budget, call)
        if future is not None:
            scores = await asyncio.wait_for(asyncio.wrap_future(future), budget)
            return _flagged(public, scores, call)
    return []
