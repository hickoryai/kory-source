"""Agent tools for the process map: read a job, search the map, place a ticket."""

from __future__ import annotations

from typing import Any

from mira.registry import process_map_place, process_map_read
from mira.registry.access import AccessContext
from mira.registry.db import RegistryDB
from mira.registry.model import Actor, RegistryError

_STR = {"type": "string"}
MAX_RESULTS = 25


def _tool(name: str, description: str, properties: dict, required: list[str]) -> dict:
    return {
        "name": name,
        "description": description,
        "inputSchema": {"type": "object", "properties": properties, "required": required},
    }


TOOLS = [
    _tool(
        "get_map_job",
        "Read one job on the process map: who is Accountable, Responsible and Consulted, the "
        "decisions in force on it, the open work, and what an agent is told about it.",
        {"map": _STR, "job": {"type": "string", "description": "The job id."}},
        ["map", "job"],
    ),
    _tool(
        "search_map",
        "Find jobs on the process map by words in the job, activity or process, or by a role "
        "that answers for it. Give map to search one map.",
        {"query": _STR, "role": _STR, "process": _STR, "map": _STR},
        [],
    ),
    _tool(
        "place_work",
        "Suggest a job for a ticket, with a reason. A suggestion never counts as placed. To "
        "place a ticket on a job, or mark it as serving no job, pass on_behalf_of: the person "
        "who told you to. Without it only a suggestion is accepted.",
        {
            "ticket": {"type": "string", "description": "The ticket key, such as ENG-123."},
            "map": _STR,
            "job": _STR,
            "state": {"type": "string", "enum": ["placed", "suggested", "none"]},
            "reason": _STR,
            "on_behalf_of": _STR,
        },
        ["ticket", "map", "state"],
    ),
]
TOOL_NAMES = frozenset(t["name"] for t in TOOLS)


def search(db: RegistryDB, args: dict, access: AccessContext | None) -> dict:
    where = ["j.node_kind = 'job'"]
    params: list[Any] = []
    if args.get("map"):
        where.append("m.map_key = ?")
        params.append(str(args["map"]))
    for word in str(args.get("query") or "").lower().split()[:8]:
        where.append("(LOWER(j.title) LIKE ? OR LOWER(p.title) LIKE ? OR LOWER(pp.title) LIKE ?)")
        params += [f"%{word}%"] * 3
    if args.get("process"):
        where.append("LOWER(COALESCE(pp.title, p.title)) LIKE ?")
        params.append(f"%{str(args['process']).lower()}%")
    if args.get("role"):
        where.append(
            "EXISTS (SELECT 1 FROM map_raci x JOIN map_roles r ON r.id = x.role_id "
            "WHERE x.node_id = j.id AND x.letter <> '-' "
            "AND LOWER(r.name) LIKE ?)"
        )
        params.append(f"%{str(args['role']).lower()}%")
    rows = db.execute(
        "SELECT m.map_key, j.ext_id, j.title, p.title, pp.title FROM map_nodes j "
        "JOIN map_maps m ON m.id = j.map_id "
        "LEFT JOIN map_nodes p ON p.id = j.parent_id LEFT JOIN map_nodes pp ON pp.id = p.parent_id "
        f"WHERE {' AND '.join(where)} ORDER BY m.map_key, j.sort_order, j.title LIMIT ?",
        [*params, MAX_RESULTS + 1],
    )
    return {
        "jobs": [
            {"map": r[0], "job": r[1], "title": r[2], "context": [t for t in (r[3], r[4]) if t]}
            for r in rows[:MAX_RESULTS]
        ],
        "truncated": len(rows) > MAX_RESULTS,
    }


def call_tool(reg: Any, name: str, args: dict, actor: Actor, access: AccessContext | None) -> dict:
    if name == "get_map_job":
        with reg.work_reader() as reader:
            return process_map_read.read_job(
                reader.db, str(args.get("map") or ""), str(args.get("job") or ""), access
            )
    if name == "search_map":
        with reg.work_reader() as reader:
            return search(reader.db, args, access)
    if name == "place_work":
        ticket = str(args.get("ticket") or "")
        if not ticket:
            raise RegistryError("ticket is required")
        return process_map_place.place_work(
            reg.db,
            reg,
            ticket,
            map_key=str(args.get("map") or ""),
            job_id=str(args["job"]) if args.get("job") else None,
            state=str(args.get("state") or ""),
            reason=str(args.get("reason") or ""),
            actor=actor,
            access=access,
            on_behalf_of=str(args.get("on_behalf_of") or ""),
            via_tool=True,
        )
    raise RegistryError(f"unknown tool {name}")
