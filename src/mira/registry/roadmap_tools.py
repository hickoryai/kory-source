"""Agent tools for the Roadmap: read it, and make its changes."""

from __future__ import annotations

from typing import Any

from mira.registry import roadmap_read as rr
from mira.registry import roadmap_state as rs
from mira.registry import roadmap_write as rw
from mira.registry.access import AccessContext
from mira.registry.model import Actor, RegistryError

_STR = {"type": "string"}
_DATE = {"type": "string", "description": "YYYY-MM-DD"}
_NUM = {"type": "number"}
_VERSION = {"type": "string", "description": "The version you read. A stale one is refused."}
_WHO = " The change is made for the person your token names; a name in an argument grants nothing."


def _tool(name: str, description: str, properties: dict, required: list[str]) -> dict:
    return {
        "name": name,
        "description": description,
        "inputSchema": {"type": "object", "properties": properties, "required": required},
    }


def _write(name: str, description: str, properties: dict, required: list[str]) -> dict:
    return _tool(
        name,
        description + _WHO,
        {"roadmap": _STR, **properties, "reason": _STR, "decision_id": _STR},
        ["roadmap", *required],
    )


def _enum(*values: str) -> dict:
    return {"type": "string", "enum": list(values)}


TOOLS = [
    _tool(
        "get_roadmap",
        "Without roadmap: list the roadmaps. With it: what needs someone, the "
        f"{rs.TOP}s with their {rs.SUB}s and "
        "the milestones, each with the version a change must name.",
        {"roadmap": _STR},
        [],
    ),
    _tool(
        "get_roadmap_decision_contexts",
        "What each ticket's decision is part of on a roadmap, by ticket id: steps, from the "
        f"{rs.TOP} down to the item that counts the ticket; sets_free, the unshipped "
        "items that wait on that item, soonest first; and more, how many wait behind those. "
        "A ticket that no item counts, or that you may not read, has no steps. "
        f"At most {rr.MAX_CONTEXT_TICKETS} ticket ids in one call; a longer list is refused.",
        {"roadmap": _STR, "tickets": {"type": "array", "items": _STR}},
        ["roadmap", "tickets"],
    ),
    _tool(
        "get_roadmap_milestone",
        "One roadmap milestone: its journey, deliverables, decision and version.",
        {"roadmap": _STR, "milestone": _STR},
        ["roadmap", "milestone"],
    ),
    _tool(
        "get_work_packet",
        "The work packet of one checkpoint or deliverable: the eight parts with their status "
        "and version, the next action and the change history. Part 6 lists tickets only.",
        {"roadmap": _STR, "item": _STR},
        ["roadmap", "item"],
    ),
    _write(
        "set_roadmap_owner",
        f"Assign or clear (empty owner) the owner of an item or {rs.SUB}, or an "
        f"{rs.TOP}'s sponsor. Kind initiative covers both levels.",
        {
            "kind": _enum("item", "initiative"),
            "key": _STR,
            "owner": _STR,
            "version": _VERSION,
        },
        ["kind", "key", "owner", "version"],
    ),
    _write(
        "move_roadmap_date",
        "Move the date of an item or milestone. A reason is required.",
        {
            "kind": _enum("item", "milestone"),
            "key": _STR,
            "date": _DATE,
            "proposed": {"type": "boolean"},
            "version": _VERSION,
        },
        ["kind", "key", "date", "version", "reason"],
    ),
    _write(
        "edit_work_packet",
        "Write part 1, 2, 3, 4, 5 or 7 of a work packet; only the fields given change. "
        "1: conversations [{role, topic, who, answer, planned_on, held_on}]. "
        "2: requirements [text], questions [{question, who, answer}]. "
        "3: result, journey, proof_check, proof_level, outcome_check, proof_brands and "
        "proof_uses (a week of proof counts when that many brands each reach that many uses). "
        "4: builds_on, lives_at, look, proposes (a new system or screen location; the leader "
        "must approve it). 5: repository, boxes, ticket, decisions, skills, data_access. "
        "7: tester, where, script [text]. Editing approved content clears its approval.",
        {
            "item": _STR,
            "part": {"type": "integer", "enum": list(rw.PART_FIELDS)},
            "content": {"type": "object"},
            "version": _VERSION,
        },
        ["item", "part", "content", "version"],
    ),
    _write(
        "review_work_brief",
        "Approve a work packet's requirements or agent setup, or approve or send back its "
        "brief (send_back needs a note). Call it only when the person told you to.",
        {
            "item": _STR,
            "what": _enum("requirements", "setup", "brief"),
            "verdict": _enum("approve", "send_back"),
            "note": _STR,
            "version": _VERSION,
        },
        ["item", "what", "verdict", "version"],
    ),
    _write(
        "review_new_system",
        "The leader's answer to a proposed new system or screen location: approve it, or "
        "use_existing with a note naming what to use. Call it only when the person told you to.",
        {
            "item": _STR,
            "verdict": _enum("approve", "use_existing"),
            "note": _STR,
            "version": _VERSION,
        },
        ["item", "verdict", "version"],
    ),
    _write(
        "record_user_test",
        "Record the result of the user test of a shipped item.",
        {"item": _STR, "result": _enum("pass", "fail"), "note": _STR},
        ["item", "result"],
    ),
    _write(
        "record_milestone_decision",
        "Record the answer to a milestone's decision question. Call it only when the person "
        "told you to.",
        {"milestone": _STR, "result": _STR, "version": _VERSION},
        ["milestone", "result", "version"],
    ),
    _write(
        "set_roadmap_measure",
        f"Set the measure and target of a {rs.SUB}, or of an {rs.TOP} that has none. "
        "It records no measured values.",
        {
            "initiative": _STR,
            "name": _STR,
            "unit": _STR,
            "start": _NUM,
            "target": _NUM,
            "source": _STR,
            "version": _VERSION,
        },
        ["initiative", "name", "start", "target", "version"],
    ),
]
TOOL_NAMES = frozenset(t["name"] for t in TOOLS)

