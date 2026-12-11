"""Dashboard routes for the Agents directory and Agent Settings.

``AuthMiddleware`` requires a dashboard session on ``/api/*``; the caller is
always a person, identified by the session's username. A human send from the
composer goes through the same recipient policy as an MCP send.

Every member reads and edits only their own communication preferences. Only a
dashboard administrator can change the organization override, and the
override never edits anyone's saved preferences.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from mira.registry.agent_network import MAX_BODY, MODES, get_network, person_key
from mira.registry.model import Actor, Forbidden, NotFound, RegistryError

router = APIRouter(prefix="/api/registry", tags=["agents"])


class SendBody(BaseModel):
    body: str = Field(max_length=MAX_BODY)
    mode: str = "queue"
    message_id: str | None = None


class PersonalBody(BaseModel):
    allow_team: bool
    grants: list[str] = Field(default_factory=list, max_length=500)


class OrganizationBody(BaseModel):
    allow_all: bool


def _user(request: Request) -> Any:
    user = getattr(request.state, "user", None)
    if user is None:
        raise HTTPException(status_code=401, detail="Not authenticated")
    return user


def _actor(request: Request) -> Actor:
    return Actor(kind="human", sub=_user(request).username)


def _call(fn: Any, *args: Any, **kwargs: Any) -> Any:
    try:
        return fn(*args, **kwargs)
    except NotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None
    except Forbidden as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from None
    except RegistryError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


@router.get("/agents")
def list_agents(request: Request) -> dict:
    """The live directory, each row with whether the caller may message it."""
    actor = _actor(request)
    found = _call(get_network().find, actor, {})
    return {**found, "me": actor.sub, "modes": list(MODES)}


@router.get("/agents/{session_id}")
def agent_detail(session_id: str, request: Request) -> dict:
    """One live session, and the caller's messages to it with their delivery status."""
    actor = _actor(request)
    net = get_network()
    session = _call(net.session, actor, session_id)
    return {**session, "messages": _call(net.sent_to, actor, session_id)}


@router.post("/agents/{session_id}/messages")
def send_message(session_id: str, body: SendBody, request: Request) -> dict:
    args = {"to": session_id, "body": body.body, "mode": body.mode, "message_id": body.message_id}
    return _call(get_network().send, _actor(request), args)


@router.get("/agents/{session_id}/messages")
def sent_messages(session_id: str, request: Request) -> list[dict]:
    return _call(get_network().sent_to, _actor(request), session_id)


def _members() -> list[str]:
    return sorted(get_network().members())


@router.get("/agent-settings")
def agent_settings(request: Request) -> dict:
    """The caller's own preferences, the team to grant from, and the override."""
    user = _user(request)
    net = get_network()
    return {
        "personal": net.preferences(user.username),
        "members": [m for m in _members() if m != person_key(user.username)],
        "organization": {"allow_all": net.org_allows_all(), "can_edit": bool(user.is_admin)},
    }


@router.put("/agent-settings/personal")
def set_personal(body: PersonalBody, request: Request) -> dict:
    user = _user(request)
    return _call(
        get_network().set_preferences, user.username, allow_team=body.allow_team, grants=body.grants
    )


@router.put("/agent-settings/organization")
def set_organization(body: OrganizationBody, request: Request) -> dict:
    user = _user(request)
    if not user.is_admin:
        raise HTTPException(status_code=403, detail="Admin access required")
    return get_network().set_org_allows_all(body.allow_all, by=user.username)
