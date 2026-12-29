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
    for part in header.lower().split(","):
        name, _, weight = part.partition(";")
        if name.strip() == "gzip":
            return weight.replace(" ", "") not in ("q=0", "q=0.0", "q=0.00", "q=0.000")
    return False


def _sent(request: Request, payload: dict) -> Response:
    """``payload`` as JSON, compressed here: it is large, and a proxy may not compress it."""
    response = JSONResponse(payload, headers={"Vary": "Accept-Encoding"})
    if not _gzip_accepted(request.headers.get("accept-encoding", "")):
        return response
    return Response(
        gzip.compress(bytes(response.body), compresslevel=5),
        media_type="application/json",
        headers={"Vary": "Accept-Encoding", "Content-Encoding": "gzip"},
    )


@router.get("/graph")
def graph(request: Request, window: str = plan_read.DEFAULT_WINDOW) -> Response:
    _actor(request)
    if window not in plan_read.WINDOWS:
        raise HTTPException(400, f"window must be one of {', '.join(plan_read.WINDOWS)}")
    reg, access = _reg(), _access(request)
    viewer = viewer_for_user(request.state.user)
    with reg.work_reader() as reader, reader.db.transaction(snapshot=True):
        payload = _call(plan_read.graph, reader.db, reg.clock(), access, viewer, window)
    return _sent(request, payload)
