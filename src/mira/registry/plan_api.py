"""``/api/registry/plan``: the read behind the zoomable planning views."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request

from mira.registry import plan_read
from mira.registry.api import _access, _actor, _call, _reg
from mira.registry.wording import viewer_for_user

# No presenting route class: the read words its own titles, inside its snapshot.
router = APIRouter(prefix="/api/registry/plan", tags=["planning"])


@router.get("/graph")
def graph(request: Request, window: str = plan_read.DEFAULT_WINDOW) -> dict:
    _actor(request)
    if window not in plan_read.WINDOWS:
        raise HTTPException(400, f"window must be one of {', '.join(plan_read.WINDOWS)}")
    reg, access = _reg(), _access(request)
    viewer = viewer_for_user(request.state.user)
    with reg.work_reader() as reader, reader.db.transaction(snapshot=True):
        return _call(plan_read.graph, reader.db, reg.clock(), access, viewer, window)
