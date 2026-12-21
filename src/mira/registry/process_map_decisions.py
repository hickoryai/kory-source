"""Decisions by map job: which job each decision serves, read through its ticket.

A decision has no placement of its own. It reaches a job through the ticket it
belongs to, so every read here joins ``map_work_links`` to the decision's ticket
and applies the reader's access check to both the ticket and the decision.
"""

from __future__ import annotations

from mira.registry import access as _access
from mira.registry.access import AccessContext
from mira.registry.db import RegistryDB
from mira.registry.process_map_read import _LIVE, _ancestors, _lines, _raci_by_node

MAX_IDS = 200


def has_maps(db: RegistryDB) -> bool:
    return bool(db.execute("SELECT 1 FROM map_maps LIMIT 1"))


def job_counts(db: RegistryDB, access: AccessContext | None) -> dict | None:
    """Live decisions on a job and off every job; ``None`` when no map is imported."""
    if not has_maps(db):
        return None
    d_pred, d_params = _access.visible_sql(access, "d")
    w_pred, w_params = _access.visible_sql(access, "w")
    (total,) = db.execute(
        f"SELECT COUNT(*) FROM registry_decisions d WHERE d.status IN ({_LIVE}) AND {d_pred}",
        d_params,
    )[0]
    (on,) = db.execute(
        "SELECT COUNT(DISTINCT d.id) FROM registry_decisions d "
        "JOIN registry_work w ON UPPER(w.id) = d.ticket "
        "JOIN map_work_links l ON l.work_id = w.id AND l.state = 'placed' "
        f"WHERE d.status IN ({_LIVE}) AND {d_pred} AND {w_pred}",
        [*d_params, *w_params],
    )[0]
    return {"on_job": int(on), "off_job": int(total) - int(on)}


def decision_jobs(
    db: RegistryDB, ids: list[str], access: AccessContext | None
) -> dict[str, list[dict]]:
    """For each readable decision, the jobs its ticket is placed on (empty if none)."""
    ids = list(dict.fromkeys(i for i in ids if i))[:MAX_IDS]
    if not ids:
        return {}
    marks = ", ".join("?" for _ in ids)
    d_pred, d_params = _access.visible_sql(access, "d")
    out: dict[str, list[dict]] = {}
    for (did,) in db.execute(
        f"SELECT d.id FROM registry_decisions d WHERE d.id IN ({marks}) AND {d_pred}",
        [*ids, *d_params],
    ):
        out[did] = []
    if not out:
        return out
    w_pred, w_params = _access.visible_sql(access, "w")
    readable = list(out)
    rows = db.execute(
        "SELECT d.id, m.map_key, m.name, n.id, n.ext_id, n.title, n.parent_id, m.id, d.ticket "
        "FROM registry_decisions d JOIN registry_work w ON UPPER(w.id) = d.ticket "
        "JOIN map_work_links l ON l.work_id = w.id AND l.state = 'placed' "
        "JOIN map_nodes n ON n.id = l.node_id JOIN map_maps m ON m.id = l.map_id "
        f"WHERE d.id IN ({', '.join('?' for _ in readable)}) AND {w_pred} "
        "ORDER BY m.name, m.map_key, n.title",
        [*readable, *w_params],
    )
    raci: dict[str, dict] = {}
    for did, key, name, node, ext, title, parent, map_id, ticket in rows:
        if map_id not in raci:
            raci[map_id] = _raci_by_node(db, map_id)
        standard = raci[map_id].get(node, {"standard": {}})["standard"]
        accountable = [x["role"] for x in _lines(standard) if "A" in x["letters"]]
        out[did].append(
            {
                "map": {"key": key, "name": name},
                "job": {"id": node, "ext_id": ext, "title": title},
                "context": _ancestors(db, parent),
                "accountable": accountable,
                "ticket": ticket,
            }
        )
    return out
