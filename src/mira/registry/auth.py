"""Registry JWTs: ``kind`` (human | agent), ``sub``, ``model``, ``exp``.

An agent token may also carry ``owner`` (the person whose agent it is),
``client`` (where the agent runs, such as a CLI or an IDE) and ``session``. The
issuer vouches for them as it vouches for ``sub``; each write records them.

HS256 verifies with ``REGISTRY_JWT_SECRET``; RS256 with ``REGISTRY_JWT_PUBLIC_KEY``
(PEM). The token header picks the algorithm, and only a configured key is used.

A token whose ``aud`` is exactly ``STREAM_AUDIENCE`` is receive-only: it opens
the agent receive stream (``agent_stream.py``) and nothing else. Verification
refuses it unless the caller passes ``allow_receive_only=True``, so an endpoint
accepts it only by opting in. A workstation stream token has its own
audience and a signed workstation ID. Only the workstation stream verifier
accepts that audience. A ticket dispatch token is RS256, names a live
workstation connection, and is accepted only by the MCP verifier for a
single bound call. Verified shared workstation tokens have separate MCP and
receive-stream audiences and a pinned session. Ordinary tokens omit ``aud``.

An RS256 token of any of these kinds may name the caller's GitHub account
(``github_id``, a positive integer, with ``github_login``) and carry
``github_access_required: true`` for a caller who has no other grant. See
``github_access.py``. The three claims are dropped from an HS256 token.

``mint_token`` signs a token that ``verify_token`` accepts, for deployments
without a gateway that issues them (see ``docs/mcp-standalone.md``).
"""

from __future__ import annotations

import os
import re
import time
from dataclasses import replace

from mira.registry.agent_network import _address, session_principal, workstation_session_address
from mira.registry.model import (
    Actor,
    GitHubCaller,
    OriginalTicketSession,
    RegistryError,
    TicketDispatchBinding,
)


class AuthError(Exception):
    pass


class ReceiveOnlyToken(AuthError):
    """A receive-only token was presented somewhere other than the receive stream."""


# The ``aud`` of a token that may only receive on ``/mcp/agent-stream``.
STREAM_AUDIENCE = "kory-source:agent-stream"
RECEIVE_ONLY_REFUSED = "this token can only receive messages on the agent stream"
WORKSTATION_STREAM_AUDIENCE = "kory-source:workstation-stream"
TICKET_DISPATCH_AUDIENCE = "kory-source:ticket-dispatch"
AGENT_MESSAGING_AUDIENCE = "kory-source:agent-messaging"
AGENT_MESSAGING_STREAM_AUDIENCE = "kory-source:agent-messaging-stream"
_MESSAGING_AUDIENCES = (AGENT_MESSAGING_AUDIENCE, AGENT_MESSAGING_STREAM_AUDIENCE)
_MESSAGING_REQUIRED = {
    "aud",
    "exp",
    "iat",
    "kind",
    "model",
    "owner",
    "session",
    "sub",
    "verified_workstation",
}
_GITHUB_CLAIMS = {"github_id", "github_login", "github_access_required"}
_GITHUB_LOGIN = re.compile(r"[A-Za-z0-9_-]{1,100}")
_WORKSTATION_ID = re.compile(r"w-[0-9a-f]{32}")
_CONNECTION_ID = re.compile(r"c-[0-9a-f]{32}")
_FENCE_ID = re.compile(r"[0-9a-f]{32}")
_WORKSTATION_STREAM_CLAIMS = {
    "aud",
    "workstation",
    "kind",
    "sub",
    "model",
    "owner",
    "client",
    "iat",
    "nbf",
    "exp",
} | _GITHUB_CLAIMS
_TICKET_DISPATCH_CLAIMS = _WORKSTATION_STREAM_CLAIMS | {
    "connection_id",
    "gateway_proof",
    "original_session",
    "session",
}


def is_receive_only(claims: dict) -> bool:
    """Whether verified ``claims`` belong to a receive-only stream token."""
    return claims.get("aud") in (
        STREAM_AUDIENCE,
        [STREAM_AUDIENCE],
        AGENT_MESSAGING_STREAM_AUDIENCE,
    )


