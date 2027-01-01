"""Admin pause switch and the seat worker's poll/answer routes.

A seat worker authenticates with ``KORY_SOURCE_AUTO_REVIEW_TOKEN``, which makes
it part of the dedicated pool, or with its workstation's association token. The
worker pool decides which worker gets a review (``docs/worker-pool.md``).
An admin session pauses the path without a deploy. Neither route turns the
env flag on.
"""

from __future__ import annotations

import asyncio
import hmac
import logging
import os
import re
import time
from concurrent.futures import CancelledError as ThreadCancelled
from contextlib import suppress
from dataclasses import dataclass
from threading import Lock
from typing import TYPE_CHECKING, Annotated, Any, Literal

from anyio import CancelScope, from_thread, to_thread
from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.types import Message, Receive, Scope, Send

from mira.auto_review.config import ENV_TOKEN, MAX_ASSOCIATION_CHARS, set_paused, switch_view
from mira.auto_review.reviewer_routing import prompt_models
from mira.auto_review.store import IMPORT_TURN_SETTING, AutoReviewStore, AutoReviewWork
from mira.dashboard.auth import ASSOCIATION_HEADER
from mira.llm.kory_model import resolution_fields
from mira.registry import busy
from mira.tracing.review_usage import token_fields

if TYPE_CHECKING:
    from mira.dashboard.db import AppDatabase
    from mira.registry.import_work import ImportWorkStore
    from mira.registry.worker_pool import ReviewPool

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/auto-review", tags=["auto-review"])

_store_lock = Lock()
_route_store: AutoReviewStore | None = None

# An import request that has waited this long goes ahead of the next review call.
IMPORT_WAIT_SECONDS = 120
# How long a poll may wait for a held lock to undo an import claim.
PUT_BACK_SECONDS = 2.0
# Bound how long handing an import response to the server can hold scope locks.
IMPORT_SEND_SECONDS = 2.0

WORK_ERRORS = ("seat_exhausted", "workstation_outage", "model_mismatch", "timeout")
# A seat worker names itself here on every poll and answer. The first worker
# to claim a call owns it. A worker that sends no name shares one identity.
WORKER_HEADER = "X-Kory-Source-Worker"
_WORKER_ID = re.compile(r"[A-Za-z0-9_.:-]{1,80}")


def worker_id(request: Request) -> str:
    raw = request.headers.get(WORKER_HEADER, "").strip()
    return raw if _WORKER_ID.fullmatch(raw) else ""


@dataclass(frozen=True)
class SeatWorker:
    """Who polls or answers, from its credential."""

    id: str
    # The workstation that authenticated with its own token, or "".
    box: str = ""
    # A token sent beside the shared one. It can only name a dedicated box.
    association: str = ""

    def pool(self) -> ReviewPool | None:
        """The pool's view for this worker. None without a registry. Reads the database."""
        from mira.registry import get_registry
        from mira.registry.agent_network import get_network
        from mira.registry.worker_pool import UNNAMED, ReviewPool
        from mira.registry.workstation_pool import dedicated_workstations

        if get_registry(create=False) is None:
            return None
        boxes = get_network().workstations
        workstation = self.box
        if not workstation and 0 < len(self.association) <= MAX_ASSOCIATION_CHARS:
            try:
                named = boxes.verified_workstation(self.association)
            except Exception:
                logger.warning("could not read a workstation association", exc_info=True)
                named = ""
            workstation = named if named in dedicated_workstations() else UNNAMED
        return ReviewPool(boxes, workstation)

    @property
    def personal(self) -> bool:
        from mira.registry.workstation_pool import dedicated_workstations

        return bool(self.box) and self.box not in dedicated_workstations()


def _worker(request: Request) -> SeatWorker | None:
    if box := getattr(request.state, "review_workstation", ""):
        # The slash keeps this apart from every name a shared-token worker can send.
        return SeatWorker(f"workstation/{box}", box)
    if not getattr(request.state, "auto_review_worker", False):
        return None
    return SeatWorker(worker_id(request), association=request.headers.get(ASSOCIATION_HEADER, ""))


class PauseBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    paused: bool


class LegacyGateReplayBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_id: str = Field(pattern=r"^ar_[0-9a-f]{32}$")
    head_sha: str = Field(pattern=r"^[0-9a-f]{40}$")
    confirmed_failure: Literal["invalid_model_output"]


