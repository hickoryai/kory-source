"""The Work page's tie to map jobs: filters, ordering and the job shown on each ticket.

Placement itself lives in ``process_map_place``. This module only reads
``map_work_links``. It never imports the service, so the service can use it.
Every row it annotates was already read through the caller's access check.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from mira.registry.db import RegistryDB
from mira.registry.model import NotFound, RegistryError

PLACED_FILTERS = ("yes", "no", "none")
UNORDERED = 1_000_000
_BATCH = 400


def resolve_map(db: RegistryDB, key: str | None) -> dict | None:
    """The named map, or the first map when ``key`` is empty; ``None`` with no maps."""
    if key:
        rows = db.execute("SELECT id, map_key FROM map_maps WHERE map_key = ?", [key])
        if not rows:
            raise NotFound(f"no map {key}")
    else:
        rows = db.execute("SELECT id, map_key FROM map_maps ORDER BY name, map_key LIMIT 1")
    return {"id": rows[0][0], "key": rows[0][1]} if rows else None


def _link_exists(states: Iterable[str]) -> str:
    marks = ", ".join(f"'{s}'" for s in states)
    return (
        "EXISTS (SELECT 1 FROM map_work_links l WHERE l.map_id = ? "
        f"AND l.work_id = registry_work.id AND l.state IN ({marks})"
    )


def job_filters(
    db: RegistryDB, *, map_key: str | None, job: str | None, placed: str | None, status_sql: str
) -> tuple[list[str], list]:
    """WHERE parts and params for the ``job`` and ``placed`` filters of the work list."""
    if not job and not placed:
        if map_key:
            resolve_map(db, map_key)
        return [], []
    if placed and placed not in PLACED_FILTERS:
        raise RegistryError(f"placed must be one of {', '.join(PLACED_FILTERS)}")
    found = resolve_map(db, map_key)
    if found is None:
        raise NotFound("no map has been imported")
    where: list[str] = []
    params: list[Any] = []
    if job:
        rows = db.execute(
            "SELECT id FROM map_nodes WHERE map_id = ? AND node_kind = 'job' AND ext_id = ?",
            [found["id"], job],
        )
        if not rows:
            raise NotFound(f"no job {job}")
        where.append(_link_exists(["placed"]) + " AND l.node_id = ?)")
        params += [found["id"], rows[0][0]]
    if placed == "yes":
        where.append(_link_exists(["placed"]) + ")")
        params.append(found["id"])
    elif placed == "none":
        where.append(_link_exists(["none"]) + ")")
        params.append(found["id"])
    elif placed == "no":
        # To place: open work with no placed job and not marked as serving none.
        where.append("NOT " + _link_exists(["placed", "none"]) + ")")
        where.append(f"{status_sql} NOT IN ('done', 'canceled')")
        params.append(found["id"])
    return where, params


def job_order(map_id: str) -> tuple[str, list]:
    """ORDER BY terms that sort work by flow, process, then job.

    Placed work comes first, then work marked as serving no job, then the rest.
    Every term is a total order down to the stable process and job ids, so two
    jobs that share a sort order still form separate runs of rows.
    """
    joins = (
        "FROM map_work_links l "
        "JOIN map_nodes j ON j.id = l.node_id "
        "LEFT JOIN map_nodes a ON a.id = j.parent_id AND a.node_kind = 'activity' "
        "LEFT JOIN map_nodes p ON p.id = (CASE WHEN a.id IS NULL THEN j.parent_id "
        "ELSE a.parent_id END) "
        "WHERE l.map_id = ? AND l.work_id = registry_work.id AND l.state = 'placed'"
    )

    def pick(expr: str, default: str) -> str:
        return f"COALESCE((SELECT {expr} {joins}), {default})"

    kind = (
        "COALESCE((SELECT MIN(CASE l.state WHEN 'placed' THEN 0 ELSE 1 END) "
        "FROM map_work_links l WHERE l.map_id = ? AND l.work_id = registry_work.id "
        "AND l.state IN ('placed', 'none')), 2)"
    )
    terms = [
        kind,
        pick("p.group_order", str(UNORDERED)),
        pick("p.sort_order", str(UNORDERED)),
        pick("p.ext_id", "''"),
        pick("COALESCE(a.sort_order, -1)", str(UNORDERED)),
        pick("COALESCE(a.ext_id, '')", "''"),
        pick("j.sort_order", str(UNORDERED)),
        pick("j.ext_id", "''"),
    ]
    return ", ".join(terms), [map_id] * len(terms)


def _entry(map_key: str, row: tuple | None) -> dict:
    if row is None:
        return {"map": map_key, "state": "unplaced"}
    state, reason, ext_id, title, said_by, confirmed_by, activity, process, process_id = row
    entry: dict[str, Any] = {"map": map_key, "state": state, "reason": reason or ""}
    if ext_id:
        entry.update(
            job=ext_id,
            title=title or "",
            activity=activity or "",
            process=process or "",
            process_id=process_id or "",
            said_by=said_by or "person",
            confirmed=bool(confirmed_by),
        )
    return entry


_LINK_SELECT = (
    "SELECT l.work_id, l.state, l.reason, j.ext_id, j.title, j.said_by, j.confirmed_by, "
    "a.title, p.title, m.map_key, p.ext_id FROM map_work_links l "
    "JOIN map_maps m ON m.id = l.map_id "
    "LEFT JOIN map_nodes j ON j.id = l.node_id "
    "LEFT JOIN map_nodes a ON a.id = j.parent_id AND a.node_kind = 'activity' "
    "LEFT JOIN map_nodes p ON p.id = (CASE WHEN a.id IS NULL THEN j.parent_id "
    "ELSE a.parent_id END) "
)


def annotate(db: RegistryDB, items: list[dict], map_id: str, map_key: str) -> None:
    """Give each item ``job``: its placement state in one map and the job it names."""
    by_id: dict[str, tuple] = {}
    ids = [w["id"] for w in items]
    for start in range(0, len(ids), _BATCH):
        batch = ids[start : start + _BATCH]
        marks = ", ".join("?" for _ in batch)
        for r in db.execute(
            f"{_LINK_SELECT}WHERE l.map_id = ? AND l.work_id IN ({marks})", [map_id, *batch]
        ):
            by_id[r[0]] = (r[1], r[2], r[3], r[4], r[5], r[6], r[7], r[8], r[10])
    for w in items:
        w["job"] = _entry(map_key, by_id.get(w["id"]))


def placements(db: RegistryDB, work_id: str) -> list[dict]:
    """One entry per map for a ticket: where it sits in each, or that it is unplaced."""
    found = {
        r[9]: (r[1], r[2], r[3], r[4], r[5], r[6], r[7], r[8], r[10])
        for r in db.execute(f"{_LINK_SELECT}WHERE l.work_id = ?", [work_id])
    }
    keys = [r[0] for r in db.execute("SELECT map_key FROM map_maps ORDER BY name, map_key")]
    return [_entry(k, found.get(k)) for k in keys]
