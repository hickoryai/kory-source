"""``POST /api/registry/token``: exchange an agent API key for a registry JWT.

For deployments with no gateway in front of ``/mcp``. The caller sends its raw
API key as ``Authorization: Bearer <key>`` and names its model in the
``X-Kory-Agent-Model`` header or a JSON body ``{"model": ...}``. The answer is
a 15-minute HS256 token ``{kind: "agent", sub, model, repos, exp}`` signed with
``REGISTRY_JWT_SECRET``.

The route exists only when ``REGISTRY_AGENT_API_KEYS_FILE`` is set. It always
mints ``kind: agent``; a ``kind`` in the request is ignored, and a dashboard
session cannot mint. See ``docs/mcp-standalone.md``.
"""

from __future__ import annotations

import logging
import os
import time
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from mira.registry import agent_keys
from mira.registry.auth import AuthError, mint_token

logger = logging.getLogger(__name__)

TOKEN_PATH = "/api/registry/token"
TOKEN_TTL_SECONDS = 15 * 60
MODEL_HEADER = "x-kory-agent-model"
_MAX_MODEL = 200

router = APIRouter()

_NO_STORE = {"Cache-Control": "no-store"}


def _error(status: int, message: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={"error": message}, headers=_NO_STORE)


async def _model(request: Request) -> str:
    model = request.headers.get(MODEL_HEADER, "").strip()
    if model:
        return model
    try:
        body: Any = await request.json()
    except Exception:
        return ""
    if isinstance(body, dict) and isinstance(body.get("model"), str):
        return body["model"].strip()
    return ""


@router.post(TOKEN_PATH, tags=["registry"])
async def issue_token(request: Request) -> JSONResponse:
    from mira.review_api.tokens import transport_allowed

    if not agent_keys.configured():
        return _error(404, "Not Found")
    if not transport_allowed(request):
        return _error(403, "Agent API keys require HTTPS")
    authorization = request.headers.get("authorization", "")
    scheme, _, raw_key = authorization.partition(" ")
    if scheme.lower() != "bearer" or not raw_key.strip():
        return _error(401, "An agent API key is required")
    agent = agent_keys.authenticate(raw_key.strip())
    if agent is None:
        return _error(401, "Invalid agent API key")
    model = await _model(request)
    if not model:
        return _error(400, f"Name the agent's model in {MODEL_HEADER} or the body's model")
    if len(model) > _MAX_MODEL:
        return _error(400, "model is too long")
    secret = os.environ.get("REGISTRY_JWT_SECRET", "")
    if not secret:
        return _error(503, "Token signing is not configured")
    now = time.time()
    try:
        token = mint_token(
            "agent",
            agent.sub,
            model=model,
            ttl=TOKEN_TTL_SECONDS,
            key=secret,
            now=now,
            repos=agent.repos,
            owner=agent.owner,
            client=agent.client,
        )
    except AuthError as exc:
        logger.warning("registry token for %r not minted: %s", agent.sub, exc)
        return _error(503, "Token signing failed")
    expires = int(now) + TOKEN_TTL_SECONDS
    return JSONResponse(
        {"token": token, "expiresAt": expires * 1000, "expires_in": TOKEN_TTL_SECONDS},
        headers=_NO_STORE,
    )