def _db() -> Any:
    from mira.dashboard.api import _app_db

    return _app_db


def _store() -> AutoReviewStore:
    global _route_store
    db: AppDatabase = _db()
    with _store_lock:
        if _route_store is None or _route_store._db is not db:
            # Store construction migrates the schema. Do it once for this
            # database, not on each worker poll, answer, or hand-back.
            _route_store = AutoReviewStore(db)
        return _route_store


def _import_store():
    from mira.registry import get_registry
    from mira.registry.import_work import ImportWorkStore

    registry = get_registry()
    return ImportWorkStore(registry) if registry is not None else None


def _error(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={"error": {"code": code, "message": message}})


def _admin(request: Request) -> bool:
    user = getattr(request.state, "user", None)
    return bool(user is not None and user.is_admin)


def worker_authorized(token: str) -> bool:
    expected = os.environ.get(ENV_TOKEN, "")
    if not expected or not token:
        return False
    try:
        return hmac.compare_digest(token, expected)
    except (TypeError, ValueError):
        return False


@router.get("/switch")
def get_switch(request: Request) -> JSONResponse:
    if not _admin(request):
        return _error(403, "admin_required", "An admin session is required.")
    return JSONResponse(switch_view(_db()))


@router.post("/switch")
async def post_switch(request: Request) -> JSONResponse:
    """Pause or resume enqueue and posting. Does not set the env flag."""
    if not _admin(request):
        return _error(403, "admin_required", "An admin session is required.")
    try:
        body = PauseBody.model_validate(await request.json())
    except (ValidationError, ValueError):
        return _error(422, "invalid_request", 'Body must be exactly {"paused": true|false}.')
    set_paused(_db(), body.paused)
    logger.info("auto review paused=%s", body.paused)
    return JSONResponse(switch_view(_db()))


@router.post("/replay-legacy-gate")
async def post_replay_legacy_gate(request: Request) -> JSONResponse:
    """Retry an unposted legacy gate after confirming invalid output in logs."""
    from mira.auto_review.runner import AutoReviewUnavailable, replay_legacy_gate
    from mira.review_api.snapshot import SnapshotError

    if not _admin(request):
        return _error(403, "admin_required", "An admin session is required.")
    try:
        body = LegacyGateReplayBody.model_validate(await request.json())
    except (ValidationError, ValueError):
        return _error(
            422, "invalid_request", "Supply the request ID, head SHA, and confirmed failure."
        )
    try:
        replacement = await replay_legacy_gate(body.request_id, body.head_sha)
    except AutoReviewUnavailable:
        return _error(503, "auto_review_paused", "Automatic review is paused or disabled.")
    except SnapshotError:
        return _error(502, "github_unavailable", "Could not verify the current pull request head.")
    if replacement is None:
        return _error(409, "replay_unavailable", "The request cannot be replayed for this head.")
    return JSONResponse({"request_id": replacement}, status_code=202)


class HandBackBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    claim_id: str = Field(default="", max_length=80)


class PollBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    exclude: list[str] = []
    import_capacity: int = Field(default=0, ge=0, le=1)
    # False renews this worker's claims and takes no new call.
    claim: bool = True
    # False when the worker's machine is full. It is then offered only work that
    # starts no review process: conversation closes, the next turns of the
    # conversations it lists, standalone calls and imports.
    new_reviews: bool = True
    conversations: list[str] = []


@router.post("/work")
async def poll_work(request: Request) -> Response:
    """The seat worker's next relay body, or 204 when there is nothing to run.

    The worker sends its in-flight work ids in the body. The list has no
    length cap, because the service does not cap a worker's calls. A worker
    with its own limit says when it is full.
    """
    worker = _worker(request)
    if worker is None:
        return _error(401, "worker_token_required", "The seat worker token is required.")
    try:
        body = PollBody.model_validate(await request.json())
    except (ValidationError, ValueError):
        return _error(
            422,
            "invalid_request",
            "Body must be {exclude: [...], import_capacity, claim, new_reviews, "
            "conversations: [...]}.",
        )
    return await asyncio.to_thread(_poll_work, body, worker)


