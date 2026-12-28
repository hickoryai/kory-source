"""Read the process map: the list of maps, one map with its counts, and one job.

Counts of work and decisions join the existing record tables and apply the
reader's access check, so a count never includes a ticket the reader cannot open.
A decision reaches a job through the ticket it belongs to.
"""

from __future__ import annotations

import json

from mira.registry import access as _access
from mira.registry.access import AccessContext
from mira.registry.db import RegistryDB
from mira.registry.model import LIVE_STATUSES, NotFound
from mira.registry.process_map import (
    GAP_RULES,
    MAX_JOB_DECISIONS,
    MAX_JOB_WORK,
    NO_LINE,
    apply_overrides,
    job_gaps,
)
from mira.registry.service import _work_status_sql

_LIVE = ", ".join(repr(s) for s in LIVE_STATUSES)


def _map_row(db: RegistryDB, key: str) -> dict:
    rows = db.execute(
        "SELECT id, map_key, name, kind, system_name, updated_at FROM map_maps WHERE map_key = ?",
        [key],
    )
    if not rows:
        raise NotFound(f"no map {key}")
    r = rows[0]
    return {"id": r[0], "key": r[1], "name": r[2], "kind": r[3], "system": r[4], "updated_at": r[5]}


def _last_import(db: RegistryDB, map_id: str) -> dict | None:
    rows = db.execute(
        "SELECT actor, created_at, counts, file_sha256 FROM map_imports WHERE map_id = ? "
        "ORDER BY created_at DESC LIMIT 1",
        [map_id],
    )
    if not rows:
        return None
    actor, at, counts, digest = rows[0]
    try:
        counts = json.loads(counts)
    except ValueError:
        counts = {}
    return {"actor": actor, "at": at, "counts": counts, "file_sha256": digest}


def _work_scope(access: AccessContext | None) -> tuple[str, list]:
    """Placed, open, readable work: the join every count starts from."""
    pred, params = _access.visible_sql(access, "w")
    return (
        f"w.status <> 'retired' AND {_work_status_sql('w.')} NOT IN ('done', 'canceled') AND {pred}",
        params,
    )


def list_maps(db: RegistryDB, access: AccessContext | None) -> list[dict]:
    rows = db.execute(
        "SELECT m.id, m.map_key, m.name, m.kind, m.system_name, m.updated_at, "
        "(SELECT COUNT(*) FROM map_nodes n WHERE n.map_id = m.id AND n.node_kind = 'job'), "
        "(SELECT COUNT(*) FROM map_roles r WHERE r.map_id = m.id), "
        "(SELECT COUNT(*) FROM map_variants v WHERE v.map_id = m.id) "
        "FROM map_maps m ORDER BY m.name, m.map_key"
    )
    open_pred, open_params = _work_scope(access)
    open_work = dict(
        db.execute(
            "SELECT l.map_id, COUNT(*) FROM map_work_links l JOIN registry_work w ON w.id = l.work_id "
            f"WHERE l.state = 'placed' AND {open_pred} GROUP BY l.map_id",
            open_params,
        )
    )
    return [
        {
            "key": r[1],
            "name": r[2],
            "kind": r[3],
            "system": r[4],
            "updated_at": r[5],
            "jobs": int(r[6]),
            "roles": int(r[7]),
            "variants": int(r[8]),
            "open_work": int(open_work.get(r[0], 0)),
            "last_import": _last_import(db, r[0]),
        }
        for r in rows
    ]


