"""MCP transport for the workstation ticket dispatcher."""

import hmac
import re
from typing import Literal

from pydantic import Field, ValidationError

from mira.registry import ticket_api
from mira.registry.decision_evidence import canonical_sha256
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
_PROOF_ID = re.compile(r"[0-9a-f]{32}")
_ARGUMENT_DIGEST = re.compile(r"[0-9a-f]{64}")
_PROOF_FIELDS = {"v", "jti", "tool", "args_sha256", "session"}


def proves_call(proof: object, name: object, args: object) -> bool:
    """Whether a verified token's ``gateway_proof`` names exactly this tool call."""
    if (
        not isinstance(proof, dict)
        or proof.keys() - _PROOF_FIELDS
        or type(proof.get("v")) is not int
        or proof["v"] != 1
        or not isinstance(name, str)
        or name != proof.get("tool")
        or not isinstance(args, dict)
    ):
        return False
    proof_id, digest = proof.get("jti"), proof.get("args_sha256")
    if (
        not isinstance(proof_id, str)
        or not _PROOF_ID.fullmatch(proof_id)
        or not isinstance(digest, str)
        or not _ARGUMENT_DIGEST.fullmatch(digest)
    ):
        return False
    try:
        return hmac.compare_digest(canonical_sha256(args), digest)
    except UnicodeEncodeError:
        return False


def matches_gateway_call(message: object, actor: Actor, proof: object) -> bool:
    """Check the signed call before /mcp can dispatch any JSON-RPC message."""
    if (
        not isinstance(message, dict)
        or message.get("jsonrpc") != "2.0"
        or message.get("method") != "tools/call"
        or "id" not in message
        or not isinstance(proof, dict)
        or proof.get("session", "") != actor.session
    ):
        return False
    params = message.get("params")
    if not isinstance(params, dict):
        return False
    name, args = params.get("name"), params.get("arguments")
    if not isinstance(name, str) or name not in TOOL_NAMES or not isinstance(args, dict):
        return False
    binding = actor.ticket_dispatch
    if not binding or (
        binding.original_session
        and (name != "check_ticket_dispatch_policy" or args.get("operation") != "first_prompt")
    ):
        return False
    return proves_call(proof, name, args)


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