def actor_from_token(token: str) -> Actor:
    return verify_token(token)[0]


def verify_token(token: str, *, allow_receive_only: bool = False) -> tuple[Actor, dict]:
    """The caller and the token's verified claims.

    A receive-only token raises ``ReceiveOnlyToken`` unless ``allow_receive_only``.
    """
    return _verify_ordinary_claims(_verified_claims(token), allow_receive_only=allow_receive_only)


def _verify_ordinary_claims(claims: dict, *, allow_receive_only: bool) -> tuple[Actor, dict]:
    if claims.get("aud") == AGENT_MESSAGING_STREAM_AUDIENCE and not allow_receive_only:
        raise ReceiveOnlyToken(RECEIVE_ONLY_REFUSED)
    if claims.get("aud") in _MESSAGING_AUDIENCES:
        raise AuthError("invalid token: Invalid audience")
    if "aud" in claims and not is_receive_only(claims):
        raise AuthError("invalid token: Invalid audience")
    actor = _actor_from_claims(claims)
    if is_receive_only(claims) and not allow_receive_only:
        raise ReceiveOnlyToken(RECEIVE_ONLY_REFUSED)
    return actor, claims


def _verified_claims(token: str) -> dict:
    import jwt

    secret = os.environ.get("REGISTRY_JWT_SECRET", "")
    public_key = os.environ.get("REGISTRY_JWT_PUBLIC_KEY", "").replace("\\n", "\n")
    if not (secret or public_key):
        raise AuthError("registry JWT verification is not configured")
    try:
        alg = jwt.get_unverified_header(token).get("alg")
    except jwt.PyJWTError as exc:
        raise AuthError(f"malformed token: {exc}") from None
    if alg == "RS256" and public_key:
        key = public_key
    elif alg == "HS256" and secret:
        key = secret
    else:
        raise AuthError(f"token algorithm {alg!r} is not accepted")
    try:
        # Each verifier checks its own audience before accepting the claims.
        claims = jwt.decode(
            token,
            key,
            algorithms=[alg],
            options={"require": ["exp", "sub", "kind"], "verify_aud": False},
        )
    except (jwt.PyJWTError, TypeError, OverflowError) as exc:
        raise AuthError(f"invalid token: {exc}") from None
    if claims.get("aud") == TICKET_DISPATCH_AUDIENCE and alg != "RS256":
        raise AuthError("ticket dispatch requires an RS256 gateway token")
    if alg != "RS256":
        claims = {name: value for name, value in claims.items() if name not in _GITHUB_CLAIMS}
    if claims.get("aud") in _MESSAGING_AUDIENCES:
        if alg != "RS256":
            raise AuthError("verified workstation messaging requires an RS256 gateway token")
    elif "verified_workstation" in claims:
        raise AuthError("verified_workstation is reserved for scoped agent messaging")
    return claims


def _actor_from_claims(claims: dict) -> Actor:
    kind = claims.get("kind")
    if kind not in ("human", "agent"):
        raise AuthError("token kind must be human or agent")
    model = str(claims.get("model") or "")
    if kind == "agent" and not model:
        raise AuthError("an agent token must name its model")
    sub = str(claims["sub"]).strip()
    if not sub:
        raise AuthError("token sub is empty")
    return Actor(
        kind=kind,
        sub=sub,
        model=model,
        owner=_optional_claim(claims, "owner"),
        client=_optional_claim(claims, "client"),
        session=_optional_claim(claims, "session"),
        github=_github_caller(claims),
    )


def _github_caller(claims: dict) -> GitHubCaller | None:
    """The signed GitHub account and mark. ``_verified_claims`` kept them only for RS256."""
    required = claims.get("github_access_required", False)
    if not isinstance(required, bool):
        raise AuthError("token github_access_required must be true or false")
    account_id, login = claims.get("github_id"), claims.get("github_login")
    if account_id is None and login is None:
        return GitHubCaller(required=True) if required else None
    if type(account_id) is not int or account_id <= 0:
        raise AuthError("token github_id must be a positive integer")
    if not isinstance(login, str) or not _GITHUB_LOGIN.fullmatch(login):
        raise AuthError("token github_login must be a GitHub username")
    return GitHubCaller(account_id, login, required)


