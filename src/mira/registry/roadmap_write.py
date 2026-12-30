"""The Roadmap's write actions.

Every change is made by an agent for one person, on a token of kind ``agent``:
the token's verified ``owner`` claim, matched to a person of that roadmap. A name
passed as an argument grants nothing, and neither does a dashboard admin. Each
change runs in one transaction under the loader's lock, names the version it read, and writes one
``roadmap_events`` row.

"Owner side" of an item is its owner, then the sponsor of its company
initiative, then the roadmap's leader.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import date
from typing import Any
from uuid import uuid4

from mira.registry import access as _access
from mira.registry import roadmap_read as rr
from mira.registry import roadmap_state as rs
from mira.registry.access import AccessContext
from mira.registry.model import Actor, Forbidden, NotFound, RegistryError
from mira.registry.roadmap_import import _UNSTORABLE, LOCK_KEY, LOCK_WAIT_SECONDS

MAX_TEXT = 1000
MAX_ROWS = 50

TEXT, LINES, ROWS, NUMBER = "text", "lines", "rows", "number"
# The level a week of proof must reach, in part 3. Both set, or neither (0).
LEVEL_FIELDS = ("proof_brands", "proof_uses")
MAX_LEVEL = 1_000_000
# The writable content of each work packet part. 6 and 8 are read from work and usage.
PART_FIELDS: dict[int, dict[str, str]] = {
    1: {"conversations": ROWS},
    2: {"requirements": LINES, "questions": ROWS},
    3: dict.fromkeys(rr.BRIEF_FIELDS[:5], TEXT) | dict.fromkeys(LEVEL_FIELDS, NUMBER),
    4: dict.fromkeys(rr.BRIEF_FIELDS[5:], TEXT),
    5: dict.fromkeys(("repository", "boxes", "ticket", "decisions", "skills", "data_access"), TEXT),
    7: {"tester": TEXT, "where": TEXT, "script": LINES},
}
ROW_FIELDS = {
    "conversations": ("role", "topic", "who", "answer", "planned_on", "held_on"),
    "questions": ("question", "who", "answer"),
}
# The keys of parts 2 and 5 that only an approval writes.
APPROVAL = {2: ("approved_at", "approved_by"), 5: ("ready_at", "ready_by")}


def _text(value: Any, where: str, *, required: bool = False) -> str:
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise RegistryError(f"{where} must be text")
    if _UNSTORABLE.search(value):
        raise RegistryError(f"{where} holds a character that cannot be stored")
    value = value.strip()
    if required and not value:
        raise RegistryError(f"{where} is required")
    if len(value) > MAX_TEXT:
        raise RegistryError(f"{where} is longer than {MAX_TEXT} characters")
    if rr.HIDDEN in value:
        raise RegistryError(
            f"{where} holds {rr.HIDDEN}: that stands for text you cannot read, "
            "and saving it would lose the real text"
        )
    return value


def _day(value: Any, where: str) -> str:
    text = _text(value, where)
    if not text:
        return ""
    try:
        if date.fromisoformat(text).isoformat() != text:
            raise ValueError
    except ValueError:
        raise RegistryError(f"{where} must be a date as YYYY-MM-DD") from None
    return text


def _list(value: Any, where: str) -> list:
    if not isinstance(value, list) or len(value) > MAX_ROWS:
        raise RegistryError(f"{where} must be a list of at most {MAX_ROWS}")
    return value


def _field(kind: str, name: str, value: Any) -> Any:
    if kind == TEXT:
        return _text(value, name)
    if kind == NUMBER:
        if value is None:
            return 0
        if type(value) is not int or not 0 <= value <= MAX_LEVEL:
            raise RegistryError(f"{name} must be a whole number, 0 to clear it")
        return value
    if kind == LINES:
        return [_text(v, name, required=True) for v in _list(value, name)]
    out = []
    for i, row in enumerate(_list(value, name)):
        where = f"{name}[{i}]"
        if not isinstance(row, dict) or set(row) - set(ROW_FIELDS[name]):
            raise RegistryError(f"{where} takes only {', '.join(ROW_FIELDS[name])}")
        clean = {
            k: (_day if k.endswith("_on") else _text)(row.get(k), f"{where}.{k}")
            for k in ROW_FIELDS[name]
        }
        first = ROW_FIELDS[name][0]
        if not clean[first]:
            raise RegistryError(f"{where}.{first} is required")
        out.append(clean)
    return out


class _Change:
    """One write in progress: the roadmap as it is now, and who it is for."""

    def __init__(
        self, view: rr.View, actor: Actor, access: AccessContext | None, args: dict, now: float
    ) -> None:
        self.view, self.db, self.rm, self.now = view, view.db, view.rm, now
        self.actor = actor
        if actor.kind != "agent":
            raise Forbidden("only an agent token can change a roadmap")
        claim = actor.owner.strip().casefold()
        self.person = next((p for p in view.people if claim and p.casefold() == claim), "")
        if not self.person:
            raise Forbidden("your token names no person of this roadmap, so it can change nothing")
        if not actor.session:
            raise Forbidden("your token names no agent session, so the change cannot be recorded")
        self.reason = _text(args.get("reason"), "reason")
        self.version = str(args.get("version") or "")
        self.decision = str(args.get("decision_id") or "")
        if self.decision:
            pred, params = _access.visible_sql(access, "d")
            if not self.db.execute(
                f"SELECT 1 FROM registry_decisions d WHERE d.id = ? AND {pred}",  # noqa: S608
                [self.decision, *params],
            ):
                raise NotFound(f"no decision {self.decision!r}")

    # ── who ──

    def is_me(self, *people: str) -> bool:
        return any(p and p.casefold() == self.person.casefold() for p in people)

    def sponsor(self, initiative: str) -> str:
        ini = self.rm.initiatives[initiative]
        while ini.parent:
            ini = self.rm.initiatives[ini.parent]
        return ini.owner

    def owner_side(self, key: str) -> bool:
        item = self.rm.items[key]
        return self.is_me(self.rm.owner_of(key), self.sponsor(item.initiative), self.rm.leader)

    def need(self, allowed: bool, who: str) -> None:
        if not allowed:
            raise Forbidden(f"only {who} may do this")

    # ── what ──

    def item(self, key: str) -> str:
        if key not in self.rm.items:
            raise NotFound(f"no item {key!r}")
        return self.view.item_ids[key]

    def current(self, version: str) -> None:
        if self.version != version:
            raise RegistryError(
                "this changed since you read it; read it again and pass its version"
            )

    def log(self, subject: str, action: str, before: dict, after: dict) -> None:
        self.db.execute(
            "INSERT INTO roadmap_events (id, roadmap_id, subject_id, action, person, agent, "
            "session_id, via, reason, decision_id, before_json, after_json, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 'agent', ?, ?, ?, ?, ?)",
            [
                f"rde_{uuid4().hex[:12]}",
                self.view.id,
                subject,
                action,
                self.person,
                self.actor.sub,
                self.actor.session,
                self.reason,
                self.decision,
                json.dumps(before, sort_keys=True),
                json.dumps(after, sort_keys=True),
                self.now,
            ],
        )

    def update(self, table: str, row_id: str, values: dict) -> None:
        sets = ", ".join(f"{c} = ?" for c in values)
        self.db.execute(
            f"UPDATE {table} SET {sets} WHERE id = ?",  # noqa: S608
            [*values.values(), row_id],
        )

    def row(self, table: str, cols: tuple[str, ...], where: str, params: list) -> dict | None:
        found = self.db.execute(
            f"SELECT {', '.join(cols)} FROM {table} WHERE {where}",  # noqa: S608
            params,
        )
        return dict(zip(cols, found[0], strict=True)) if found else None

    def stored(self, table: str, cols: tuple[str, ...], row_id: str) -> dict:
        """A row the view already named."""
        return dict(self.row(table, cols, "id = ?", [row_id]) or {})


@contextmanager
def _change(reg: Any, args: dict, actor: Actor, access: AccessContext | None) -> Iterator[_Change]:
    key = str(args.get("roadmap") or "")
    # The loader's lock: a load and a write never cross, nor do two writes.
    with reg.db.transaction_holding(
        "SELECT pg_advisory_xact_lock(?)", (LOCK_KEY,), seconds=LOCK_WAIT_SECONDS
    ):
        now = reg.clock()
        yield _Change(rr.View(reg.db, key, now), actor, access, args, now)


# ── owners, dates, measures ──────────────────────────────────────────


def set_owner(c: _Change, args: dict) -> dict:
    kind, key = args.get("kind"), str(args.get("key") or "")
    owner = _text(args.get("owner"), "owner")
    if owner and owner not in c.view.people:
        raise RegistryError("owner must be the id of one of the roadmap's people, or empty")
    if kind == "item":
        row_id = c.item(key)
        table, version = "roadmap_items", rr.item_version
        c.need(
            c.is_me(c.rm.leader, c.sponsor(c.rm.items[key].initiative)),
            "the leader or the sponsor",
        )
    elif kind == "initiative":
        if key not in c.view.initiative_ids:
            raise NotFound(f"no initiative {key!r}")
        row_id = c.view.initiative_ids[key]
        table, version = "roadmap_initiatives", rr.initiative_version
        if c.rm.initiatives[key].parent:
            c.need(c.is_me(c.rm.leader, c.sponsor(key)), "the leader or the sponsor")
        else:
            c.need(c.is_me(c.rm.leader), "the leader")
    else:
        raise RegistryError("kind must be item or initiative")
    c.current(version(c.db, row_id))
    previous = c.stored(table, ("owner",), row_id)["owner"]
    if previous == owner:
        return {"changed": False, "version": c.version}
    c.update(table, row_id, {"owner": owner})
    c.db.execute(
        "INSERT INTO roadmap_owner_history (id, subject_id, previous_owner, owner, changed_by, "
        "changed_at) VALUES (?, ?, ?, ?, ?, ?)",
        [f"rdo_{uuid4().hex[:12]}", row_id, previous, owner, c.person, c.now],
    )
    c.log(row_id, "owner", {"owner": previous}, {"owner": owner})
    return {"changed": True, "version": version(c.db, row_id)}


def move_date(c: _Change, args: dict) -> dict:
    kind, key = args.get("kind"), str(args.get("key") or "")
    day = _day(args.get("date"), "date")
    if not day:
        raise RegistryError("date is required")
    if not c.reason:
        raise RegistryError("a moved date needs a reason")
    proposed = args.get("proposed")
    if proposed not in (None, True, False):
        raise RegistryError("proposed must be true or false")
    if kind == "item":
        row_id = c.item(key)
        table, version = "roadmap_items", rr.item_version
        c.need(c.owner_side(key), "the owner, the sponsor or the leader")
    elif kind == "milestone":
        row_id = rr.milestone_row(c.view, key)
        table, version = "roadmap_milestones", rr.milestone_version
        c.need(c.is_me(c.rm.leader), "the leader")
    else:
        raise RegistryError("kind must be item or milestone")
    c.current(version(c.db, row_id))
    old = c.stored(table, ("due_on", "proposed"), row_id)
    new = {"due_on": day, "proposed": old["proposed"] if proposed is None else int(proposed)}
    if new == old:
        return {"changed": False, "version": c.version}
    # Only `proposed`: `file_proposed` is what the last load said.
    c.update(table, row_id, new)
    if day != old["due_on"]:
        c.db.execute(
            "INSERT INTO roadmap_date_moves (id, subject_id, from_on, to_on, moved_by, moved_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [f"rdd_{uuid4().hex[:12]}", row_id, old["due_on"], day, c.person, c.now],
        )
    c.log(row_id, "date", old, new)
    return {"changed": True, "version": version(c.db, row_id)}


def set_measure(c: _Change, args: dict) -> dict:
    key = str(args.get("initiative") or "")
    if key not in c.view.initiative_ids:
        raise NotFound(f"no initiative {key!r}")
    row_id = c.view.initiative_ids[key]
    ini = c.rm.initiatives[key]
    c.need(c.is_me(ini.owner, c.sponsor(key), c.rm.leader), "the owner, the sponsor or the leader")
    if c.rm.children.get(key):
        raise RegistryError(f"an {rs.TOP} that holds {rs.SUB}s has no measure")
    if not (ini.starts_on and ini.ends_on and ini.starts_on < ini.ends_on):
        raise RegistryError("a measure needs the initiative's start before its end")
    numbers = {}
    for name in ("start", "target"):
        value = args.get(name)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not abs(value) < 1e15:
            raise RegistryError(f"{name} must be a number")
        numbers[name] = float(value)
    if numbers["start"] == numbers["target"]:
        raise RegistryError("target must differ from start")
    c.current(rr.initiative_version(c.db, row_id))
    new = {
        "measure_name": _text(args.get("name"), "name", required=True),
        "measure_unit": _text(args.get("unit"), "unit"),
        "measure_start": numbers["start"],
        "measure_target": numbers["target"],
        "measure_source": _text(args.get("source"), "source"),
    }
    old = c.stored("roadmap_initiatives", tuple(new), row_id)
    if old == new:
        return {"changed": False, "version": c.version}
    values: dict = dict(new)
    # A row from before migration 043 has no file baseline: what it held is the file's.
    if not c.stored("roadmap_initiatives", ("file_measure_json",), row_id)["file_measure_json"]:
        values["file_measure_json"] = json.dumps(old, sort_keys=True)
    c.update("roadmap_initiatives", row_id, values)
    c.log(row_id, "measure", old, new)
    return {"changed": True, "version": rr.initiative_version(c.db, row_id)}


# ── the work packet ──────────────────────────────────────────────────


def _part(c: _Change, item_id: str, part: int) -> dict:
    found = c.row(
        "roadmap_packet_parts", ("content_json",), "item_id = ? AND part = ?", [item_id, part]
    )
    return json.loads(found["content_json"]) if found else {}


def _save_part(c: _Change, item_id: str, part: int, content: dict) -> None:
    text = json.dumps(content, sort_keys=True)
    found = c.row("roadmap_packet_parts", ("id",), "item_id = ? AND part = ?", [item_id, part])
    if found:
        c.update("roadmap_packet_parts", found["id"], {"content_json": text, "updated_at": c.now})
    else:
        c.db.execute(
            "INSERT INTO roadmap_packet_parts (id, item_id, part, content_json, updated_at) "
            "VALUES (?, ?, ?, ?, ?)",
            [f"rdk_{uuid4().hex[:12]}", item_id, part, text, c.now],
        )


_BRIEF_COLS = (
    "id",
    "status",
    "note",
    "approved_by",
    "approved_at",
    "system_approved_by",
    "system_approved_at",
    "drafted_at",
    *rr.BRIEF_FIELDS,
    *LEVEL_FIELDS,
)


def _brief(c: _Change, item_id: str) -> dict | None:
    return c.row("roadmap_briefs", _BRIEF_COLS, "item_id = ?", [item_id])


def edit_packet(c: _Change, args: dict) -> dict:
    key, part = str(args.get("item") or ""), args.get("part")
    if type(part) is not int or part not in PART_FIELDS:
        raise RegistryError("part must be 1, 2, 3, 4, 5 or 7; parts 6 and 8 are read only")
    item_id = c.item(key)
    fields = PART_FIELDS[part]
    given = args.get("content")
    if not isinstance(given, dict) or not given or set(given) - set(fields):
        raise RegistryError(f"content of part {part} takes {', '.join(fields)}")
    given = {name: _field(fields[name], name, value) for name, value in given.items()}
    c.current(rr.part_version(c.db, item_id, part))
    # Part 1 has no approval of its own: it closes with the brief's.
    brief = _brief(c, item_id) if part in (1, 3, 4) else None
    stored = {} if part in (3, 4) else _part(c, item_id, part)
    empty = {TEXT: "", NUMBER: 0, LINES: [], ROWS: []}
    absent = {k: empty[kind] for k, kind in fields.items()}
    old = {**absent, **(brief or {})} if part in (3, 4) else stored
    changed = {k: v for k, v in given.items() if old.get(k, empty[fields[k]]) != v}
    if not changed:
        return {"changed": False, "version": c.version}
    approved = bool(
        (brief and brief["status"] == "approved")
        or (part in APPROVAL and stored.get(APPROVAL[part][0]))
    )
    if part == 7:
        c.need(c.owner_side(key), "the owner, the sponsor or the leader")
    elif approved:
        c.need(c.owner_side(key), "the owner, the sponsor or the leader, once it is approved,")
    # A later load may shorten the brand list; that must not block a text edit.
    if part == 3 and any(k in changed for k in LEVEL_FIELDS):
        _check_level(c, {k: changed.get(k, old.get(k) or 0) for k in LEVEL_FIELDS})
    if part in (3, 4):
        _save_brief(c, item_id, brief, changed)
    else:
        content = {**stored, **changed}
        for name in APPROVAL.get(part, ()):
            content.pop(name, None)
        _save_part(c, item_id, part, content)
    c.log(
        item_id,
        f"edit part {part}",
        {k: old.get(k) for k in changed} | ({"approved": True} if approved else {}),
        changed,
    )
    return {"changed": True, "version": rr.part_version(c.db, item_id, part)}


def _check_level(c: _Change, level: dict) -> None:
    brands, uses = (level[k] for k in LEVEL_FIELDS)
    if bool(brands) != bool(uses):
        raise RegistryError("set proof_brands and proof_uses together, or clear both")
    if c.view.brands and brands > len(c.view.brands):
        raise RegistryError(f"proof_brands is more than the roadmap's {len(c.view.brands)} brands")


def _save_brief(c: _Change, item_id: str, brief: dict | None, changed: dict) -> None:
    """Edited content waits for approval again. A new proposal also waits for the leader."""
    old = brief or {}
    pending = bool(old.get("proposes")) and not old.get("system_approved_by")
    if pending and "proposes" in changed and not changed["proposes"]:
        raise Forbidden("only the leader may drop a proposed new system: name the existing one")
    proposes = changed.get("proposes", old.get("proposes", ""))
    keeps = "proposes" not in changed and bool(old.get("system_approved_by"))
    values = {
        **changed,
        "status": "new_system" if proposes and not keeps else "waiting",
        "note": "",
        "approved_by": "",
        "approved_at": 0.0,
    }
    if not keeps:
        values |= {"system_approved_by": "", "system_approved_at": 0.0}
    # "Waiting since" starts again when it comes back from approved or sent back.
    if old.get("status") not in ("waiting", "new_system"):
        values["drafted_at"] = c.now
    if brief:
        c.update("roadmap_briefs", brief["id"], values)
        return
    values = {"id": f"rdb_{uuid4().hex[:12]}", "item_id": item_id, **values}
    c.db.execute(
        f"INSERT INTO roadmap_briefs ({', '.join(values)}) "  # noqa: S608
        f"VALUES ({', '.join('?' for _ in values)})",
        list(values.values()),
    )


def review_brief(c: _Change, args: dict) -> dict:
    """Approve requirements or agent setup, or approve or send back the brief."""
    key, what, verdict = str(args.get("item") or ""), args.get("what"), args.get("verdict")
    item_id = c.item(key)
    part = {"requirements": 2, "brief": 3, "setup": 5}.get(str(what))
    if part is None:
        raise RegistryError("what must be requirements, setup or brief")
    if verdict not in ("approve", "send_back") or (verdict == "send_back" and part != 3):
        raise RegistryError("verdict must be approve, or send_back for a brief")
    c.need(c.owner_side(key), "the owner, the sponsor or the leader")
    c.current(rr.part_version(c.db, item_id, part))
    today = c.view.today.isoformat()
    if part != 3:
        content = _part(c, item_id, part)
        stamp, by = APPROVAL[part]
        if not any(content.get(k) for k in PART_FIELDS[part]):
            raise RegistryError(f"there is no {what} to approve")
        if content.get(stamp):
            return {"changed": False, "version": c.version}
        _save_part(c, item_id, part, {**content, stamp: today, by: c.person})
        c.log(item_id, f"approve {what}", {}, {stamp: today})
        return {"changed": True, "version": rr.part_version(c.db, item_id, part)}
    brief = _brief(c, item_id)
    if not brief:
        raise RegistryError("there is no brief")
    if verdict == "approve" and not any(brief[k] for k in rr.BRIEF_FIELDS):
        raise RegistryError("there is no brief to approve")
    status = brief["status"]
    if verdict == "approve":
        if status == "approved":
            return {"changed": False, "version": c.version}
        if status == "new_system":
            raise RegistryError("the leader must first approve the new system it proposes")
        if status != "waiting":
            raise RegistryError("this brief was sent back; it must be edited first")
        values = {"status": "approved", "approved_by": c.person, "approved_at": c.now}
        after = {"status": "approved"}
    else:
        note = _text(args.get("note"), "note", required=True)
        if status == "sent_back":
            return {"changed": False, "version": c.version}
        values = {"status": "sent_back", "note": note, "approved_by": "", "approved_at": 0.0}
        after = {"status": "sent_back", "note": note}
    c.update("roadmap_briefs", brief["id"], values)
    c.log(item_id, f"{verdict.replace('_', ' ')} brief", {"status": status}, after)
    return {"changed": True, "version": rr.brief_version(c.db, item_id)}


def review_new_system(c: _Change, args: dict) -> dict:
    key, verdict = str(args.get("item") or ""), args.get("verdict")
    item_id = c.item(key)
    if verdict not in ("approve", "use_existing"):
        raise RegistryError("verdict must be approve or use_existing")
    c.need(c.is_me(c.rm.leader), "the leader")
    c.current(rr.brief_version(c.db, item_id))
    brief = _brief(c, item_id)
    if not brief or brief["status"] != "new_system":
        raise RegistryError("no new system is waiting for approval here")
    before = {"status": "new_system", "proposes": brief["proposes"]}
    if verdict == "approve":
        values = {"status": "waiting", "system_approved_by": c.person, "system_approved_at": c.now}
        after = {"status": "waiting", "proposes": brief["proposes"]}
        action = "approve new system"
    else:
        note = _text(args.get("note"), "note", required=True)
        values = {"status": "sent_back", "note": note, "proposes": ""}
        after = {"status": "sent_back", "note": note}
        action = "use existing system"
    c.update("roadmap_briefs", brief["id"], values)
    c.log(item_id, action, before, after)
    return {"changed": True, "version": rr.brief_version(c.db, item_id)}


def record_user_test(c: _Change, args: dict) -> dict:
    key, result = str(args.get("item") or ""), args.get("result")
    item_id = c.item(key)
    if result not in ("pass", "fail"):
        raise RegistryError("result must be pass or fail")
    note = _text(args.get("note"), "note")
    named = str(c.rm.items[key].test_plan.get("tester") or "")
    c.need(
        c.is_me(named) or c.owner_side(key),
        "the tester named in part 7, the owner, the sponsor or the leader",
    )
    if not c.rm.state(key).shipped:
        raise RegistryError("a user test is recorded only on a shipped item")
    tester = named or c.person
    c.db.execute(
        "INSERT INTO roadmap_user_tests (id, item_id, tester, recorded_by, result, note, "
        "tested_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        [f"rdu_{uuid4().hex[:12]}", item_id, tester, c.person, result, note, c.now],
    )
    c.log(item_id, "user test", {}, {"result": result, "tester": tester, "note": note})
    return {"changed": True}


def record_milestone_decision(c: _Change, args: dict) -> dict:
    key = str(args.get("milestone") or "")
    row_id = rr.milestone_row(c.view, key)
    result = _text(args.get("result"), "result", required=True)
    old = c.stored(
        "roadmap_milestones", ("decision_question", "decision_owner", "decision_result"), row_id
    )
    if not old["decision_question"]:
        raise RegistryError("this milestone carries no decision")
    c.need(c.is_me(old["decision_owner"], c.rm.leader), "the decision's owner or the leader")
    c.current(rr.milestone_version(c.db, row_id))
    # `decided_question` and `decided_result` hold the answer a load set aside for
    # an earlier question: recording this one leaves them.
    c.update("roadmap_milestones", row_id, {"decision_result": result, "decided_at": c.now})
    c.log(
        row_id,
        "milestone decision",
        {"result": old["decision_result"]},
        {"result": result, "question": old["decision_question"]},
    )
    return {"changed": True, "version": rr.milestone_version(c.db, row_id)}


def write(
    reg: Any,
    action: Callable[[_Change, dict], dict],
    args: dict,
    actor: Actor,
    access: AccessContext | None,
) -> dict:
    with _change(reg, args, actor, access) as change:
        return action(change, args)