def _raci_by_node(db: RegistryDB, map_id: str, node_id: str | None = None) -> dict[str, dict]:
    """Each job's standard lines and variant overrides, as role and variant names."""
    where, params = "r.map_id = ?", [map_id]
    if node_id:
        where, params = where + " AND r.node_id = ?", [*params, node_id]
    out: dict[str, dict] = {}
    for node, role, letter, letters, variant in db.execute(
        "SELECT r.node_id, ro.name, r.letter, r.letters, COALESCE(v.name, '') FROM map_raci r "
        "JOIN map_roles ro ON ro.id = r.role_id LEFT JOIN map_variants v ON v.id = r.variant_id "
        f"WHERE {where} ORDER BY ro.sort_order, ro.name",
        params,
    ):
        entry = out.setdefault(node, {"standard": {}, "variants": {}})
        # A row from before `letters` reads as its one letter. An older release that
        # changed only `letter` leaves `letters` stale, so `letter` wins on a mismatch.
        held = letters if letters and (not letter or letter == letters[0]) else letter
        if variant:
            entry["variants"].setdefault(variant, {})[role] = held
        else:
            entry["standard"][role] = held
    return out


def _variants(db: RegistryDB, map_id: str) -> list[str]:
    return [
        r[0]
        for r in db.execute(
            "SELECT name FROM map_variants WHERE map_id = ? ORDER BY sort_order, name", [map_id]
        )
    ]


def read_map(db: RegistryDB, key: str, access: AccessContext | None) -> dict:
    m = _map_row(db, key)
    map_id = m["id"]
    variants = _variants(db, map_id)
    nodes = [
        {
            "id": r[0],
            "kind": r[1],
            "ext_id": r[2],
            "parent": r[3],
            "title": r[4],
            "order": int(r[5]),
            "group": r[6],
            "note": r[7],
            "group_order": int(r[8]),
            "said_by": r[9],
            "confirmed_by": r[10],
            "confirmed_at": r[11],
            "system_state": r[12],
            "system": r[13],
        }
        for r in db.execute(
            "SELECT id, node_kind, ext_id, parent_id, title, sort_order, group_name, group_note, "
            "group_order, said_by, confirmed_by, confirmed_at, system_state, system_name "
            "FROM map_nodes WHERE map_id = ? ORDER BY group_order, sort_order, ext_id",
            [map_id],
        )
    ]
    roles = [
        {"id": r[0], "name": r[1], "group": r[2], "people": int(r[3])}
        for r in db.execute(
            "SELECT id, name, group_name, people FROM map_roles WHERE map_id = ? "
            "ORDER BY sort_order, name",
            [map_id],
        )
    ]
    raci = _raci_by_node(db, map_id)
    work_pred, work_params = _work_scope(access)
    open_work = dict(
        db.execute(
            "SELECT l.node_id, COUNT(*) FROM map_work_links l JOIN registry_work w ON w.id = l.work_id "
            f"WHERE l.map_id = ? AND l.state = 'placed' AND {work_pred} GROUP BY l.node_id",
            [map_id, *work_params],
        )
    )
    dec_pred, dec_params = _access.visible_sql(access, "d")
    w_pred, w_params = _access.visible_sql(access, "w")
    decisions = dict(
        db.execute(
            "SELECT l.node_id, COUNT(DISTINCT d.id) FROM map_work_links l "
            "JOIN registry_work w ON w.id = l.work_id "
            "JOIN registry_decisions d ON d.ticket = UPPER(w.id) "
            f"WHERE l.map_id = ? AND l.state = 'placed' AND d.status IN ({_LIVE}) "
            f"AND {w_pred} AND {dec_pred} GROUP BY l.node_id",
            [map_id, *w_params, *dec_params],
        )
    )
    jobs = []
    for node in nodes:
        if node["kind"] != "job":
            continue
        entry = raci.get(node["id"], {"standard": {}, "variants": {}})
        gaps = job_gaps(entry["standard"], entry["variants"], variants)
        jobs.append(
            {
                **node,
                "raci": {
                    "standard": [_line(r, ltr) for r, ltr in entry["standard"].items()],
                    "variants": {
                        v: [_line(r, ltr) for r, ltr in diff.items()]
                        for v, diff in entry["variants"].items()
                    },
                },
                "open_work": int(open_work.get(node["id"], 0)),
                "decisions": int(decisions.get(node["id"], 0)),
                "gaps": len({g["rule"] for g in gaps}),
            }
        )
    structure = [n for n in nodes if n["kind"] != "job"]
    groups: dict[str, dict] = {}
    for n in structure:
        if n["kind"] == "process":
            g = groups.setdefault(
                n["group"],
                {"name": n["group"], "note": n["note"], "order": n["group_order"], "processes": []},
            )
            g["processes"].append(n["id"])
    return {
        "map": {k: v for k, v in m.items() if k != "id"},
        "last_import": _last_import(db, map_id),
        "variants": variants,
        "roles": roles,
        "groups": sorted(groups.values(), key=lambda g: g["order"]),
        "nodes": [*structure, *jobs],
        "gap_rules": [{"rule": k, "label": label} for k, label in GAP_RULES],
    }


