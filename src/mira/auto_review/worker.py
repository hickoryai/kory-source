"""Seat worker for the secondary reviewer.

Run this on the workstation with the logged-in router account pool. Set
``KORY_SOURCE_WORKER_HOST`` to name that host in logs; leave it unset for
generic wording. It stays stopped unless ``KORY_SOURCE_AUTO_REVIEW=1``. A box
outage stops Kory only; it does not touch Greptile.

    python -m mira.auto_review.worker

Several workers may poll one service. Each names itself in the
``X-Kory-Source-Worker`` header, and the first to claim a call runs it. The
service refuses a late answer from any other worker.

Review calls run on the relay's machine, one router process each, so this
worker runs only as many as that machine's memory holds (see
``mira.auto_review.capacity``). The rest wait in the service's queue. Set
``KORY_SOURCE_WORKER_REVIEW_LIMIT`` to choose the number.

Set ``KORY_CODE_ROOT`` to the relay's data folder and each poll also names this
workstation, with the short-lived token the relay keeps in
``workstation/association.json`` there. The service can then rank this worker
by its workstation's room. Unset, or without a usable token, polls work as
before and name no workstation.

With ``KORY_CODE_ROOT`` set, the worker also asks the relay to take the tickets
Source assigns to this workstation (see ``mira.auto_review.tickets``).

The service can also run this loop itself (``start_local_reviewer``) when the
host holds a router configuration with at least one account. It then answers
review calls and history-import batches through ``mira.auto_review.local_seat``
instead of a relay. Without that configuration nothing starts.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
import time
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import httpx

from mira.auto_review.capacity import ReviewPlaces, review_limit
from mira.auto_review.config import (
    ENV_FLAG,
    ENV_SOURCE_URL,
    ENV_TOKEN,
    MAX_ASSOCIATION_CHARS,
    flag_on,
    worker_host,
)
from mira.auto_review.diagnostics import RELAY_FAILURE_STATES
from mira.auto_review.tickets import SourceSeen, TicketLoop, is_loopback, tickets_on
from mira.db import naming
from mira.legacy_names import env as kory_env
from mira.llm.kory_model import resolution_fields
from mira.tracing import datadog
from mira.tracing.review_usage import token_fields

logger = logging.getLogger(__name__)

POLL_SECONDS = 2.0
# A healthy poll can pick up a new turn or a close even when all places are
# occupied. Keep the slower interval for paused workers and failed polls.
PICKUP_POLL_SECONDS = 1.0
# One request for work may take this long in all before the worker asks again.
POLL_TIMEOUT = 90.0
# The service keeps a thread of its shared pool on a poll until its database
# answers, even after the worker has left. After this many unanswered polls in
# a row the next one waits as long as a model call, so a long stall cannot fill
# that pool.
SHORT_POLLS = 2
_DETAIL_CHARS = 500
WORKER_HEADER = "X-Kory-Source-Worker"
ASSOCIATION_HEADER = "X-Kory-Source-Workstation-Association"
ENV_CODE_ROOT = "KORY_CODE_ROOT"
# Anything else is not a valid header value, and the client's error would quote it.
_ASSOCIATION_TOKEN = re.compile(r"[\x21-\x7e]+")
# One seat call: the relay request body and how long to wait, answered with
# the relay's status code and JSON payload.
Completer = Callable[[dict[str, Any], float], Awaitable[tuple[int, dict[str, Any]]]]
# A local reviewer that fails this many calls in a row with an outage stops
# claiming for a while, so another worker takes the calls.
OUTAGE_STREAK = 3
OUTAGE_PAUSE_SECONDS = 60.0


def new_worker_id(prefix: str = "w") -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


def _detail_text(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(value.split())[:_DETAIL_CHARS]


def _failure_detail(*parts: str) -> str:
    return ": ".join(part for part in parts if part)[:_DETAIL_CHARS]


def _source_url() -> str:
    return os.environ.get(ENV_SOURCE_URL, "").rstrip("/")


def _relay_url() -> str:
    from mira.llm.kory import _checked_relay_url

    raw = kory_env("MIRA_KORY_URL") or "http://127.0.0.1:8790"
    return _checked_relay_url(raw)


def _relay_headers() -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    token = kory_env("MIRA_KORY_TOKEN") or ""
    session = kory_env("MIRA_KORY_SESSION") or ""
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if session:
        headers["X-Kory-Agent-Session"] = session
    return headers


def _source_headers(worker: str = "") -> dict[str, str]:
    headers = {
        "Authorization": f"Bearer {os.environ.get(ENV_TOKEN, '')}",
        "Content-Type": "application/json",
    }
    if worker:
        headers[WORKER_HEADER] = worker
    return headers


class _Association:
    """The token that names this workstation, from the file the relay keeps fresh.

    The relay replaces the file about once a minute, so every poll reads it
    again. A problem is logged when it starts or changes, never with the token.
    """

    def __init__(self) -> None:
        root = os.environ.get(ENV_CODE_ROOT, "").strip()
        self._path = Path(root, "workstation", "association.json") if root else None
        self._problem = ""

    @property
    def configured(self) -> bool:
        return self._path is not None

    def headers(self) -> dict[str, str]:
        if self._path is None:
            return {}
        token, problem = self._read(self._path)
        if problem and problem != self._problem:
            logger.warning(
                "polling without a workstation association: %s (%s)", problem, self._path
            )
        self._problem = problem
        return {ASSOCIATION_HEADER: token} if token else {}

    @staticmethod
    def _read(path: Path) -> tuple[str, str]:
        """The token and "", or "" and what is wrong."""
        try:
            saved = json.loads(path.read_bytes())
        except FileNotFoundError:
            return "", "the file is missing"
        except OSError as exc:
            return "", f"the file cannot be read ({type(exc).__name__})"
        except (ValueError, RecursionError):
            return "", "the file is malformed"
        token = saved.get("token") if isinstance(saved, dict) else None
        expires_at = saved.get("expires_at") if isinstance(saved, dict) else None
        if (
            not isinstance(token, str)
            or len(token) > MAX_ASSOCIATION_CHARS
            or not _ASSOCIATION_TOKEN.fullmatch(token)
            or not isinstance(expires_at, (int, float))
            or isinstance(expires_at, bool)
            # JSON can spell these: NaN, and 1e999 for infinity.
            or (isinstance(expires_at, float) and not math.isfinite(expires_at))
        ):
            return "", "the file is malformed"
        if not expires_at > time.time():
            return "", "the token has expired"
        return token, ""


def relay_completer(http: httpx.AsyncClient, relay: str) -> Completer:
    """Forward one call to the relay over HTTP."""

    async def complete(body: dict[str, Any], timeout: float) -> tuple[int, dict[str, Any]]:
        response = await http.post(
            f"{relay}/api/agent/llm-complete",
            headers=_relay_headers(),
            json=body,
            timeout=timeout,
        )
        try:
            parsed = response.json()
        except Exception:
            parsed = {}
        return response.status_code, parsed if isinstance(parsed, dict) else {}

    return complete


def _relay_places() -> ReviewPlaces:
    """Places for the relay path. The relay's idle setting has the same name here."""
    from mira.auto_review.local_seat import conversation_idle_seconds

    return ReviewPlaces(review_limit(), conversation_idle_seconds(os.environ))


