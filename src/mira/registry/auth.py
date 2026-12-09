"""Registry JWTs: ``kind`` (human | agent), ``sub``, ``model``, ``exp``.

HS256 verifies with ``REGISTRY_JWT_SECRET``; RS256 with ``REGISTRY_JWT_PUBLIC_KEY``
(PEM). The token header picks the algorithm, and only a configured key is used.

``mint_token`` signs a token that ``verify_token`` accepts, for deployments
without a gateway that issues them (see ``docs/mcp-standalone.md``).
"""

from __future__ import annotations

import os
import time

from mira.registry.model import Actor


class AuthError(Exception):
    pass


def actor_from_token(token: str) -> Actor:
    return verify_token(token)[0]


def verify_token(token: str) -> tuple[Actor, dict]:
    """The caller and the token's verified claims."""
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
        claims = jwt.decode(
            token, key, algorithms=[alg], options={"require": ["exp", "sub", "kind"]}
        )
    except jwt.PyJWTError as exc:
        raise AuthError(f"invalid token: {exc}") from None
    kind = claims.get("kind")
    if kind not in ("human", "agent"):
        raise AuthError("token kind must be human or agent")
    model = str(claims.get("model") or "")
    if kind == "agent" and not model:
        raise AuthError("an agent token must name its model")
    sub = str(claims["sub"]).strip()
    if not sub:
        raise AuthError("token sub is empty")
    return Actor(kind=kind, sub=sub, model=model), claims


def actor_from_header(authorization: str) -> Actor:
    return verify_header(authorization)[0]


def verify_header(authorization: str) -> tuple[Actor, dict]:
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise AuthError("missing bearer token")
    return verify_token(token.strip())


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
) -> str:
    """Sign a registry JWT under the same rules ``verify_token`` enforces.

    ``key`` is the shared secret for HS256 or a PEM private key for RS256.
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
    try:
        return jwt.encode(claims, key, algorithm=alg)
    except (jwt.PyJWTError, ValueError, TypeError) as exc:
        raise AuthError(f"could not sign the token: {type(exc).__name__}") from None
