"""Source intake, worker handoff and administrator pause for ticket execution."""

from __future__ import annotations

import asyncio
import hmac
import logging
import os
import time
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from mira.dashboard.auth import ASSOCIATION_HEADER
from mira.db import naming
from mira.registry.agent_network import get_network
from mira.registry.agents_api import _call, _user
from mira.registry.shared_tooling_jobs import SCAN_SECONDS
from mira.registry.ticket_dispatch import REPOSITORY, DispatchConfig, ProgressState, TicketDispatch
from mira.registry.ticket_evidence import EvidenceUnavailable, TicketEvidence
from mira.review_api.tokens import transport_allowed

router = APIRouter(tags=["ticket dispatch"])
logger = logging.getLogger(__name__)
INTAKE_PATH = "/api/registry/ticket-dispatch/intake"
WORKER_PATH = "/api/auto-review/tickets"
ADMIN_PATH = "/api/registry/ticket-dispatch/pause"
MAX_COUNTER = 2**63 - 1


class StrictBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Intake(StrictBody):
    repository: str = Field(pattern=f"^{REPOSITORY.pattern}$", max_length=201)
    issue_id: str = Field(min_length=36, max_length=36)
    legacy_started: bool


class Claim(StrictBody):
    claim_id: str = Field(pattern=r"^[0-9a-f]{32}$")


class Policy(Claim):
    operation: Literal["launch", "privileged_step"] = "launch"


class Receipt(Claim):
    outcome: Literal["started", "unknown", "not_started"]
    session_id: str = Field(default="", max_length=200)
    reason: Literal["", "capacity_lost", "policy_denied", "launch_failed"] = ""

    def fields_match_outcome(self) -> bool:
        return (self.outcome == "started") == bool(self.session_id) and (
            self.outcome == "not_started"
        ) == bool(self.reason)


class Progress(Claim):
    sequence: int = Field(ge=1, le=MAX_COUNTER)
    progress: int = Field(ge=0, le=MAX_COUNTER)
    state: ProgressState
    pr_number: int = Field(default=0, ge=0, le=9_999_999_999)
    merge_sha: str = Field(default="", pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})?$")


class Pause(StrictBody):
    paused: bool


def dispatcher(*, evidence: TicketEvidence | None = None) -> TicketDispatch:
    return TicketDispatch(get_network(), DispatchConfig.from_env(), evidence)


def _dispatch_call(service: TicketDispatch, method, *args, **kwargs):
    try:
        return _call(method, *args, **kwargs)
    except EvidenceUnavailable:
        raise HTTPException(
            status_code=503, detail="Ticket evidence is temporarily unavailable"
        ) from None
    finally:
        service.evidence.close()


def _secure(request: Request) -> None:
    if not transport_allowed(request):
        raise HTTPException(status_code=403, detail="Ticket dispatch credentials require HTTPS")


@router.post(INTAKE_PATH)
def intake(body: Intake, request: Request) -> dict:
    _secure(request)
    expected = os.environ.get("KORY_SOURCE_TICKET_INTAKE_TOKEN", "")
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    if (
        not expected
        or scheme.lower() != "bearer"
        or not hmac.compare_digest(token.strip().encode(), expected.encode())
    ):
        raise HTTPException(status_code=401, detail="Ticket intake token required")
    try:
        issue_id = str(UUID(body.issue_id))
    except ValueError:
        raise HTTPException(status_code=422, detail="Expected a stable Linear issue UUID") from None
    service = _call(dispatcher)
    return _dispatch_call(
        service,
        service.intake,
        body.repository,
        issue_id,
        legacy_started=body.legacy_started,
    )


def _worker(request: Request) -> str:
    _secure(request)
    if not getattr(request.state, "auto_review_worker", False):
        raise HTTPException(status_code=401, detail="Review worker token required")
    token = request.headers.get(ASSOCIATION_HEADER, "")
    workstation = get_network().workstations.verified_workstation(token) if len(token) < 256 else ""
    if not workstation:
        raise HTTPException(status_code=403, detail="A live workstation association is required")
    return workstation


Worker = Annotated[str, Depends(_worker)]


@router.get(WORKER_PATH)
def poll(workstation: Worker) -> dict:
    service = _call(dispatcher)
    return _call(service.poll, workstation)


@router.post(WORKER_PATH + "/{assignment_id}/claim")
def claim(assignment_id: str, workstation: Worker) -> dict:
    service = _call(dispatcher)
    return _dispatch_call(service, service.claim, assignment_id, workstation)


@router.post(WORKER_PATH + "/{assignment_id}/launch-policy")
def launch_policy(assignment_id: str, body: Policy, workstation: Worker) -> dict:
    service = _call(dispatcher)
    return _dispatch_call(
        service,
        service.launch_policy,
        assignment_id,
        workstation,
        body.claim_id,
        privileged=body.operation == "privileged_step",
    )


@router.post(WORKER_PATH + "/{assignment_id}/receipt")
def receipt(assignment_id: str, body: Receipt, workstation: Worker) -> dict:
    if not body.fields_match_outcome():
        raise HTTPException(status_code=422, detail="Receipt fields do not match the outcome")
    service = _call(dispatcher)
    return _call(
        service.receipt,
        assignment_id,
        workstation,
        body.claim_id,
        outcome=body.outcome,
        session_id=body.session_id,
        reason=body.reason,
    )


@router.post(WORKER_PATH + "/{assignment_id}/progress")
def progress(assignment_id: str, body: Progress, workstation: Worker) -> dict:
    service = _call(dispatcher)
    return _dispatch_call(
        service,
        service.progress,
        assignment_id,
        workstation,
        body.claim_id,
        sequence=body.sequence,
        progress=body.progress,
        state=body.state,
        number=body.pr_number,
        merge_sha=body.merge_sha,
    )


@router.post(ADMIN_PATH)
def pause(body: Pause, request: Request) -> dict:
    if not _user(request).is_admin:
        raise HTTPException(status_code=403, detail="An admin session is required")
    service = _call(dispatcher)
    return _call(service.switch, body.paused)


@naming.as_job("ticket-reconciliation")
async def run_ticket_reconciliation(interval: float = 30) -> None:
    scanned = float("-inf")

    def reconcile() -> None:
        nonlocal scanned
        config = DispatchConfig.from_env()
        if config.organization and config.repositories:
            with TicketEvidence() as evidence:
                service = TicketDispatch(get_network(), config, evidence)
                service.reconcile()
                if not service.enabled():
                    scanned = float("-inf")  # The first pass after a stop checks at once.
                elif time.monotonic() - scanned >= SCAN_SECONDS:
                    scanned = time.monotonic()
                    service.scan_shared_updates()

    while True:
        try:
            await asyncio.to_thread(reconcile)
        except Exception:
            logger.exception("Ticket dispatch reconciliation failed")
        await asyncio.sleep(interval)
