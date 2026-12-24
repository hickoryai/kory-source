"""Dashboard routes for the Agents directory and Agent Settings.

``AuthMiddleware`` requires a dashboard session on ``/api/*``; the caller is
always a person, identified by the session's username. A human send from the
composer goes through the same recipient policy as an MCP send.

The directory also lists every registered workstation. Starting a session on
one needs the signed-in person to be its owner or a dashboard administrator;
the right to message an agent gives no right to start one (``workstations.py``).
The same two may read a workstation's account headroom and set its personal
reserve (``workstation_pool.py``).

Every member reads and edits only their own communication preferences. Only a
dashboard administrator can change the organization override, and the
override never edits anyone's saved preferences.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field, StrictInt

from mira.registry import worker_pool, workstation_pool
from mira.registry.agent_network import MAX_BODY, MODES, get_network
from mira.registry.model import Actor, Forbidden, NotFound, RegistryError
from mira.registry.workstations import StartRefused

if TYPE_CHECKING:
    from mira.registry.ticket_dispatch import TicketDispatch

router = APIRouter(prefix="/api/registry", tags=["agents"])


class SendBody(BaseModel):
    body: str = Field(max_length=MAX_BODY)
    mode: str = "queue"
    message_id: str | None = None


class StartKey(BaseModel):
    request_id: str = Field(max_length=200)


class StartBody(StartKey):
    repository: str = Field(max_length=200)
    message: str = Field(max_length=MAX_BODY)


class PersonalBody(BaseModel):
    allow_team: bool
    grants: list[str] = Field(default_factory=list, max_length=500)


class OrganizationBody(BaseModel):
    allow_all: bool


class ReserveBody(BaseModel):
    percent: StrictInt


class GitHubLoginBody(BaseModel):
    # Empty clears it.
    github_login: str = Field(max_length=101)


class TicketExecutionBody(BaseModel):
    repository: str = Field(max_length=201)
    enabled: bool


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
    except StartRefused as exc:
        detail = {"code": exc.code, "message": str(exc)}
        raise HTTPException(status_code=exc.http_status, detail=detail) from None
    except NotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None
    except Forbidden as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from None
    except RegistryError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


def _ticket_metadata() -> TicketDispatch | None:
    from mira.registry.ticket_api import dispatcher

    try:
        return dispatcher()
    except RegistryError:
        # Malformed dispatch settings must not take the Agents directory offline.
        return None


@router.get("/agents")
def list_agents(request: Request) -> dict:
    """The live directory, each row with whether the caller may message it."""
    user = _user(request)
    actor = _actor(request)
    net = get_network()
    found = _call(net.find, actor, {})
    is_admin = bool(user.is_admin)
    workstations = net.workstations.directory(actor.sub, is_admin=is_admin)
    if tickets := _ticket_metadata():
        ticket_workstations = tickets.authorization_workstations()
        for workstation in workstations:
            if workstation["id"] not in ticket_workstations or (
                workstation["owner"] != actor.sub and not is_admin
            ):
                continue
            box = net.workstations._get(workstation["id"])
            if box and (authorization := tickets.authorization(box, actor.sub, is_admin)):
                workstation["ticket_execution"] = authorization
    return {
        **found,
        "me": actor.sub,
        "modes": list(MODES),
        "is_admin": is_admin,
        # Every registered workstation, including one with no session. The
        # server's clock travels with it, so the page never judges presence
        # by the browser's.
        "workstations": workstations,
        "now": net.clock(),
    }


@router.put("/workstations/{workstation_id}/ticket-execution")
def ticket_execution(workstation_id: str, body: TicketExecutionBody, request: Request) -> dict:
    from mira.registry.ticket_api import dispatcher

    user = _user(request)
    service = _call(dispatcher)
    return _call(
        service.authorize,
        workstation_id,
        body.repository,
        user.username,
        is_admin=bool(user.is_admin),
        enabled=body.enabled,
    )


@router.get("/workstations/{workstation_id}/pool")
def workstation_accounts(workstation_id: str, request: Request) -> dict:
    """A workstation's reserve and last headroom report. Owner or administrator only."""
    user = _user(request)
    return _call(
        workstation_pool.pool,
        get_network().workstations,
        user.username,
        is_admin=bool(user.is_admin),
        workstation_id=workstation_id,
    )