def _poll_work(body: PollBody, worker: SeatWorker) -> Response:
    exclude = tuple(body.exclude)
    if not body.claim:
        # A personal workstation keeps only the calls it may still run.
        pool = worker.pool() if worker.personal else None
        _store().claim_work(worker.id, exclude, claim=False, pool=pool)
    superseded = _store().superseded_work(worker.id, exclude)
    if body.claim:
        held = None if body.new_reviews else tuple(body.conversations)
        response = _next_work(exclude, body.import_capacity, worker, held)
    else:
        response = Response(status_code=204)
    if superseded:
        response.headers["X-Kory-Superseded-Work"] = ",".join(superseded)
    return response


@router.get("/work")
def poll_work_query(
    request: Request,
    exclude: Annotated[list[str] | None, Query()] = None,
    import_capacity: Annotated[int, Query(ge=0, le=1)] = 0,
) -> Response:
    """Query form for a worker that predates the body form."""
    worker = _worker(request)
    if worker is None:
        return _error(401, "worker_token_required", "The seat worker token is required.")
    return _next_work(tuple(exclude or ()), import_capacity, worker)


def _import_overdue(imports: ImportWorkStore) -> bool:
    """Whether an admitted import has waited past ``IMPORT_WAIT_SECONDS``.

    One whose worker was lost stays leased until ``claim`` queues its retry.
    """
    now = time.time()
    overdue = imports.db.execute(
        "SELECT id FROM registry_import_work WHERE (state = 'pending' "
        "OR (state = 'leased' AND lease_until <= ? AND attempt < 2)) "
        "AND created_at <= ? AND deadline_at > ?",
        (now, now - IMPORT_WAIT_SECONDS, now),
    )
    rows = (imports.get(work_id) for (work_id,) in overdue)
    return any(row is not None and imports.admitted(row) for row in rows)


def _put_back(imports: ImportWorkStore, work_id: str) -> None:
    """Undo an import claim. If that fails, the claim ends with its lease."""
    try:
        with busy.patience(PUT_BACK_SECONDS):
            imports.hand_back(work_id)
    except Exception:
        logger.warning("import %s was not sent and keeps its lease", work_id, exc_info=True)


class _ImportResponse(JSONResponse):
    def __init__(self, imports: ImportWorkStore, item: dict) -> None:
        super().__init__(item)
        self.imports = imports
        self.work_id = item["work_id"]

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        respond = super().__call__
        started = False
        body_offered = False
        cancelled = False
        sender: asyncio.Task[None] | None = None

        async def send_response(deadline: float) -> None:
            nonlocal sender
            if cancelled:
                raise asyncio.CancelledError
            sender = asyncio.current_task()

            async def send_before_deadline(message: Message) -> None:
                nonlocal started, body_offered
                if time.monotonic() >= deadline:
                    raise TimeoutError("import handoff expired")
                if message["type"] == "http.response.start":
                    started = True
                elif message["type"] == "http.response.body":
                    body_offered = True
                await send(message)

            async with asyncio.timeout(max(0, deadline - time.monotonic())):
                await respond(scope, receive, send_before_deadline)

        def handoff() -> bool:
            # The transaction stays on this thread while the server accepts the
            # response on the event loop. Scope changes take these same locks.
            try:
                with self.imports.sending(self.work_id) as expires_at:
                    if expires_at is None:
                        return False
                    deadline = min(expires_at, time.monotonic() + IMPORT_SEND_SECONDS)
                    from_thread.run(send_response, deadline)
                    return True
            except ThreadCancelled:
                raise asyncio.CancelledError from None
            finally:
                if not body_offered:
                    _put_back(self.imports, self.work_id)

        delivery = asyncio.create_task(to_thread.run_sync(handoff))
        try:
            if await asyncio.shield(delivery):
                return
        except asyncio.CancelledError:
            cancelled = True
            if sender is not None:
                sender.cancel()
            # The delivery thread returns the claim after its transaction exits.
            with CancelScope(shield=True):
                while not delivery.done():
                    with suppress(Exception, asyncio.CancelledError):
                        await asyncio.shield(delivery)
                with suppress(asyncio.CancelledError):
                    delivery.exception()
            raise
        except Exception as exc:
            if started:
                raise
            if not isinstance(exc, (busy.RegistryBusy, TimeoutError)):
                logger.warning("could not hand off import %s", self.work_id, exc_info=True)
        await Response(status_code=204)(scope, receive, send)