_MAX_FACT = 200


def _optional_claim(claims: dict, name: str) -> str:
    value = claims.get(name)
    if value is None:
        return ""
    if not isinstance(value, str) or len(value.strip()) > _MAX_FACT:
        raise AuthError(f"token {name} must be a string of at most {_MAX_FACT} characters")
    return value.strip()


def actor_from_header(authorization: str) -> Actor:
    return verify_header(authorization)[0]


def verify_header(authorization: str, *, allow_receive_only: bool = False) -> tuple[Actor, dict]:
    return verify_token(_bearer_token(authorization), allow_receive_only=allow_receive_only)


def verify_mcp_header(authorization: str) -> tuple[Actor, dict]:
    """Verify a registry bearer for /mcp. Dispatch still requires a matching call."""
    claims = _verified_claims(_bearer_token(authorization))
    if claims.get("aud") == AGENT_MESSAGING_AUDIENCE:
        return _verified_workstation_actor(claims), claims
    if claims.get("aud") != TICKET_DISPATCH_AUDIENCE:
        return _verify_ordinary_claims(claims, allow_receive_only=False)
    if claims.keys() - _TICKET_DISPATCH_CLAIMS:
        raise AuthError("unexpected claims in ticket dispatch token")
    issued, expires = claims.get("iat"), claims["exp"]
    if type(issued) is not int or type(expires) is not int or not 0 < expires - issued <= 300:
        raise AuthError("ticket dispatch token lifetime must be at most five minutes")
    actor = _actor_from_claims(claims)
    if actor.kind != "agent" or not actor.owner or not _optional_claim(claims, "model"):
        raise AuthError("ticket dispatch token must name an agent, model and owner")
    workstation_id = _bound_id(claims, "workstation", _WORKSTATION_ID)
    connection_id = _bound_id(claims, "connection_id", _CONNECTION_ID)
    original = (
        _original_ticket_session(claims["original_session"])
        if "original_session" in claims
        else None
    )
    binding = TicketDispatchBinding(workstation_id, connection_id, original)
    return replace(actor, ticket_dispatch=binding), claims


def verify_agent_stream_header(authorization: str) -> tuple[Actor, dict]:
    """Verify a bearer for the agent receive stream."""
    claims = _verified_claims(_bearer_token(authorization))
    if claims.get("aud") == AGENT_MESSAGING_STREAM_AUDIENCE:
        return _verified_workstation_actor(claims), claims
    return _verify_ordinary_claims(claims, allow_receive_only=True)


def _verified_workstation_actor(claims: dict) -> Actor:
    if (
        not _MESSAGING_REQUIRED
        <= claims.keys()
        <= _MESSAGING_REQUIRED | {"client"} | _GITHUB_CLAIMS
    ):
        raise AuthError("missing or unexpected claims in verified workstation token")
    if claims["kind"] != "agent" or claims["verified_workstation"] is not True:
        raise AuthError("token must represent a verified workstation agent")
    issued, expires = claims["iat"], claims["exp"]
    if type(issued) is not int or type(expires) is not int or not 0 < expires - issued <= 300:
        raise AuthError("verified workstation token lifetime must be at most five minutes")
    now = int(time.time())
    if issued > now:
        raise AuthError("verified workstation token is not yet valid")
    if now >= expires:
        raise AuthError("verified workstation token has expired")
    for name in ("sub", "model", "owner", "session", "client"):
        if name not in claims:
            continue
        value = claims[name]
        if (
            not isinstance(value, str)
            or not 0 < len(value) <= _MAX_FACT
            or value != value.strip()
            or not value.isprintable()
        ):
            raise AuthError(f"invalid {name} in verified workstation token")
    try:
        _address(claims["session"])
    except RegistryError as exc:
        raise AuthError(str(exc)) from None
    actor = replace(_actor_from_claims(claims), verified_workstation=True)
    return replace(actor, session=workstation_session_address(actor))


def _bound_id(claims: dict, name: str, pattern: re.Pattern[str]) -> str:
    value = claims.get(name)
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise AuthError(f"invalid {name} in ticket dispatch token")
    return value


