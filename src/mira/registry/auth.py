"""Registry JWTs: ``kind`` (human | agent), ``sub``, ``model``, ``exp``.

An agent token may also carry ``owner`` (the person whose agent it is),
``client`` (where the agent runs, such as a CLI or an IDE) and ``session``. The
issuer vouches for them as it vouches for ``sub``; each write records them.

HS256 verifies with ``REGISTRY_JWT_SECRET``; RS256 with ``REGISTRY_JWT_PUBLIC_KEY``
(PEM). The token header picks the algorithm, and only a configured key is used.

A token whose ``aud`` is exactly ``STREAM_AUDIENCE`` is receive-only: it opens
the agent receive stream (``agent_stream.py``) and nothing else. Verification
refuses it unless the caller passes ``allow_receive_only=True``, so an endpoint
accepts it only by opting in. Ordinary tokens omit ``aud``. A present ``aud``
with any other value is refused, including the empty values (``""``, ``[]``)
that earlier versions accepted. Earlier versions refuse the receive-only
audience too.

``mint_token`` signs a token that ``verify_token`` accepts, for deployments
without a gateway that issues them (see ``docs/mcp-standalone.md``).
"""

from __future__ import annotations

import os
import time

from mira.registry.model import Actor


class AuthError(Exception):
    pass


class ReceiveOnlyToken(AuthError):
    """A receive-only token was presented somewhere other than the receive stream."""


# The ``aud`` of a token that may only receive on ``/mcp/agent-stream``.
STREAM_AUDIENCE = "kory-source:agent-stream"
RECEIVE_ONLY_REFUSED = "this token can only receive messages on the agent stream"


def is_receive_only(claims: dict) -> bool:
    """Whether verified ``claims`` belong to a receive-only stream token."""
    return claims.get("aud") in (STREAM_AUDIENCE, [STREAM_AUDIENCE])


def actor_from_token(token: str) -> Actor:
    return verify_token(token)[0]


def verify_token(token: str, *, allow_receive_only: bool = False) -> tuple[Actor, dict]:
    """The caller and the token's verified claims.

    A receive-only token raises ``ReceiveOnlyToken`` unless ``allow_receive_only``.
    """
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
        # ``aud`` is checked below: only the stream audience is known.
        claims = jwt.decode(
            token,
            key,
            algorithms=[alg],
            options={"require": ["exp", "sub", "kind"], "verify_aud": False},
        )
    except jwt.PyJWTError as exc:
        raise AuthError(f"invalid token: {exc}") from None
    if "aud" in claims and not is_receive_only(claims):
        raise AuthError("invalid token: Invalid audience")
    kind = claims.get("kind")
    if kind not in ("human", "agent"):
        raise AuthError("token kind must be human or agent")
    model = str(claims.get("model") or "")
    if kind == "agent" and not model:
        raise AuthError("an agent token must name its model")
    sub = str(claims["sub"]).strip()
    if not sub:
        raise AuthError("token sub is empty")
    facts = {name: _optional_claim(claims, name) for name in AGENT_FACT_CLAIMS}
    if is_receive_only(claims) and not allow_receive_only:
        raise ReceiveOnlyToken(RECEIVE_ONLY_REFUSED)
    return Actor(kind=kind, sub=sub, model=model, **facts), claims


# Optional claims naming whose agent made a call, where it ran, and its session.
AGENT_FACT_CLAIMS = ("owner", "client", "session")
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
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise AuthError("missing bearer token")
    return verify_token(token.strip(), allow_receive_only=allow_receive_only)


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
