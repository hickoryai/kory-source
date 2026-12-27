"""Same-ID workstation recovery using short-lived gateway assertions."""

from __future__ import annotations

import json
import os
import re
import secrets
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

import jwt
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from mira.registry.agent_network import (
    get_network,
    principal_key,
    resolve_person,
    session_principal,
)
from mira.registry.auth import AuthError, _bearer_token
from mira.registry.model import Actor, Forbidden
from mira.registry.workstations import _sha, notify_key
from mira.review_api.tokens import transport_allowed

if TYPE_CHECKING:
    from mira.registry.workstations import Workstations

router = APIRouter(prefix="/mcp/workstation-recovery", tags=["registry"])
AUDIENCE = "kory-source:workstation-recovery"
TTL_SECONDS = 60
MAX_BODY_BYTES = 1024
_WORKSTATION = re.compile(r"w-[0-9a-f]{32}")
_MACHINE = re.compile(r"gce/[a-z0-9][a-z0-9.:-]*/[a-z0-9-]+/[1-9][0-9]*")
_CHALLENGE = re.compile(r"[A-Za-z0-9_-]{43}")
_SCOPE_ENV = {
    "iss": "REGISTRY_WORKSTATION_RECOVERY_ISSUER",
    "org": "REGISTRY_WORKSTATION_RECOVERY_ORG",
    "instance": "REGISTRY_WORKSTATION_RECOVERY_INSTANCE",
}
_IDENTITY = ("iss", "org", "instance", "sub", "owner", "machine")
_CLAIMS = {*_IDENTITY, "aud", "workstation_id", "purpose", "jti", "iat", "exp"}


@dataclass(frozen=True)
class RecoveryProof:
    owner: str
    machine_sha256: str
    # What a session the gateway signs for this machine and owner is stored under.
    machine_principal: str
    principal_sha256: str
    jti_sha256: str
    issued_at: int
    expires_at: int

    def require_fresh(self, now: float) -> None:
        if not (self.issued_at <= now < self.expires_at):
            raise Forbidden("workstation recovery refused")


def _verify(authorization: str, purpose: str, workstation_id: str, challenge: str) -> RecoveryProof:
    key = os.environ.get("REGISTRY_JWT_PUBLIC_KEY", "").replace("\\n", "\n")
    scope = {claim: os.environ.get(env, "") for claim, env in _SCOPE_ENV.items()}
    if not key or not all(scope.values()):
        raise AuthError("workstation recovery is unavailable")
    required = _CLAIMS | ({"challenge"} if purpose == "complete" else set())
    try:
        claims = jwt.decode(
            _bearer_token(authorization),
            key,
            algorithms=["RS256"],
            audience=AUDIENCE,
            issuer=scope["iss"],
            options={"require": sorted(required), "strict_aud": True},
        )
    except (jwt.PyJWTError, ValueError, TypeError, OverflowError):
        raise AuthError("invalid recovery assertion") from None
    if (
        claims.keys() != required
        or any(claims[name] != value for name, value in scope.items())
        or claims["workstation_id"] != workstation_id
        or claims["purpose"] != purpose
        or claims.get("challenge", "") != challenge
        or any(
            not isinstance(claims[name], str)
            or not 0 < len(claims[name]) <= 200
            or claims[name] != claims[name].strip()
            or not claims[name].isprintable()
            for name in (*_IDENTITY, "jti")
        )
        or not _MACHINE.fullmatch(claims["machine"])
        or type(claims["iat"]) is not int
        or type(claims["exp"]) is not int
        or not 0 < claims["exp"] - claims["iat"] <= TTL_SECONDS
    ):
        raise AuthError("invalid recovery assertion")
    return RecoveryProof(
        owner=claims["owner"],
        machine_sha256=_sha(claims["machine"]),
        machine_principal=session_principal(
            Actor("agent", claims["machine"], owner=claims["owner"], verified_workstation=True)
        ),
        principal_sha256=_sha(json.dumps([claims[n] for n in _IDENTITY])),
        jti_sha256=_sha(claims["jti"]),
        issued_at=claims["iat"],
        expires_at=claims["exp"],
    )


def _is_machine_account(service: Workstations, proof: RecoveryProof) -> bool:
    """Whether the gateway already signed a session for this machine and this owner.

    Only a token with ``verified_workstation: true`` stores that principal, so an
    ordinary token that names the same machine or owner does not count. The
    session may have ended.
    """
    return bool(
        service.db.execute(
            "SELECT 1 FROM registry_agent_sessions "
            "WHERE principal_key = ? AND principal = ? LIMIT 1",
            (principal_key(proof.machine_principal), proof.machine_principal),
        )
    )