@router.put("/workstations/{workstation_id}/reserve")
def set_workstation_reserve(workstation_id: str, body: ReserveBody, request: Request) -> dict:
    """Set the personal reserve. Owner or administrator only."""
    user = _user(request)
    return _call(
        workstation_pool.set_reserve,
        get_network().workstations,
        user.username,
        is_admin=bool(user.is_admin),
        workstation_id=workstation_id,
        percent=body.percent,
    )


@router.post("/workstations/{workstation_id}/starts")
def start_session(workstation_id: str, body: StartBody, request: Request) -> dict:
    """Ask a workstation to start a session. Owner or administrator only."""
    user = _user(request)
    return _call(
        get_network().workstations.submit,
        user.username,
        is_admin=bool(user.is_admin),
        workstation_id=workstation_id,
        repository=body.repository,
        message=body.message,
        request_id=body.request_id,
    )


@router.post("/workstations/{workstation_id}/starts/dismiss-missing")
def dismiss_missing_start(workstation_id: str, body: StartKey, request: Request) -> dict:
    """Return the existing start or atomically expire the caller's unused key."""
    user = _user(request)
    return _call(
        get_network().workstations.dismiss_missing,
        user.username,
        is_admin=bool(user.is_admin),
        workstation_id=workstation_id,
        request_id=body.request_id,
    )


@router.get("/workstation-starts/{request_id}")
def start_status(request_id: str, request: Request) -> dict:
    """One start request, for the person who made it or an administrator."""
    user = _user(request)
    return _call(
        get_network().workstations.request,
        user.username,
        is_admin=bool(user.is_admin),
        request_id=request_id,
    )


@router.get("/agents/{session_id}")
def agent_detail(session_id: str, request: Request) -> dict:
    """One live session, and the caller's messages to it with their delivery status."""
    actor = _actor(request)
    net = get_network()
    session = _call(net.session, actor, session_id)
    tickets = _ticket_metadata()
    return {
        **session,
        "messages": _call(net.sent_to, actor, session_id),
        "ticket_assignment": tickets.detail(session_id) if tickets else None,
    }


@router.post("/agents/{session_id}/messages")
def send_message(session_id: str, body: SendBody, request: Request) -> dict:
    args = {"to": session_id, "body": body.body, "mode": body.mode, "message_id": body.message_id}
    return _call(get_network().send, _actor(request), args)


@router.get("/agents/{session_id}/messages")
def sent_messages(session_id: str, request: Request) -> list[dict]:
    return _call(get_network().sent_to, _actor(request), session_id)


@router.get("/github-logins")
def github_logins(request: Request) -> dict:
    """The GitHub login saved for each dashboard account. Administrators only."""
    if not _user(request).is_admin:
        raise HTTPException(status_code=403, detail="Admin access required")
    return {"logins": worker_pool.github_logins(get_network().workstations)}


@router.put("/github-logins/{person}")
def set_github_login(person: str, body: GitHubLoginBody, request: Request) -> dict:
    """Save or clear one account's GitHub login. Administrators only.

    It keeps a pull request's review off its author's own workstation, so its
    owner cannot set it.
    """
    user = _user(request)
    if not user.is_admin:
        raise HTTPException(status_code=403, detail="Admin access required")
    return _call(
        worker_pool.set_github_login,
        get_network().workstations,
        person,
        body.github_login,
        by=user.username,
    )


def _members() -> list[str]:
    return sorted(get_network().members())


@router.get("/agent-settings")
def agent_settings(request: Request) -> dict:
    """The caller's own preferences, the team to grant from, and the override."""
    user = _user(request)
    net = get_network()
    return {
        "personal": net.preferences(user.username),
        "members": [m for m in _members() if m != user.username],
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