def _claim_import(imports: ImportWorkStore, turn: str) -> dict | None:
    """Claim an import and record its turn. ``turn`` is what this poll read at its start."""
    item = imports.claim()
    if item is None:
        return None
    # An import records its turn before its worker sees it, and only one is out at
    # a time. So a new turn here means another instance sent one since this poll
    # began, and a review call may be due first.
    try:
        if (_db().get_setting(IMPORT_TURN_SETTING) or "") in ("", turn):
            _db().set_setting(IMPORT_TURN_SETTING, item["work_id"])
            return item
    except Exception:
        _put_back(imports, item["work_id"])
        raise
    _put_back(imports, item["work_id"])
    return None


def _next_work(
    exclude: tuple[str, ...],
    import_capacity: int,
    worker: SeatWorker,
    held: tuple[str, ...] | None = None,
) -> Response:
    store = _store()
    # Workers that omit import_capacity never receive an import envelope.
    imports = _import_store() if import_capacity and not worker.personal else None
    # Read before any claim, so a review call ends only a turn that came before it.
    turn = (_db().get_setting(IMPORT_TURN_SETTING) or "") if imports is not None else ""
    if imports is not None and not turn:
        item = None
        try:
            if _import_overdue(imports):
                # This poll claims no review call, so renew the ones in flight here.
                store.claim_work(worker.id, exclude, claim=False)
                item = _claim_import(imports, turn)
        except Exception:
            # A busy or unreachable registry must not stop the reviews.
            logger.warning("could not send an overdue import", exc_info=True)
        if item is not None:
            return _ImportResponse(imports, item)
    # Otherwise review work this worker is not already running comes first.
    # In-flight review rows stay pending until answered, so the worker's own
    # ids are excluded. The claim keeps a call another worker took out of
    # this answer, and renews this worker's claims on the excluded ids.
    pool = worker.pool()
    work = store.claim_work(worker.id, exclude, only_conversations=held, pool=pool)
    if imports is not None:
        if work is None:
            if (item := _claim_import(imports, turn)) is not None:
                return _ImportResponse(imports, item)
        elif turn and not work.is_close:
            store.end_import_turn(turn)
    if work is None:
        return Response(status_code=204)
    offer: dict[str, Any] = {
        "work_id": work.id,
        "request_id": work.request_id,
        "close": work.is_close,
        "body": work.seat_body(),
        "timeout_seconds": work.timeout_seconds,
        "queue_wait_seconds": max(0, time.time() - work.created_at),
    }
    stage = getattr(work, "stage", "")
    if stage:
        offer["stage"] = stage
    if worker.box and pool is not None:
        offer["claim_id"] = work.claim_id
        models = () if work.is_close else prompt_models(work.prompt, work.model)
        offer["pool"] = pool.terms(pool.chosen_model(models))
    return JSONResponse(offer)


@router.post("/work/{work_id}/hand-back")
def hand_back_work(work_id: str, body: HandBackBody, request: Request) -> JSONResponse:
    """Return a review call to the queue because no account here has room.

    Only the claim that holds the call can return it. The pool then skips
    that workstation for this review until it has a newer reading.
    """
    worker = _worker(request)
    if worker is None or not worker.box:
        return _error(401, "workstation_required", "A workstation association is required.")
    request_id = _store().hand_back_work(work_id, worker.id, body.claim_id, worker.box)
    if not request_id:
        return _error(409, "work_not_held", "This workstation does not hold this review call.")
    logger.info("auto review call handed back request=%s work=%s", request_id, work_id)
    return JSONResponse({"work_id": work_id, "state": "queued"})


def _answer_target(work_id: str) -> tuple[AutoReviewStore, Any, AutoReviewWork | None]:
    """Open the store for one answer and read its work row, off the event loop.

    Store construction runs schema statements and ``get_work`` is a read, so
    both run here in one worker thread. Each opens, commits and closes its
    own cursor in this thread; nothing is left open for the event loop.
    """
    store = _store()
    imports = _import_store() if work_id.startswith("iw_") else None
    return store, imports, store.get_work(work_id) if imports is None else None


def _may_answer(seat: SeatWorker, work: AutoReviewWork) -> bool:
    """Whether a personal workstation may still run the review. If not, its call is released."""
    pool = seat.pool()
    return pool is not None and not _store().release_barred(seat.id, pool, (work.id,))


