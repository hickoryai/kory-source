"""``/api/registry/plan``: the read behind the zoomable planning views."""

from __future__ import annotations

import gzip

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import JSONResponse

from mira.registry import plan_read
from mira.registry.api import _access, _actor, _call, _reg
from mira.registry.wording import viewer_for_user

# No presenting route class: the read words its own titles, inside its snapshot.
router = APIRouter(prefix="/api/registry/plan", tags=["planning"])


def _gzip_accepted(header: str) -> bool:
    """Whether ``Accept-Encoding`` allows gzip: its own entry, else the ``*`` one."""
    weights: dict[str, float] = {}
    for part in header.lower().split(","):
        name, _, parameter = part.partition(";")
        label, _, value = parameter.partition("=")
        weight = 1.0
        if label.strip() == "q":
            try:
                weight = float(value)
            except ValueError:
                weight = 0.0
        weights[name.strip()] = weight
    return weights.get("gzip", weights.get("*", 0.0)) > 0


def _sent(request: Request, payload: dict) -> Response:
    """``payload`` as JSON, compressed here: it is large, and a proxy may not compress it."""
    response = JSONResponse(payload, headers={"Vary": "Accept-Encoding"})
    if not _gzip_accepted(",".join(request.headers.getlist("accept-encoding"))):
        return response
    return Response(
        gzip.compress(bytes(response.body), compresslevel=5),
        media_type="application/json",
        headers={"Vary": "Accept-Encoding", "Content-Encoding": "gzip"},
    )


@router.get("/graph")
def graph(request: Request, window: str = plan_read.DEFAULT_WINDOW, decision: str = "") -> Response:
    _actor(request)
    if window not in plan_read.WINDOWS:
        raise HTTPException(400, f"window must be one of {', '.join(plan_read.WINDOWS)}")
    reg, access = _reg(), _access(request)
    viewer = viewer_for_user(request.state.user)
    with reg.work_reader() as reader, reader.db.transaction(snapshot=True):
        payload = _call(plan_read.graph, reader.db, reg.clock(), access, viewer, window, decision)
    return _sent(request, payload)