_ACTIONS = {
    "set_roadmap_owner": rw.set_owner,
    "move_roadmap_date": rw.move_date,
    "edit_work_packet": rw.edit_packet,
    "review_work_brief": rw.review_brief,
    "review_new_system": rw.review_new_system,
    "record_user_test": rw.record_user_test,
    "record_milestone_decision": rw.record_milestone_decision,
    "set_roadmap_measure": rw.set_measure,
}
# A session's ticket, pull request and task are not part of these reads.
_NO_FLEET: dict = {"sessions": [], "workstations": []}


def _overview(view: rr.View, access: AccessContext) -> dict:
    rm = view.rm
    initiatives = []
    for key, ini in rm.initiatives.items():
        measure = ini.measure
        initiatives.append(
            {
                "key": key,
                "parent": ini.parent,
                "name": ini.name,
                "owner": view.person(ini.owner),
                "measure": None
                if measure is None
                else {
                    "name": measure.name,
                    "unit": measure.unit,
                    "start": measure.start,
                    "target": measure.target,
                    "source": measure.source,
                },
                "version": rr.initiative_version(view.db, view.initiative_ids[key]),
            }
        )
    milestones = [
        {
            **rr.milestone_summary(view, m.key),
            "version": rr.milestone_version(view.db, rr.milestone_row(view, m.key)),
        }
        for m in rm.milestones
    ]
    payload = {
        "roadmap": {"key": view.key, "name": view.name, "leader": view.person(rm.leader)},
        "as_of": view.today,
        "people": [{"id": k, "name": v} for k, v in view.people.items()],
        "needs_you": view.rows(rm.needs_you()),
        "initiatives": initiatives,
        "milestones": milestones,
    }
    return view.readable_text(payload, access)


def _read(view: rr.View, name: str, args: dict, access: AccessContext) -> dict:
    if name == "get_roadmap":
        return _overview(view, access)
    if name == "get_roadmap_decision_contexts":
        found = rr.decision_contexts(view, args["tickets"], access)
        return view.readable_text(found, access)
    if name == "get_roadmap_milestone":
        key = str(args.get("milestone") or "")
        page = rr.milestone_page(view, key, _NO_FLEET)
        row_id = rr.milestone_row(view, key)
        page["version"] = rr.milestone_version(view.db, row_id)
        page["history"] = view.readable(rr.history(view, row_id), access)
        return view.readable_text(page, access)
    key = str(args.get("item") or "")
    found = rr.packet(view, key, access, _NO_FLEET, as_stored=True)
    packet = view.readable_text(found, access)
    row_id = view.item_ids[key]
    packet["version"] = rr.item_version(view.db, row_id)
    for part in packet["parts"]:
        if part["number"] in rw.PART_FIELDS:
            part["version"] = rr.part_version(view.db, row_id, part["number"])
    return packet


def call_tool(reg: Any, name: str, args: dict, actor: Actor, access: AccessContext) -> Any:
    if name in _ACTIONS:
        return rw.write(reg, _ACTIONS[name], args, actor, access)
    if name not in TOOL_NAMES:
        raise RegistryError(f"unknown tool {name}")
    if name == "get_roadmap_decision_contexts":
        tickets = args.get("tickets")
        if not isinstance(tickets, list) or not all(isinstance(t, str) for t in tickets):
            raise RegistryError("tickets must be a list of ticket ids")
        rr.check_context_tickets(tickets)
    with reg.work_reader() as reader, reader.db.transaction(snapshot=True):
        if name == "get_roadmap" and not args.get("roadmap"):
            return {"roadmaps": rr.list_roadmaps(reader.db, reg.clock(), access)}
        view = rr.View(reader.db, str(args.get("roadmap") or ""), reg.clock())
        return _read(view, name, args, access)