def _job_node(db: RegistryDB, map_id: str, job_id: str) -> dict:
    rows = db.execute(
        "SELECT id, title, parent_id, said_by, confirmed_by, confirmed_at, system_state, system_name "
        "FROM map_nodes WHERE map_id = ? AND node_kind = 'job' AND ext_id = ?",
        [map_id, job_id],
    )
    if not rows:
        raise NotFound(f"no job {job_id}")
    r = rows[0]
    return {
        "id": r[0],
        "ext_id": job_id,
        "title": r[1],
        "parent": r[2],
        "said_by": r[3],
        "confirmed_by": r[4],
        "confirmed_at": r[5],
        "system_state": r[6],
        "system": r[7],
    }


def read_job(db: RegistryDB, key: str, job_id: str, access: AccessContext | None) -> dict:
    m = _map_row(db, key)
    map_id = m["id"]
    job = _job_node(db, map_id, job_id)
    variants = _variants(db, map_id)
    entry = _raci_by_node(db, map_id, job["id"]).get(job["id"], {"standard": {}, "variants": {}})
    standard = entry["standard"]
    by_variant = {v: apply_overrides(standard, entry["variants"].get(v)) for v in variants}
    context = _ancestors(db, job["parent"])
    refs = [
        {"kind": r[0], "title": r[1], "url": r[2]}
        for r in db.execute(
            "SELECT ref_kind, title, url FROM map_refs WHERE node_id = ? ORDER BY sort_order, title",
            [job["id"]],
        )
    ]
    w_pred, w_params = _access.visible_sql(access, "w")
    status = _work_status_sql("w.")
    work_rows = db.execute(
        f"SELECT w.id, w.ticket, w.title, {status} FROM map_work_links l "
        "JOIN registry_work w ON w.id = l.work_id "
        f"WHERE l.node_id = ? AND l.state = 'placed' AND w.status <> 'retired' AND {w_pred} "
        "ORDER BY w.updated_at DESC, w.id LIMIT ?",
        [job["id"], *w_params, MAX_JOB_WORK + 1],
    )
    (work_total,) = db.execute(
        "SELECT COUNT(*) FROM map_work_links l JOIN registry_work w ON w.id = l.work_id "
        f"WHERE l.node_id = ? AND l.state = 'placed' AND w.status <> 'retired' AND {w_pred}",
        [job["id"], *w_params],
    )[0]
    d_pred, d_params = _access.visible_sql(access, "d")
    decision_rows = db.execute(
        "SELECT DISTINCT d.id, d.title, d.ticket, d.status, d.updated_at FROM map_work_links l "
        "JOIN registry_work w ON w.id = l.work_id JOIN registry_decisions d ON d.ticket = UPPER(w.id) "
        f"WHERE l.node_id = ? AND l.state = 'placed' AND d.status IN ({_LIVE}) AND {w_pred} AND {d_pred} "
        "ORDER BY d.updated_at DESC, d.id LIMIT ?",
        [job["id"], *w_params, *d_params, MAX_JOB_DECISIONS + 1],
    )
    work = [{"id": r[0], "ticket": r[1], "title": r[2], "status": r[3]} for r in work_rows]
    decisions = [{"id": r[0], "title": r[1], "ticket": r[2], "status": r[3]} for r in decision_rows]
    gaps = job_gaps(standard, entry["variants"], variants)
    open_work, decisions_total = _job_counts(db, job["id"], access)
    return {
        "map": {"key": m["key"], "name": m["name"]},
        "job": {**job, "context": context},
        "raci": {
            "standard": _lines(standard),
            "variants": {v: _lines(by_variant[v]) for v in variants},
            "differs": sorted(entry["variants"]),
        },
        "gaps": gaps,
        "work": work[:MAX_JOB_WORK],
        "work_total": int(work_total),
        "work_truncated": len(work) > MAX_JOB_WORK,
        "decisions": decisions[:MAX_JOB_DECISIONS],
        "decisions_total": decisions_total,
        "decisions_truncated": len(decisions) > MAX_JOB_DECISIONS,
        "refs": refs,
        "agent_brief": _brief(job, standard, open_work, decisions_total),
    }