def _recover(
    service: Workstations, workstation_id: str, proof: RecoveryProof, challenge: str
) -> dict:
    db = service.db
    refused = Forbidden("workstation recovery refused")
    with service.net._locked():
        now = time.time()
        proof.require_fresh(now)
        row = service._get(workstation_id)
        if row is None:
            raise refused
        load_members = service.net.members
        current_members = load_members()
        owner = service._owner(row, current_members)
        if not owner or resolve_person(proof.owner, current_members) != owner:
            raise refused
        binding = db.execute(
            "SELECT workstation_id, machine_sha256, credential_version, machine_owner "
            "FROM registry_workstation_recovery_bindings "
            "WHERE workstation_id = ? OR machine_sha256 = ?",
            (workstation_id, proof.machine_sha256),
        )
        expected_binding = (workstation_id, proof.machine_sha256)
        if binding and (len(binding) != 1 or binding[0][:2] != expected_binding):
            raise refused
        version = binding[0][2] if binding else 0
        machine_owner = owner not in current_members
        # A person, removed or not, does not become a machine's own account. The
        # binding also catches one removed before removals were recorded.
        if machine_owner and (
            service.is_persons_name(owner, current_members)
            # The saved machine and owner stand on their own after the first recovery.
            or not (binding[0][3] if binding else _is_machine_account(service, proof))
        ):
            raise refused
        db.execute(
            "DELETE FROM registry_workstation_recovery_assertions WHERE expires_at <= ?", (now,)
        )
        if db.execute(
            "SELECT 1 FROM registry_workstation_recovery_assertions WHERE jti_sha256 = ?",
            (proof.jti_sha256,),
        ):
            raise refused
        db.execute(
            "INSERT INTO registry_workstation_recovery_assertions (jti_sha256, expires_at) "
            "VALUES (?, ?)",
            (proof.jti_sha256, proof.expires_at),
        )
        db.execute(
            "DELETE FROM registry_workstation_recovery_challenges WHERE expires_at <= ?", (now,)
        )
        if not challenge:
            nonce = secrets.token_urlsafe(32)
            expires_at = int(now) + TTL_SECONDS
            db.execute(
                "INSERT INTO registry_workstation_recovery_challenges "
                "(challenge_sha256, workstation_id, principal_sha256, credential_version, "
                "expires_at) VALUES (?, ?, ?, ?, ?)",
                (
                    _sha(nonce),
                    workstation_id,
                    proof.principal_sha256,
                    version,
                    expires_at,
                ),
            )
            return {"challenge": nonce, "expires_at": expires_at}

        if not db.execute(
            "SELECT 1 FROM registry_workstation_recovery_challenges "
            "WHERE challenge_sha256 = ? AND workstation_id = ? AND principal_sha256 = ? "
            "AND credential_version = ? AND expires_at > ?",
            (
                _sha(challenge),
                workstation_id,
                proof.principal_sha256,
                version,
                now,
            ),
        ):
            raise refused
        if binding:
            db.execute(
                "UPDATE registry_workstation_recovery_bindings SET credential_version = ?, "
                "machine_owner = ? WHERE workstation_id = ?",
                (version + 1, int(machine_owner), workstation_id),
            )
        else:
            db.execute(
                "INSERT INTO registry_workstation_recovery_bindings "
                "(workstation_id, machine_sha256, credential_version, machine_owner) "
                "VALUES (?, ?, 1, ?)",
                (*expected_binding, int(machine_owner)),
            )
        db.execute(
            "DELETE FROM registry_workstation_recovery_challenges WHERE workstation_id = ?",
            (workstation_id,),
        )
        secret = service.rotate_credentials(row)
    service.net.notifier.notify(notify_key(workstation_id))
    return service.registration_response(workstation_id, row["name"], owner, secret)


def _response(status: int, content: dict) -> JSONResponse:
    return JSONResponse(status_code=status, content=content, headers={"Cache-Control": "no-store"})


async def _handle(request: Request, purpose: str) -> JSONResponse:
    if not transport_allowed(request):
        return _response(403, {"error": "workstation recovery requires HTTPS"})
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > MAX_BODY_BYTES:
            return _response(413, {"error": "invalid recovery request"})
        raw.extend(chunk)
    try:
        body = json.loads(raw)
    except (ValueError, RecursionError):
        return _response(400, {"error": "invalid recovery request"})
    fields = {"workstation_id", "challenge"} if purpose == "complete" else {"workstation_id"}
    if not isinstance(body, dict) or body.keys() != fields:
        return _response(400, {"error": "invalid recovery request"})
    workstation_id = body["workstation_id"]
    challenge = body.get("challenge", "")
    if (
        not isinstance(workstation_id, str)
        or not _WORKSTATION.fullmatch(workstation_id)
        or not isinstance(challenge, str)
        or (purpose == "complete" and not _CHALLENGE.fullmatch(challenge))
    ):
        return _response(400, {"error": "invalid recovery request"})
    try:
        proof = _verify(
            request.headers.get("authorization", ""), purpose, workstation_id, challenge
        )
    except AuthError:
        return _response(401, {"error": "invalid recovery assertion"})
    try:
        content = await run_in_threadpool(
            _recover, get_network().workstations, workstation_id, proof, challenge
        )
    except Forbidden:
        return _response(403, {"error": "workstation recovery refused"})
    return _response(200, content)


@router.post("/challenge")
async def recovery_challenge(request: Request) -> JSONResponse:
    return await _handle(request, "challenge")


@router.post("/complete")
async def recovery_complete(request: Request) -> JSONResponse:
    return await _handle(request, "complete")