class _Outages:
    """Counts outage answers in a row for a worker that may pause."""

    def __init__(self) -> None:
        self.streak = 0
        self.paused_until = 0.0

    def note(self, error: str) -> None:
        if error != "workstation_outage":
            self.streak = 0
            return
        self.streak += 1
        if self.streak >= OUTAGE_STREAK:
            self.streak = 0
            self.paused_until = time.monotonic() + OUTAGE_PAUSE_SECONDS
            logger.warning(
                "local reviewer paused for %.0fs after %d outages in a row",
                OUTAGE_PAUSE_SECONDS,
                OUTAGE_STREAK,
            )


async def run_worker(
    *,
    client: httpx.AsyncClient | None = None,
    source: str | None = None,
    complete: Completer | None = None,
    worker: str | None = None,
    imports: bool = True,
    pause_on_outage: bool = False,
) -> int:
    """Poll for seat work and forward it to the local relay.

    Returns 0 immediately when the flag is unset, so a supervisor can leave
    the process installed before enablement. ``complete`` replaces the relay
    for a host that answers calls itself, and only the relay path limits how
    many review calls run at once. ``imports=False`` leaves history
    import work to another worker. ``pause_on_outage`` makes this worker stop
    claiming for a minute after repeated outages.
    """
    if not flag_on():
        logger.info(
            "%s is unset; seat worker staying stopped (enablement host: %s)",
            ENV_FLAG,
            worker_host(),
        )
        return 0
    in_process = source is not None
    source = _source_url() if source is None else source.rstrip("/")
    if not source or not (in_process or os.environ.get(ENV_TOKEN)):
        logger.error("seat worker needs %s and %s", ENV_SOURCE_URL, ENV_TOKEN)
        return 2
    worker = worker or new_worker_id()
    owns_client = client is None
    http = client or httpx.AsyncClient(timeout=httpx.Timeout(CALL_TIMEOUT, connect=10.0))
    places: ReviewPlaces | None = None
    # Only a worker that sends the shared token to a service names its workstation.
    association = _Association() if complete is None and not in_process else None
    seen = SourceSeen()
    tickets: asyncio.Task[None] | None = None
    if complete is None:
        relay = _relay_url()
        complete = relay_completer(http, relay)
        places = _relay_places()
        logger.info(
            "seat worker %s polling %s via %s on %s review_limit=%d",
            worker,
            source,
            relay,
            worker_host(),
            places.limit,
        )
        if association and association.configured and tickets_on():
            if is_loopback(relay):
                loop = TicketLoop(http, relay, association.headers, seen)
                tickets = asyncio.create_task(loop.run())
            else:
                logger.warning("tickets are not handed over: the relay is not on this machine")
    else:
        logger.info("seat worker %s polling %s with a local router", worker, source)
    outages = _Outages() if pause_on_outage else None
    active: dict[str, asyncio.Task[None]] = {}
    import_ids: set[str] = set()
    unanswered = 0
    try:
        while True:
            try:
                for work_id, task in list(active.items()):
                    if task.done():
                        del active[work_id]
                        import_ids.discard(work_id)
                        if places is not None:
                            places.finish(work_id)
                        try:
                            task.result()
                        except asyncio.CancelledError:
                            pass
                        except Exception:
                            logger.exception("seat work %s failed", work_id)
                # A paused worker claims nothing new. It still polls while it
                # has calls in flight, because the poll renews its claims.
                paused = outages is not None and time.monotonic() < outages.paused_until
                if paused and not active:
                    await asyncio.sleep(POLL_SECONDS)
                    continue
                # The exclusion list rides in the body, so its length is not
                # bounded by a URL.
                poll: dict[str, Any] = {
                    "exclude": list(active),
                    "import_capacity": 0 if import_ids or not imports else 1,
                }
                if paused:
                    poll["claim"] = False
                if places is not None:
                    poll.update(places.poll_fields())
                asked = time.monotonic()
                try:
                    # A total limit. The client's own limit is per read, and an
                    # in-process client has none. Running calls are other tasks.
                    async with asyncio.timeout(
                        POLL_TIMEOUT if unanswered < SHORT_POLLS else CALL_TIMEOUT
                    ):
                        response = await http.post(
                            f"{source}/api/auto-review/work",
                            headers={
                                **_source_headers(worker),
                                **(association.headers() if association else {}),
                            },
                            json=poll,
                            # The tokens go to the configured service and nowhere else.
                            follow_redirects=False,
                        )
                except (TimeoutError, httpx.ReadTimeout):
                    unanswered += 1
                    logger.warning(
                        "seat worker poll unanswered seconds=%.1f active=%d in_a_row=%d",
                        time.monotonic() - asked,
                        len(active),
                        unanswered,
                    )
                    await asyncio.sleep(POLL_SECONDS)
                    continue
                if response.status_code != 204:
                    response.raise_for_status()
                unanswered = 0
                seen.note()
                for work_id in response.headers.get("X-Kory-Superseded-Work", "").split(","):
                    if (obsolete := active.get(work_id)) is not None and not obsolete.cancelling():
                        obsolete.cancel()
                if response.status_code != 204:
                    item = response.json()
                    work_id = item["work_id"]
                    if work_id not in active:
                        if item.get("kind") == "corpus_import":
                            import_ids.add(work_id)
                        if places is not None:
                            places.start(item)
                        logger.info(
                            "auto review work received request=%s work=%s queue_wait_seconds=%.3f active=%d",
                            item.get("request_id"),
                            work_id,
                            item.get("queue_wait_seconds", 0),
                            len(active) + 1,
                        )
                        active[work_id] = asyncio.create_task(
                            _process_item(http, source, complete, item, worker, outages, places)
                        )
                        continue
                elif places is not None:
                    places.nothing_offered()
                if active:
                    await asyncio.wait(
                        active.values(),
                        timeout=POLL_SECONDS if paused else PICKUP_POLL_SECONDS,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                else:
                    await asyncio.sleep(PICKUP_POLL_SECONDS)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("seat worker poll failed")
                await asyncio.sleep(POLL_SECONDS)
    finally:
        running = [*active.values(), *([tickets] if tickets else [])]
        for task in running:
            task.cancel()
        await asyncio.gather(*running, return_exceptions=True)
        if owns_client:
            await http.aclose()


# Close calls are short. Completions use the row's own timeout plus slack.
CALL_TIMEOUT = 1860.0
CLOSE_TIMEOUT = 60.0


async def _process_item(
    http: httpx.AsyncClient,
    source: str,
    complete: Completer,
    item: dict[str, Any],
    worker: str = "",
    outages: _Outages | None = None,
    places: ReviewPlaces | None = None,
) -> None:
    started = time.monotonic()
    kind = "corpus_import" if item.get("kind") == "corpus_import" else "review_call"
    wait = item.get("queue_wait_seconds")
    tags: dict[str, Any] = {"mira.kind": kind}
    if isinstance(wait, (int, float)) and not isinstance(wait, bool) and 0 <= wait <= 86400:
        tags["mira.queue_wait_ms"] = round(wait * 1000, 1)
    try:
        # Its own trace: the poll that received the item has already ended.
        with datadog.span("mira.seat.work", tags=tags, detached=True) as work_span:
            error = await _complete_item(http, source, complete, item, worker, places)
            datadog.set_tags(work_span, {"mira.outcome": error or "ok"})
        if outages is not None:
            outages.note(error)
    finally:
        logger.info(
            "auto review relay request=%s work=%s close=%s seconds=%.3f",
            item.get("request_id"),
            item["work_id"],
            bool(item.get("close")),
            time.monotonic() - started,
        )


async def _complete_item(
    http: httpx.AsyncClient,
    source: str,
    complete: Completer,
    item: dict[str, Any],
    worker: str = "",
    places: ReviewPlaces | None = None,
) -> str:
    """Run one call and answer it. Returns the error code sent, or ""."""
    body = item.get("body") or {}
    conversation = str(body.get("conversation_id") or "")
    if places is None:
        error, answer = await _run_item(complete, item)
        await _answer(http, source, item["work_id"], answer, worker)
        return error
    dropped = True
    try:
        error, answer = await _run_item(complete, item)
        # A transport failure means no relay reply arrived.
        dropped = str(answer.get("failure_reason") or "").startswith("transport_")
    finally:
        places.finish(item["work_id"], dropped=dropped)
        if body.get("close"):
            places.close(conversation)
    accepted = await _answer(http, source, item["work_id"], answer, worker)
    if not accepted and conversation and not body.get("close"):
        # The review ended during this turn, so the service sends no close.
        # Stop the process now instead of leaving it until the relay's idle limit.
        try:
            await complete({"conversation_id": conversation, "close": True}, CLOSE_TIMEOUT)
        except httpx.HTTPError as exc:
            logger.warning("could not close an ended conversation: %s", type(exc).__name__)
        else:
            places.close(conversation)
    return error


async def _run_item(complete: Completer, item: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Run one call. Returns its error code, or "", and the answer to send."""
    body = item.get("body") or {}
    timeout = float(item.get("timeout_seconds") or 30) + 30
    is_import = item.get("kind") == "corpus_import" or item["work_id"].startswith("iw_")
    started = time.monotonic()
    try:
        status_code, payload = await complete(body, timeout)
    except httpx.TimeoutException:
        failure = {"error": "timeout", "actual_model": "unknown"}
        if not is_import:
            failure["failure_reason"] = "transport_timeout"
        return "timeout", failure
    except httpx.TransportError as exc:
        failure = {"error": "workstation_outage", "actual_model": "unknown"}
        if is_import:
            failure["detail"] = _failure_detail(type(exc).__name__, str(exc))
        elif isinstance(exc, httpx.ConnectError):
            failure["failure_reason"] = "transport_connect"
        elif isinstance(exc, httpx.ProtocolError):
            failure["failure_reason"] = "transport_protocol"
        else:
            failure["failure_reason"] = "transport_error"
        return "workstation_outage", failure
    finally:
        if item.get("request_id") and not body.get("close") and not is_import:
            logger.info(
                "auto review AI turn request=%s work=%s claim=%s stage=%s duration_seconds=%.3f",
                item["request_id"],
                item["work_id"],
                item.get("claim_id", ""),
                item.get("stage") or "unknown",
                time.monotonic() - started,
            )
    if status_code >= 400:
        state = payload.get("state")
        kind = state if isinstance(state, str) else ""
        error = (
            kind
            if kind in {"seat_exhausted", "workstation_outage", "model_mismatch", "timeout"}
            else "workstation_outage"
        )
        failure = {"error": error, "actual_model": str(payload.get("actual_model") or "unknown")}
        if is_import:
            specific = ""
            for key in ("detail", "error", "message"):
                candidate = _detail_text(payload.get(key))
                if candidate and candidate not in {
                    error,
                    "workstation outage",
                    "workstation_outage",
                }:
                    specific = candidate
                    break
            failure["detail"] = _failure_detail(f"http {status_code}", specific)
        elif 400 <= status_code <= 599:
            suffix = f":{kind}" if kind in RELAY_FAILURE_STATES else ""
            failure["failure_reason"] = f"http_{status_code}{suffix}"
        return error, failure
    if body.get("close"):
        return "", {
            "state": str(payload.get("state") or "closed"),
            "conversation_id": str(
                payload.get("conversation_id") or body.get("conversation_id") or ""
            ),
        }
    return "", {
        "text": str(payload.get("text") or ""),
        "actual_model": str(payload.get("actual_model") or "unknown"),
        "conversation": payload.get("conversation"),
        "usage": token_fields(payload.get("usage")) or None,
        **resolution_fields(payload),
    }


async def _answer(
    http: httpx.AsyncClient, source: str, work_id: str, body: dict[str, Any], worker: str = ""
) -> bool:
    """Send one answer. False when the service no longer waits for it."""
    response = await http.post(
        f"{source}/api/auto-review/work/{work_id}",
        headers=_source_headers(worker),
        json=body,
    )
    if response.status_code == 409:
        logger.info("work %s was already answered", work_id)
        return False
    response.raise_for_status()
    return True


_local_task: asyncio.Task[int] | None = None
_local_worker = ""
_local_seat: Any = None


def _local_app() -> Any:
    """The work routes alone, for the loop that runs inside the service.

    The caller is this process, so the worker mark is set without a token.
    The app is never served on a socket.
    """
    from fastapi import FastAPI

    from mira.auto_review.routes import router
    from mira.dashboard.route_timing import JobMiddleware

    app = FastAPI()
    app.add_middleware(JobMiddleware)

    @app.middleware("http")
    async def mark_worker(request: Any, call_next: Any) -> Any:
        request.state.auto_review_worker = True
        return await call_next(request)

    app.include_router(router)
    return app


async def start_local_reviewer() -> bool:
    """Run the seat worker inside the service when this host can answer calls.

    It starts only when the flag is on and ``local_seat.reviewer_available()``
    finds a router binary and a router configuration with at least one
    account. Otherwise it does nothing and logs nothing. The loop polls the
    service's own work routes in process, so it claims and answers exactly as
    an outside worker does. It takes history-import batches too, one at a
    time, with the same first-claim fencing as review calls.
    """
    global _local_task, _local_seat, _local_worker
    from mira.auto_review import local_seat

    if not flag_on() or _local_task is not None or not local_seat.reviewer_available():
        return False
    seat = local_seat.LocalSeat()
    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_local_app()),
        base_url="http://local-reviewer",
        timeout=httpx.Timeout(CALL_TIMEOUT, connect=10.0),
    )
    worker = new_worker_id("local")

    @naming.as_job("local-reviewer")
    async def run() -> int:
        try:
            return await run_worker(
                client=client,
                source="http://local-reviewer",
                complete=seat.complete,
                worker=worker,
                imports=True,
                pause_on_outage=True,
            )
        finally:
            await seat.close_all()
            await client.aclose()

    _local_seat, _local_worker = seat, worker
    _local_task = asyncio.create_task(run())
    logger.info(
        "local reviewer %s started with %d router account(s)",
        worker,
        len(local_seat.configured_accounts()),
    )
    return True


async def stop_local_reviewer() -> None:
    global _local_task, _local_seat
    task, _local_task = _local_task, None
    _local_seat = None
    if task is None:
        return
    task.cancel()
    # Its calls end with this process, so another worker need not wait for the lease.
    try:
        await asyncio.to_thread(_release_worker, _local_worker)
    except Exception:
        logger.warning("local reviewer kept its calls until their lease ends", exc_info=True)
    await asyncio.gather(task, return_exceptions=True)


def _release_worker(worker: str) -> None:
    from mira.auto_review.routes import _store

    _store().release_worker(worker)


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    datadog.setup("auto-review-worker")
    try:
        code = asyncio.run(run_worker())
    finally:
        datadog.flush()
    raise SystemExit(code)


if __name__ == "__main__":
    main()