def _job_counts(db: RegistryDB, node_id: str, access: AccessContext | None) -> tuple[int, int]:
    """Every open ticket and live decision on a job, whatever the list caps cut off."""
    work_pred, work_params = _work_scope(access)
    (open_work,) = db.execute(
        "SELECT COUNT(*) FROM map_work_links l JOIN registry_work w ON w.id = l.work_id "
        f"WHERE l.node_id = ? AND l.state = 'placed' AND {work_pred}",
        [node_id, *work_params],
    )[0]
    w_pred, w_params = _access.visible_sql(access, "w")
    d_pred, d_params = _access.visible_sql(access, "d")
    (decisions,) = db.execute(
        "SELECT COUNT(DISTINCT d.id) FROM map_work_links l "
        "JOIN registry_work w ON w.id = l.work_id JOIN registry_decisions d ON d.ticket = UPPER(w.id) "
        f"WHERE l.node_id = ? AND l.state = 'placed' AND d.status IN ({_LIVE}) AND {w_pred} AND {d_pred}",
        [node_id, *w_params, *d_params],
    )[0]
    return int(open_work), int(decisions)


def _ancestors(db: RegistryDB, node_id: str) -> list[dict]:
    """The activity and process above a job, nearest first."""
    out: list[dict] = []
    while node_id and len(out) < 3:
        rows = db.execute(
            "SELECT title, node_kind, parent_id FROM map_nodes WHERE id = ?", [node_id]
        )
        if not rows:
            break
        out.append({"kind": rows[0][1], "title": rows[0][0]})
        node_id = rows[0][2]
    return out


def _line(role: str, letters: str) -> dict:
    """One read line. `letter` is the strongest letter, kept for older readers."""
    return {"role": role, "letter": letters[0], "letters": list(letters)}


def _lines(raci: dict[str, str]) -> list[dict]:
    return [_line(r, ltr) for r, ltr in raci.items() if ltr != NO_LINE]


def _brief(job: dict, standard: dict[str, str], open_work: int, decisions: int) -> dict:
    """What an agent is told about a job: who answers for it, and what is in flight."""
    names = {ltr: [r for r, x in standard.items() if ltr in x] for ltr in "RACI"}
    parts = [f"Job: {job['title']}."]
    for ltr, label in (("A", "Accountable"), ("R", "Responsible"), ("C", "Consulted")):
        parts.append(f"{label}: {', '.join(names[ltr]) or 'no role'}.")
    parts.append(f"{decisions} decision(s) in force; {open_work} open ticket(s) on this job.")
    if job["said_by"] == "agent" and not job["confirmed_by"]:
        parts.append("An agent wrote this job and no person has confirmed it.")
    return {
        "accountable": names["A"],
        "responsible": names["R"],
        "consulted": names["C"],
        "informed": names["I"],
        "decisions": decisions,
        "open_work": open_work,
        "unconfirmed": job["said_by"] == "agent" and not job["confirmed_by"],
        "text": " ".join(parts),
    }