def _record_import_answer(imports: Any, work_id: str, payload: dict[str, Any]) -> tuple[bool, str]:
    """Answer one import call and read its state back, in one worker thread."""
    if not imports.answer(work_id, payload):
        return False, ""
    return True, imports.get(work_id.partition(":")[0])["state"]


@router.post("/work/{work_id}")
async def answer_work(work_id: str, request: Request) -> JSONResponse:
    """Record one relay completion, a conversation close, or a seat failure.

    Every database step runs in a worker thread as a whole transaction, so a
    slow database or a held connection lock never stalls the event loop. The
    request body is read on the loop between those steps, so a slow client
    never holds a transaction open. If the request is cancelled while a step
    runs, the handler stops waiting but the thread still commits or rolls
    back the transaction it opened and releases its lock.
    """
    seat = _worker(request)
    if seat is None:
        return _error(401, "worker_token_required", "The seat worker token is required.")
    if seat.personal and work_id.startswith("iw_"):
        return _error(404, "work_not_found", "No such work item.")
    worker, claimed_only = seat.id, bool(seat.box)
    store, imports, work = await asyncio.to_thread(_answer_target, work_id)
    is_import = imports is not None
    if work is None and not is_import:
        return _error(404, "work_not_found", "No such work item.")
    try:
        raw = await request.json()
    except Exception:
        return _error(422, "invalid_request", "Body must be JSON.")
    if not isinstance(raw, dict):
        return _error(422, "invalid_request", "Body must be a JSON object.")
    if work is not None and seat.personal and not await asyncio.to_thread(_may_answer, seat, work):
        return _error(409, "work_not_held", "This workstation may no longer run this review.")
    # A workstation answers for one claim, so a late result of an earlier one is refused.
    claim_id = str(raw.get("claim_id") or "") if claimed_only else None
    import_state = ""
    if "error" in raw:
        code = str(raw.get("error") or "")
        if code not in WORK_ERRORS:
            return _error(422, "invalid_request", "Unknown work error.")
        actual_model = str(raw.get("actual_model") or "unknown")
        if is_import:
            failure = {"error": code, "actual_model": actual_model}
            if isinstance(raw.get("detail"), str):
                failure["detail"] = raw["detail"]
            accepted, import_state = await asyncio.to_thread(
                _record_import_answer, imports, work_id, failure
            )
        else:
            accepted = await asyncio.to_thread(
                store.answer_work,
                work_id,
                actual_model=actual_model,
                error_code=code,
                failure_reason=raw.get("failure_reason"),
                worker=worker,
                claim_id=claim_id,
            )
        content: dict[str, Any] = {"work_id": work_id, "state": "failed", "error": code}
    elif work is not None and (work.is_close or raw.get("state") == "closed"):
        accepted = await asyncio.to_thread(
            store.answer_work,
            work_id,
            state=str(raw.get("state") or "closed"),
            worker=worker,
            claim_id=claim_id,
        )
        content = {"work_id": work_id, "state": "answered"}
    else:
        text = raw.get("text")
        actual = raw.get("actual_model")
        if not isinstance(text, str) or not text.strip():
            return _error(
                422,
                "invalid_request",
                "Body must include text and actual_model, or an error.",
            )
        if not isinstance(actual, str) or not actual.strip():
            return _error(
                422,
                "invalid_request",
                "Body must include text and actual_model, or an error.",
            )
        conversation = raw.get("conversation")
        if conversation is not None and not isinstance(conversation, dict):
            return _error(422, "invalid_request", "conversation must be an object.")
        resolution = resolution_fields(raw)
        if is_import:
            accepted, import_state = await asyncio.to_thread(
                _record_import_answer,
                imports,
                work_id,
                {"text": text, "actual_model": actual, **resolution},
            )
        else:
            accepted = await asyncio.to_thread(
                store.answer_work,
                work_id,
                text=text,
                actual_model=actual,
                conversation=conversation,
                resolution=resolution,
                usage=token_fields(raw.get("usage")),
                worker=worker,
                claim_id=claim_id,
            )
        content = {"work_id": work_id, "state": "answered"}
    if not accepted:
        return _error(409, "work_not_pending", "This work item is no longer waiting for an answer.")
    if is_import:
        content["state"] = import_state
    return JSONResponse(content)
