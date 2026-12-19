"""MCP transport for the workstation ticket dispatcher."""

from typing import Literal

from pydantic import Field, ValidationError

from mira.registry import ticket_api
from mira.registry.model import Actor
from mira.registry.ticket_api import Claim, Progress, Receipt, StrictBody
from mira.registry.ticket_dispatch import TicketDispatch
from mira.registry.ticket_evidence import EvidenceUnavailable, TicketEvidence
from mira.registry.workstations import StartRefused


class Assignment(StrictBody):
    assignment_id: str = Field(pattern=r"^[0-9a-f]{32}$")


class Policy(Assignment, Claim):
    operation: Literal["launch", "first_prompt", "privileged_step"] = "launch"


class DispatchReceipt(Assignment, Receipt):
    pass


class DispatchProgress(Assignment, Progress):
    pass


_OPERATIONS: dict[str, tuple[type[StrictBody], str]] = {
    "poll_ticket_dispatch": (StrictBody, "Poll for ticket offers and unconfirmed claims."),
    "claim_ticket_dispatch": (Assignment, "Reserve a seat and return the ticket claim fence."),
    "check_ticket_dispatch_policy": (
        Policy,
        "Recheck live policy for launch, first prompt or a privileged step.",
    ),
    "report_ticket_dispatch_receipt": (
        DispatchReceipt,
        "Report a started session, an unknown start outcome or a fenced definite non-start.",
    ),
    "report_ticket_dispatch_progress": (
        DispatchProgress,
        "Report durable progress counters, state and pull request or ship evidence.",
    ),
}
TOOL_NAMES = frozenset(_OPERATIONS)
TOOLS = [
    {"name": name, "description": description, "inputSchema": model.model_json_schema()}
    for name, (model, description) in _OPERATIONS.items()
]


def call_tool(name: str, args: object, actor: Actor) -> dict:
    binding = actor.ticket_dispatch
    if actor.kind != "agent" or not actor.owner or not binding:
        raise StartRefused(
            "forbidden", "A live, verified workstation and owner binding is required", 403
        )
    model, _ = _OPERATIONS[name]
    try:
        body = model.model_validate(args)
    except ValidationError:
        raise StartRefused("invalid_arguments", "Arguments do not match the tool schema") from None
    if isinstance(body, DispatchReceipt) and not body.fields_match_outcome():
        raise StartRefused("invalid_arguments", "Receipt fields do not match the outcome")
    with TicketEvidence() as evidence:
        service = ticket_api.dispatcher(evidence=evidence)
        try:
            return _dispatch(service, body, binding.workstation_id, actor)
        except EvidenceUnavailable:
            raise StartRefused(
                "evidence_unavailable", "Ticket evidence is temporarily unavailable", 503
            ) from None


def _dispatch(service: TicketDispatch, body: StrictBody, workstation: str, actor: Actor) -> dict:
    if isinstance(body, Policy):
        return service.launch_policy(
            body.assignment_id,
            workstation,
            body.claim_id,
            privileged=body.operation == "privileged_step",
            first_prompt=body.operation == "first_prompt",
            identity=actor,
        )
    if isinstance(body, DispatchReceipt):
        return service.receipt(
            body.assignment_id,
            workstation,
            body.claim_id,
            outcome=body.outcome,
            session_id=body.session_id,
            reason=body.reason,
            identity=actor,
        )
    if isinstance(body, DispatchProgress):
        return service.progress(
            body.assignment_id,
            workstation,
            body.claim_id,
            sequence=body.sequence,
            progress=body.progress,
            state=body.state,
            number=body.pr_number,
            merge_sha=body.merge_sha,
            identity=actor,
        )
    if isinstance(body, Assignment):
        return service.claim(body.assignment_id, workstation, identity=actor)
    return service.poll(workstation, identity=actor)
