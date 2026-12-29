"""``/api/registry/roadmaps``: the Roadmap's read routes. Signed-in dashboard users only."""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import date, timedelta
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, Request

from mira.registry import roadmap_read
from mira.registry.api import WorkPresentedRoute, _access, _actor, _call, _reg

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/api/registry/roadmaps", tags=["roadmap"], route_class=WorkPresentedRoute
)

MAX_RANGE_DAYS = 800
# What the views need of a live session. Nothing else leaves the Agents page's rows.
SESSION_FIELDS = (
    "id",
    "owner",
    "workstation",
    "workstation_id",
    "repo",
    "ticket",
    "pr",
    "task",
    "client",
    "roadmap_item",
)


def _fleet(request: Request) -> dict:
    """Workstations and live sessions as the Agents page shows them to this user."""
    actor = _actor(request)
    try:
        from mira.registry.agents_api import get_network

        net = get_network()
        sessions = _call(net.find, actor, {})["items"]
        boxes = net.workstations.directory(actor.sub, is_admin=bool(request.state.user.is_admin))
    except Exception as exc:  # The roadmap stays readable without the agent directory.
        logger.warning("Roadmap could not read the agent directory: %s", type(exc).__name__)
        return {"sessions": [], "workstations": []}
    return {
        "sessions": [{k: s.get(k, "") for k in SESSION_FIELDS} for s in sessions],
        "workstations": boxes,
    }


def _view(request: Request, key: str, build: Callable[[roadmap_read.View], Any]) -> Any:
    _actor(request)
    reg = _reg()
    access = _access(request)
    with reg.work_reader() as reader, reader.db.transaction(snapshot=True):

        def read() -> Any:
            view = roadmap_read.View(reader.db, key, reg.clock())
            return view.readable_text(build(view), access)

        return _call(read)


@router.get("")
def roadmaps(request: Request) -> list[dict]:
    _actor(request)
    reg = _reg()
    with reg.work_reader() as reader, reader.db.transaction(snapshot=True):
        return roadmap_read.list_roadmaps(reader.db, reg.clock(), _access(request))


@router.get("/{key}/today")
def today(key: str, request: Request, person: str = "", since: str = "yesterday") -> dict:
    if since not in roadmap_read.SINCE:
        raise HTTPException(400, f"since must be one of {', '.join(roadmap_read.SINCE)}")
    return _view(request, key, lambda v: roadmap_read.today(v, person, since))


@router.get("/{key}/overview")
def overview(key: str, request: Request, person: str = "") -> dict:
    fleet, access = _fleet(request), _access(request)
    return _view(
        request,
        key,
        lambda v: roadmap_read.overview(v, v.readable_fleet(fleet, access), person),
    )


@router.get("/{key}/initiatives")
def initiatives(key: str, request: Request, filter: str = "all", person: str = "") -> dict:
    if filter not in roadmap_read.FILTERS:
        raise HTTPException(400, f"filter must be one of {', '.join(roadmap_read.FILTERS)}")
    fleet, access = _fleet(request), _access(request)
    return _view(
        request,
        key,
        lambda v: roadmap_read.initiatives(v, v.readable_fleet(fleet, access), filter, person),
    )


@router.get("/{key}/initiatives/{initiative}")
def initiative(key: str, initiative: str, request: Request) -> dict:
    fleet, access = _fleet(request), _access(request)
    return _view(
        request,
        key,
        lambda v: roadmap_read.initiative_page(
            v, initiative, access, v.readable_fleet(fleet, access)
        ),
    )


@router.get("/{key}/milestones")
def milestones(key: str, request: Request) -> dict:
    return _view(request, key, roadmap_read.milestones)


@router.get("/{key}/milestones/{milestone}")
def milestone(key: str, milestone: str, request: Request) -> dict:
    fleet, access = _fleet(request), _access(request)
    return _view(
        request,
        key,
        lambda v: roadmap_read.milestone_page(v, milestone, v.readable_fleet(fleet, access)),
    )


@router.get("/{key}/items/{item}/packet")
def packet(key: str, item: str, request: Request) -> dict:
    fleet, access = _fleet(request), _access(request)
    return _view(
        request,
        key,
        lambda v: roadmap_read.packet(v, item, access, v.readable_fleet(fleet, access)),
    )


@router.get("/{key}/decisions/{ticket}/context")
def decision_context(key: str, ticket: str, request: Request) -> dict:
    access = _access(request)
    return _view(
        request, key, lambda v: roadmap_read.decision_contexts(v, [ticket], access)[ticket]
    )


@router.get("/{key}/decision-contexts")
def decision_contexts(
    key: str, request: Request, ticket: Annotated[list[str] | None, Query()] = None
) -> dict:
    access = _access(request)
    _actor(request)
    _call(roadmap_read.check_context_tickets, ticket or [])
    return _view(request, key, lambda v: roadmap_read.decision_contexts(v, ticket or [], access))


@router.get("/{key}/calendar")
def calendar(
    key: str, request: Request, start: date | None = None, end: date | None = None
) -> dict:
    def build(view: roadmap_read.View) -> dict:
        first = start or view.today.replace(day=1)
        try:
            last = end or first + timedelta(days=41)
        except OverflowError:
            raise HTTPException(400, "start is too late a date") from None
        if not 0 <= (last - first).days <= MAX_RANGE_DAYS:
            raise HTTPException(400, f"end must be within {MAX_RANGE_DAYS} days after start")
        return roadmap_read.calendar(view, first, last)

    return _view(request, key, build)


@router.get("/{key}/graph")
def graph(key: str, request: Request, milestone: str = "") -> dict:
    fleet, access = _fleet(request), _access(request)
    return _view(
        request,
        key,
        lambda v: roadmap_read.graph(v, milestone, v.readable_fleet(fleet, access)),
    )


@router.get("/{key}/team")
def team(key: str, request: Request) -> dict:
    fleet, access = _fleet(request), _access(request)
    return _view(request, key, lambda v: roadmap_read.team(v, v.readable_fleet(fleet, access)))


@router.get("/{key}/people/{person}")
def person_section(key: str, person: str, request: Request) -> dict:
    fleet, access = _fleet(request), _access(request)
    return _view(
        request,
        key,
        lambda v: roadmap_read.person_section(v, person, v.readable_fleet(fleet, access)),
    )
