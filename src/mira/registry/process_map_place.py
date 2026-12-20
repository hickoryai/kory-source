"""Place work on map jobs, confirm agent-written jobs, and read the gaps.

A suggestion never counts as placed. Only a person, or an agent that names the
person who told it to, places a ticket or marks it as serving no job. Every
read applies the reader's access check, so no list or count includes a ticket
the reader cannot open.
"""

from __future__ import annotations

import time
from typing import Any

from mira.registry import access as _access
from mira.registry.access import AccessContext
from mira.registry.db import RegistryDB, is_unique_violation
from mira.registry.model import Actor, Forbidden, NotFound, RegistryError
from mira.registry.process_map import (
    GAP_RULES,
    LINK_STATES,
    MAX_TEXT,
    _new_id,
    job_gaps,
)
from mira.registry.process_map_read import (
    _LIVE,
    _brief,
    _job_counts,
    _job_node,
    _map_row,
    _raci_by_node,
    _variants,
    _work_scope,
)
from mira.registry.service import _work_status_sql

MAX_PAGE = 200


def _who(actor: Actor, on_behalf_of: str, via_tool: bool = False) -> tuple[str, str]:
    """The stored actor and the person behind it, or a refusal for a bare agent."""
    person = (on_behalf_of or "").strip()
    if actor.kind == "human" and not via_tool:
        return actor.sub, ""
    if not person:
        raise Forbidden(
            "an agent may only suggest a job; to place work, name the person who told it to"
        )
    return actor.sub, person[:MAX_TEXT]


def place_work(
    db: RegistryDB,
    reg: Any,
    work_key: str,
    *,
    map_key: str,
    job_id: str | None,
    state: str,
    reason: str,
    actor: Actor,
    access: AccessContext | None,
    on_behalf_of: str = "",
    via_tool: bool = False,
) -> dict:
    if state not in LINK_STATES:
        raise RegistryError(f"state must be one of {', '.join(LINK_STATES)}")
    reason = (reason or "").strip()[:MAX_TEXT]
    if state == "suggested" and not reason:
        raise RegistryError("a suggestion needs a reason")
    if state in ("placed", "suggested") and not job_id:
        raise RegistryError("job is required")
    if state == "suggested":
        who, person = actor.sub, (on_behalf_of or "").strip()[:MAX_TEXT]
    else:
        who, person = _who(actor, on_behalf_of, via_tool)
    m = _map_row(db, map_key)
    node = _job_node(db, m["id"], job_id)["id"] if state != "none" else ""
    work_id = reg.work_id_for(work_key, access)
    row = db.execute("SELECT corpus_id FROM registry_work WHERE id = ?", [work_id])
    if not row:
        raise NotFound(f"no work {work_key}")
    now = time.time()
    for _ in range(2):
        have = db.execute(
            "SELECT id, state FROM map_work_links WHERE map_id = ? AND work_id = ?",
            [m["id"], work_id],
        )
        if have and state == "suggested" and have[0][1] != "suggested":
            # A person's decision stands; a suggestion cannot undo it.
            return {"work": work_id, "state": have[0][1], "changed": False}
        if have:
            db.execute(
                "UPDATE map_work_links SET node_id = ?, state = ?, actor = ?, on_behalf_of = ?, "
                "reason = ?, updated_at = ? WHERE id = ?",
                [node, state, who, person, reason, now, have[0][0]],
            )
            break
        try:
            db.execute(
                "INSERT INTO map_work_links (id, map_id, node_id, work_id, state, actor, "
                "on_behalf_of, reason, corpus_id, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    _new_id("mwl"),
                    m["id"],
                    node,
                    work_id,
                    state,
                    who,
                    person,
                    reason,
                    row[0][0],
                    now,
                    now,
                ],
            )
            break
        except Exception as exc:  # a concurrent first write: retry as an update
            if not is_unique_violation(exc):
                raise
    return {
        "work": work_id,
        "map": map_key,
        "job": job_id if state != "none" else None,
        "state": state,
        "changed": True,
    }


def confirm_job(db: RegistryDB, key: str, job_id: str, actor: str) -> dict:
    """A person confirms a job an agent wrote. A repeat, or a person's job, changes nothing."""
    m = _map_row(db, key)
    job = _job_node(db, m["id"], job_id)
    if job["said_by"] != "agent":
        return {"job": job_id, "confirmed": False, "changed": False, "reason": "said_by_person"}
    if job["confirmed_by"]:
        return {
            "job": job_id,
            "confirmed": True,
            "changed": False,
            "confirmed_by": job["confirmed_by"],
        }
    now = time.time()
    changed = db.execute_rowcount(
        "UPDATE map_nodes SET confirmed_by = ?, confirmed_at = ? WHERE id = ? AND confirmed_by = ''",
        [actor, now, job["id"]],
    )
    return {"job": job_id, "confirmed": True, "changed": bool(changed), "confirmed_by": actor}