def _original_ticket_session(value: object) -> OriginalTicketSession:
    if not isinstance(value, dict) or value.keys() != {
        "assignment_id",
        "claim_id",
        "session_id",
        "registration_sub",
        "registration_owner",
    }:
        raise AuthError("invalid original_session in ticket dispatch token")
    assignment = _bound_id(value, "assignment_id", _FENCE_ID)
    claim = _bound_id(value, "claim_id", _FENCE_ID)
    session = _optional_claim(value, "session_id")
    sub = _optional_claim(value, "registration_sub")
    owner = _optional_claim(value, "registration_owner")
    if not (session and sub and owner):
        raise AuthError("original_session must name a session and its registering agent and owner")
    return OriginalTicketSession(
        assignment, claim, session, session_principal(Actor("agent", sub, owner=owner))
    )


def verify_workstation_header(authorization: str, workstation_id: str) -> tuple[Actor, dict]:
    """Verify an ordinary or workstation-bound JWT for the workstation stream."""
    claims = _verified_claims(_bearer_token(authorization))
    if "repos" in claims:
        raise AuthError("repository-scoped tokens cannot open the workstation stream")
    if "aud" not in claims:
        return _actor_from_claims(claims), claims
    if claims["aud"] != WORKSTATION_STREAM_AUDIENCE:
        raise AuthError("invalid token: Invalid audience")
    if claims.keys() - _WORKSTATION_STREAM_CLAIMS:
        raise AuthError("unexpected claims in workstation stream token")
    if not _WORKSTATION_ID.fullmatch(workstation_id) or claims.get("workstation") != workstation_id:
        raise AuthError("workstation stream token must name the requested workstation")
    actor = _actor_from_claims(claims)
    if (
        actor.kind != "agent"
        or not actor.owner
        or not isinstance(claims.get("model"), str)
        or not actor.model.strip()
    ):
        raise AuthError("workstation stream token must name an agent, model and owner")
    return actor, claims


def _bearer_token(authorization: str) -> str:
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise AuthError("missing bearer token")
    return token.strip()


def mint_token(
    kind: str,
    sub: str,
    *,
    model: str = "",
    ttl: float,
    key: str,
    alg: str = "HS256",
    now: float | None = None,
    repos: tuple[str, ...] | None = None,
    owner: str = "",
    client: str = "",
    receive_only: bool = False,
) -> str:
    """Sign a registry JWT under the same rules ``verify_token`` enforces.

    ``key`` is the shared secret for HS256 or a PEM private key for RS256.
    ``owner`` and ``client`` become the optional claims of the same name.
    ``receive_only`` sets ``aud`` to ``STREAM_AUDIENCE``.
    """
    import jwt

    if kind not in ("human", "agent"):
        raise AuthError("token kind must be human or agent")
    sub = sub.strip()
    if not sub:
        raise AuthError("token sub is empty")
    model = model.strip()
    if kind == "agent" and not model:
        raise AuthError("an agent token must name its model")
    if ttl <= 0:
        raise AuthError("token lifetime must be positive")
    if alg not in ("HS256", "RS256"):
        raise AuthError(f"token algorithm {alg!r} is not supported")
    if not key.strip():
        raise AuthError("the signing key is empty")
    issued = int(time.time() if now is None else now)
    claims: dict = {"kind": kind, "sub": sub, "iat": issued, "exp": issued + int(ttl)}
    if model:
        claims["model"] = model
    if repos is not None:
        claims["repos"] = list(repos)
    if receive_only:
        if repos is not None:
            raise AuthError("receive-only tokens cannot be scoped to repositories")
        claims["aud"] = STREAM_AUDIENCE
    for name, value in (("owner", owner.strip()), ("client", client.strip())):
        if len(value) > _MAX_FACT:
            raise AuthError(f"{name} is longer than {_MAX_FACT} characters")
        if value:
            claims[name] = value
    try:
        return jwt.encode(claims, key, algorithm=alg)
    except (jwt.PyJWTError, ValueError, TypeError) as exc:
        raise AuthError(f"could not sign the token: {type(exc).__name__}") from None
