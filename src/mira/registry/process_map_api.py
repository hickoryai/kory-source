"""``/api/registry/maps``: the process map's read routes and its admin import."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field

from mira.registry import process_map, process_map_place, process_map_read
from mira.registry.api import PresentedRoute, _access, _actor, _call, _reg

# Presented like every registry route: a decision's wording reaches only those who may read it.
router = APIRouter(prefix="/api/registry/maps", tags=["process map"], route_class=PresentedRoute)


class ImportBody(BaseModel):
    # A dry run is the default: a load must be asked for.
    dry_run: bool = True
    file: dict[str, Any] = Field(default_factory=dict)


@router.get("")
def maps(request: Request) -> list[dict]:
    _actor(request)
    with _reg().work_reader() as reader:
        return process_map_read.list_maps(reader.db, _access(request))


@router.post("/import")
def import_map(body: ImportBody, request: Request) -> dict:
    actor = _actor(request, admin=True)
    return _call(
        process_map.import_map, _reg().db, body.file, actor=actor.sub, dry_run=body.dry_run
    )


@router.get("/{key}")
def map_detail(key: str, request: Request) -> dict:
    _actor(request)
    with _reg().work_reader() as reader:
        return _call(process_map_read.read_map, reader.db, key, _access(request))


@router.get("/{key}/jobs/{job_id}")
def job_detail(key: str, job_id: str, request: Request) -> dict:
    _actor(request)
    with _reg().work_reader() as reader:
        return _call(process_map_read.read_job, reader.db, key, job_id, _access(request))


@router.get("/{key}/gaps")
def gaps(key: str, request: Request) -> dict:
    _actor(request)
    with _reg().work_reader() as reader:
        return _call(process_map_place.read_gaps, reader.db, key, _access(request))


@router.post("/{key}/jobs/{job_id}/confirm")
def confirm_job(key: str, job_id: str, request: Request) -> dict:
    actor = _actor(request, admin=True)
    return _call(process_map_place.confirm_job, _reg().db, key, job_id, actor.sub)


class PlaceBody(BaseModel):
    map: str
    job: str | None = None
    state: str
    reason: str = ""


work_router = APIRouter(
    prefix="/api/registry/work", tags=["process map"], route_class=PresentedRoute
)


@work_router.put("/{work_id}/job")
def place_work(work_id: str, body: PlaceBody, request: Request) -> dict:
    actor = _actor(request)
    reg = _reg()
    return _call(
        process_map_place.place_work,
        reg.db,
        reg,
        work_id,
        map_key=body.map,
        job_id=body.job,
        state=body.state,
        reason=body.reason,
        actor=actor,
        access=_access(request),
    )