def ticket_jobs(db: RegistryDB, work_id: str, access: AccessContext | None) -> list[dict]:
    """The placed job (or the suggestion) for one ticket, per map, with who answers for it."""
    w_pred, w_params = _access.visible_sql(access, "w")
    rows = db.execute(
        "SELECT m.map_key, m.name, n.ext_id, n.id, n.title, n.said_by, n.confirmed_by, l.state, l.reason "
        "FROM map_work_links l JOIN map_maps m ON m.id = l.map_id "
        "JOIN map_nodes n ON n.id = l.node_id JOIN registry_work w ON w.id = l.work_id "
        f"WHERE l.work_id = ? AND l.state IN ('placed', 'suggested') AND {w_pred} "
        "ORDER BY m.map_key",
        [work_id, *w_params],
    )
    out = []
    for key, name, ext, node_id, title, said_by, confirmed_by, state, reason in rows:
        m = _map_row(db, key)
        standard = _raci_by_node(db, m["id"], node_id).get(node_id, {"standard": {}})["standard"]
        job = {"title": title, "said_by": said_by, "confirmed_by": confirmed_by}
        entry = {
            "map": {"key": key, "name": name},
            "job": {"id": ext, "title": title},
            "state": state,
            "reason": reason,
        }
        if state == "placed":
            entry["agent_brief"] = _brief(job, standard, *_job_counts(db, node_id, access))
        out.append(entry)
    return out


def read_gaps(db: RegistryDB, key: str, access: AccessContext | None) -> dict:
    m = _map_row(db, key)
    map_id = m["id"]
    variants = _variants(db, map_id)
    raci = _raci_by_node(db, map_id)
    counts = {rule: 0 for rule, _ in GAP_RULES}
    jobs_with_gaps = 0
    jobs = db.execute("SELECT id FROM map_nodes WHERE map_id = ? AND node_kind = 'job'", [map_id])
    for (node_id,) in jobs:
        entry = raci.get(node_id, {"standard": {}, "variants": {}})
        broken = {
            g["rule"] if isinstance(g, dict) else g
            for g in job_gaps(entry["standard"], entry["variants"], variants)
        }
        jobs_with_gaps += bool(broken)
        for rule in broken:
            if rule in counts:
                counts[rule] += 1
    w_pred, w_params = _work_scope(access)
    status = _work_status_sql("w.")
    unplaced = db.execute(
        f"SELECT w.id, w.ticket, w.title, {status}, s.id, s.title, l.reason "
        "FROM registry_work w "
        "LEFT JOIN map_work_links l ON l.work_id = w.id AND l.map_id = ? "
        "LEFT JOIN map_nodes s ON s.id = l.node_id AND l.state = 'suggested' "
        f"WHERE {w_pred} AND (l.id IS NULL OR l.state = 'suggested') "
        "ORDER BY w.updated_at DESC, w.id LIMIT ?",
        [map_id, *w_params, MAX_PAGE + 1],
    )
    (unplaced_total,) = db.execute(
        "SELECT COUNT(*) FROM registry_work w LEFT JOIN map_work_links l "
        f"ON l.work_id = w.id AND l.map_id = ? WHERE {w_pred} "
        "AND (l.id IS NULL OR l.state = 'suggested')",
        [map_id, *w_params],
    )[0]
    wd_pred, wd_params = _access.visible_sql(access, "d")
    ww_pred, ww_params = _access.visible_sql(access, "w")
    undecided = db.execute(
        "SELECT d.id, d.title, d.ticket FROM registry_decisions d "
        f"WHERE d.status IN ({_LIVE}) AND {wd_pred} AND NOT EXISTS ("
        "SELECT 1 FROM map_work_links l JOIN registry_work w ON w.id = l.work_id "
        f"WHERE l.map_id = ? AND l.state = 'placed' AND UPPER(w.id) = d.ticket AND {ww_pred}) "
        "ORDER BY d.updated_at DESC, d.id LIMIT ?",
        [*wd_params, map_id, *ww_params, MAX_PAGE + 1],
    )
    (undecided_total,) = db.execute(
        "SELECT COUNT(*) FROM registry_decisions d "
        f"WHERE d.status IN ({_LIVE}) AND {wd_pred} AND NOT EXISTS ("
        "SELECT 1 FROM map_work_links l JOIN registry_work w ON w.id = l.work_id "
        f"WHERE l.map_id = ? AND l.state = 'placed' AND UPPER(w.id) = d.ticket AND {ww_pred})",
        [*wd_params, map_id, *ww_params],
    )[0]
    return {
        "map": {"key": m["key"], "name": m["name"]},
        "rules": [
            {"rule": rule, "label": label, "jobs": counts[rule]} for rule, label in GAP_RULES
        ],
        "jobs_with_gaps": jobs_with_gaps,
        "work_on_no_job": {
            "total": int(unplaced_total),
            "items": [
                {
                    "id": r[0],
                    "ticket": r[1],
                    "title": r[2],
                    "status": r[3],
                    "suggested_job": {"id": r[4], "title": r[5], "reason": r[6]} if r[4] else None,
                }
                for r in unplaced[:MAX_PAGE]
            ],
            "truncated": len(unplaced) > MAX_PAGE,
        },
        "decisions_on_no_job": {
            "total": int(undecided_total),
            "items": [{"id": r[0], "title": r[1], "ticket": r[2]} for r in undecided[:MAX_PAGE]],
            "truncated": len(undecided) > MAX_PAGE,
        },
    }
