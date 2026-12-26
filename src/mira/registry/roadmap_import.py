"""Load roadmaps from ``kory-roadmap/1`` JSON files.

    python -m mira.registry.roadmap_import FILE... [--dry-run]

One file describes one roadmap's structure: initiatives, dated items, milestones
and their links. A second load of the same ``roadmap.key`` updates by key. A load
never writes or clears a fact that states come from (shipped time, brief, proof,
user test, packet content); it only changes a date or an owner when the file's
own value changed. A dry run does the whole load and rolls it back.

The format is documented in ``docs/roadmap.md``. Nothing here names an
organization. Access and the actor are the Map import's.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import sys
import time
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

from mira.registry.db import RegistryDB, default_location, is_unique_violation
from mira.registry.model import RegistryError, reaches
from mira.registry.tables import work_key

FORMAT = "kory-roadmap/1"
KEY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$")
KINDS = ("checkpoint", "deliverable")
MAX_TEXT = 1000
MAX_ITEMS = 5000
MAX_INITIATIVES = 500
MAX_DEPTH = 8
LOCK_KEY = 1282_5030  # one load at a time, on a server database
LOCK_WAIT_SECONDS = 60.0


_UNSTORABLE = re.compile("[\\x00\\ud800-\\udfff]")


class _Rollback(Exception):
    """Ends a dry run: everything it did is undone."""


# ── the file ─────────────────────────────────────────────────────────


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid4().hex[:12]}"


def _dict(value: Any, where: str) -> dict:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise RegistryError(f"{where} must be an object")
    return value


def _list(value: Any, where: str) -> list:
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > MAX_ITEMS:
        raise RegistryError(f"{where} must be a list of at most {MAX_ITEMS}")
    return value


def _text(value: Any, where: str, *, required: bool = False) -> str:
    if value is None:
        value = ""
    if not isinstance(value, str) or len(value) > MAX_TEXT:
        raise RegistryError(f"{where} must be text of at most {MAX_TEXT} characters")
    if _UNSTORABLE.search(value):
        raise RegistryError(f"{where} holds a character that cannot be stored")
    value = value.strip()
    if required and not value:
        raise RegistryError(f"{where} is required")
    return value


def _key(value: Any, where: str) -> str:
    value = _text(value, where, required=True)
    if not KEY.fullmatch(value):
        raise RegistryError(f"{where} must be letters, digits, '.', ':', '-' or '_'")
    return value


def _date(value: Any, where: str, *, required: bool = False) -> str:
    text = _text(value, where, required=required)
    if text:
        try:
            if date.fromisoformat(text).isoformat() != text:
                raise ValueError
        except ValueError:
            raise RegistryError(f"{where} must be a date, YYYY-MM-DD") from None
    return text


def _number(value: Any, where: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise RegistryError(f"{where} must be a number")
    try:
        number = float(value)
    except OverflowError:
        number = math.inf
    if not math.isfinite(number):
        raise RegistryError(f"{where} must be a finite number")
    return number


def _flag(value: Any, where: str) -> int:
    if value is not None and not isinstance(value, bool):
        raise RegistryError(f"{where} must be true or false")
    return int(bool(value))


def _map_jobs(value: Any, where: str) -> list[tuple[str, str]]:
    out = []
    for i, raw in enumerate(_list(value, where)):
        raw = _dict(raw, f"{where}[{i}]")
        pair = (
            _text(raw.get("map"), f"{where}[{i}].map", required=True),
            _text(raw.get("job"), f"{where}[{i}].job", required=True),
        )
        if pair not in out:
            out.append(pair)
    return out


def _measure(value: Any, where: str, starts: str, ends: str) -> dict:
    empty: dict[str, Any] = {
        "name": "",
        "unit": "",
        "start": 0.0,
        "target": 0.0,
        "source": "",
        "values": [],
    }
    if value is None:
        return empty
    raw = _dict(value, where)
    out: dict[str, Any] = {
        "name": _text(raw.get("name"), f"{where}.name", required=True),
        "unit": _text(raw.get("unit"), f"{where}.unit"),
        "start": _number(raw.get("start"), f"{where}.start"),
        "target": _number(raw.get("target"), f"{where}.target"),
        "source": _text(raw.get("source"), f"{where}.source"),
        "values": [],
    }
    if out["start"] == out["target"]:
        raise RegistryError(f"{where}.target must differ from its start")
    if not (starts and ends and starts < ends):
        raise RegistryError(f"{where} needs the initiative's starts_on before its ends_on")
    seen = set()
    for i, raw_value in enumerate(_list(raw.get("values"), f"{where}.values")):
        at = f"{where}.values[{i}]"
        raw_value = _dict(raw_value, at)
        on = _date(raw_value.get("on"), f"{at}.on", required=True)
        if on in seen:
            raise RegistryError(f"{at}.on is listed twice")
        seen.add(on)
        out["values"].append(
            {
                "on": on,
                "value": _number(raw_value.get("value"), f"{at}.value"),
                "source": _text(raw_value.get("source"), f"{at}.source") or out["source"],
            }
        )
    return out


def parse_file(payload: Any) -> dict:
    """Validate a file and return it in one normal form. Raises ``RegistryError``."""
    body = _dict(payload, "file")
    if body.get("format") != FORMAT:
        raise RegistryError(f"format must be {FORMAT!r}")
    head = _dict(body.get("roadmap"), "roadmap")
    zone = _text(head.get("timezone"), "roadmap.timezone") or "UTC"
    try:
        ZoneInfo(zone)
    except (KeyError, ValueError, OSError):
        raise RegistryError("roadmap.timezone is not a known time zone") from None
    roadmap = {
        "key": _key(head.get("key"), "roadmap.key"),
        "name": _text(head.get("name"), "roadmap.name", required=True),
        "starts_on": _date(head.get("starts_on"), "roadmap.starts_on"),
        "timezone": zone,
    }
    brands: list[str] = []
    for i, raw in enumerate(_list(head.get("brands"), "roadmap.brands")):
        brand = _text(raw, f"roadmap.brands[{i}]", required=True)
        # What the feed refuses could never be counted.
        if len(brand) > 200 or "[hidden]" in brand:
            raise RegistryError(f"roadmap.brands[{i}] must be at most 200 characters of text")
        if brand.casefold() in {b.casefold() for b in brands}:
            raise RegistryError(f"roadmap.brands[{i}] is listed twice")
        brands.append(brand)
    roadmap["brands_json"] = json.dumps(brands) if brands else ""
    people = []
    for i, raw in enumerate(_list(body.get("people"), "people")):
        raw = _dict(raw, f"people[{i}]")
        pid = _text(raw.get("id"), f"people[{i}].id", required=True)
        people.append({"id": pid, "name": _text(raw.get("name"), f"people[{i}].name") or pid})
    roadmap["leader"] = _text(head.get("leader"), "roadmap.leader")
    if roadmap["leader"] and roadmap["leader"] not in {p["id"] for p in people}:
        raise RegistryError("roadmap.leader must be the id of one of the people")

    initiatives: list[dict] = []
    items: list[dict] = []
    seen_initiative: set[str] = set()
    seen_item: set[str] = set()

    def walk(raw: Any, where: str, parent: str, depth: int) -> None:
        raw = _dict(raw, where)
        key = _key(raw.get("key"), f"{where}.key")
        if key in seen_initiative:
            raise RegistryError(f"initiative key {key!r} is listed twice")
        seen_initiative.add(key)
        if len(seen_initiative) > MAX_INITIATIVES or depth > MAX_DEPTH:
            raise RegistryError("too many initiatives, or nested too deeply")
        starts = _date(raw.get("starts_on"), f"{where}.starts_on")
        ends = _date(raw.get("ends_on"), f"{where}.ends_on")
        children = _list(raw.get("initiatives"), f"{where}.initiatives")
        own = _list(raw.get("items"), f"{where}.items")
        if children and (own or raw.get("measure")):
            raise RegistryError(
                f"{where}: an initiative that holds initiatives has no items and no measure"
            )
        initiatives.append(
            {
                "key": key,
                "parent": parent,
                "name": _text(raw.get("name"), f"{where}.name", required=True),
                "goal": _text(raw.get("goal"), f"{where}.goal"),
                "owner": _text(raw.get("owner"), f"{where}.owner"),
                "starts_on": starts,
                "ends_on": ends,
                "measure": _measure(raw.get("measure"), f"{where}.measure", starts, ends),
                "map_jobs": _map_jobs(raw.get("map_jobs"), f"{where}.map_jobs"),
                "order": len(initiatives),
            }
        )
        for i, child in enumerate(children):
            walk(child, f"{where}.initiatives[{i}]", key, depth + 1)
        for i, raw_item in enumerate(own):
            items.append(_item(raw_item, f"{where}.items[{i}]", key))

    def _item(raw: Any, where: str, initiative: str) -> dict:
        raw = _dict(raw, where)
        key = _key(raw.get("key"), f"{where}.key")
        if key in seen_item:
            raise RegistryError(f"item key {key!r} is listed twice")
        seen_item.add(key)
        if len(seen_item) > MAX_ITEMS:
            raise RegistryError(f"at most {MAX_ITEMS} items")
        kind = _text(raw.get("kind"), f"{where}.kind") or "checkpoint"
        if kind not in KINDS:
            raise RegistryError(f"{where}.kind must be one of {', '.join(KINDS)}")
        work = []
        for ticket in _list(raw.get("work"), f"{where}.work"):
            found = work_key(_text(ticket, f"{where}.work"))
            if not found:
                raise RegistryError(f"{where}.work must list ticket keys such as ABC-123")
            if found not in work:
                work.append(found)
        needs = []
        for i, need in enumerate(_list(raw.get("needs"), f"{where}.needs")):
            need = _dict(need, f"{where}.needs[{i}]")
            other = _text(need.get("item"), f"{where}.needs[{i}].item", required=True)
            road, _, item_key = other.rpartition("/")
            needs.append(
                {
                    "roadmap": road or roadmap["key"],
                    "item": item_key,
                    "result": _text(need.get("result"), f"{where}.needs[{i}].result"),
                }
            )
        return {
            "key": key,
            "initiative": initiative,
            "kind": kind,
            "title": _text(raw.get("title"), f"{where}.title", required=True),
            "date": _date(raw.get("date"), f"{where}.date", required=True),
            "proposed": _flag(raw.get("proposed"), f"{where}.proposed"),
            "exit": _text(raw.get("exit"), f"{where}.exit"),
            "owner": _text(raw.get("owner"), f"{where}.owner"),
            "milestone": _text(raw.get("milestone"), f"{where}.milestone"),
            "map_jobs": _map_jobs(raw.get("map_jobs"), f"{where}.map_jobs"),
            "work": work,
            "needs": needs,
            "order": len(items),
        }

    for i, raw in enumerate(_list(body.get("initiatives"), "initiatives")):
        walk(raw, f"initiatives[{i}]", "", 0)

    milestones = []
    seen_ms: set[str] = set()
    for i, raw in enumerate(_list(body.get("milestones"), "milestones")):
        where = f"milestones[{i}]"
        raw = _dict(raw, where)
        key = _key(raw.get("key"), f"{where}.key")
        if key in seen_ms:
            raise RegistryError(f"milestone key {key!r} is listed twice")
        seen_ms.add(key)
        decision = _dict(raw.get("decision"), f"{where}.decision")
        journey = []
        for j, step in enumerate(_list(raw.get("journey"), f"{where}.journey")):
            at = f"{where}.journey[{j}]"
            step = _dict(step, at)
            refs = [_text(k, f"{at}.items") for k in _list(step.get("items"), f"{at}.items")]
            if set(refs) - seen_item:
                raise RegistryError(f"{at}.items names an item that is not in the file")
            journey.append(
                {"title": _text(step.get("title"), f"{at}.title", required=True), "items": refs}
            )
        milestones.append(
            {
                "key": key,
                "name": _text(raw.get("name"), f"{where}.name", required=True),
                "summary": _text(raw.get("summary"), f"{where}.summary"),
                "date": _date(raw.get("date"), f"{where}.date"),
                "proposed": _flag(raw.get("proposed"), f"{where}.proposed"),
                "journey": journey,
                "question": _text(decision.get("question"), f"{where}.decision.question"),
                "decider": _text(decision.get("owner"), f"{where}.decision.owner"),
                "order": i,
            }
        )
    for item in items:
        if item["milestone"] and item["milestone"] not in seen_ms:
            raise RegistryError(f"item {item['key']!r} names a milestone that is not in the file")

    conflicts: list[dict] = []
    for i, raw in enumerate(_list(body.get("conflicts"), "conflicts")):
        where = f"conflicts[{i}]"
        raw = _dict(raw, where)
        key = _text(raw.get("item"), f"{where}.item", required=True)
        if key not in seen_item or any(c["item"] == key for c in conflicts):
            raise RegistryError(f"{where}.item must name an item of the file, once")
        conflicts.append(
            {
                "item": key,
                "text": _text(raw.get("text"), f"{where}.text", required=True),
                "until": _date(raw.get("until"), f"{where}.until"),
            }
        )
    return {
        "roadmap": roadmap,
        "people": people,
        "initiatives": initiatives,
        "items": items,
        "milestones": milestones,
        "conflicts": conflicts,
    }


# ── the load ─────────────────────────────────────────────────────────


def _rows(
    db: RegistryDB, table: str, cols: tuple[str, ...], where: str, params: list
) -> list[dict]:
    found = db.execute(f"SELECT {', '.join(cols)} FROM {table} WHERE {where}", params)  # noqa: S608
    return [dict(zip(cols, row, strict=True)) for row in found]


def _insert(db: RegistryDB, table: str, values: dict) -> None:
    marks = ", ".join("?" for _ in values)
    db.execute(
        f"INSERT INTO {table} ({', '.join(values)}) VALUES ({marks})",  # noqa: S608
        list(values.values()),
    )


def _update(db: RegistryDB, table: str, row_id: str, values: dict) -> None:
    sets = ", ".join(f"{c} = ?" for c in values)
    db.execute(f"UPDATE {table} SET {sets} WHERE id = ?", [*values.values(), row_id])  # noqa: S608


def _delete(db: RegistryDB, table: str, column: str, value: str) -> None:
    db.execute(f"DELETE FROM {table} WHERE {column} = ?", [value])  # noqa: S608


def _tally() -> dict:
    # kept: a row something else wrote, which the file would have changed or removed.
    return {"added": 0, "changed": 0, "removed": 0, "kept": 0}


def _upsert(
    db: RegistryDB, table: str, prefix: str, have: dict | None, values: dict, counts: dict
) -> str:
    """Insert ``values``, or update the columns of ``have`` that differ. Returns the id."""
    if have is None:
        row_id = _new_id(prefix)
        _insert(db, table, {"id": row_id, **values})
        counts["added"] += 1
        return row_id
    changed = {c: v for c, v in values.items() if have.get(c) != v}
    if changed:
        _update(db, table, have["id"], changed)
        counts["changed"] += 1
    return have["id"]


def _sync_links(
    db: RegistryDB,
    table: str,
    prefix: str,
    owner_col: str,
    owner_id: str,
    key_cols: tuple[str, ...],
    want: dict[tuple, dict],
    counts: dict,
    on_insert: dict | None = None,
) -> None:
    """Make one owner's file-made link rows match the file. Other rows stay.

    ``on_insert`` is written with a new row only, so a reload keeps it."""
    cols = ("id", "origin", *key_cols, *next(iter(want.values()), {}))
    have = {
        tuple(row[c] for c in key_cols): row
        for row in _rows(db, table, cols, f"{owner_col} = ?", [owner_id])
    }
    for key, extra in want.items():
        row = have.get(key)
        values = {owner_col: owner_id, **dict(zip(key_cols, key, strict=True)), **extra}
        if row is None:
            row = {"id": _new_id(prefix), "origin": "file", **values, **(on_insert or {})}
            _insert(db, table, row)
            counts["added"] += 1
        elif any(row.get(c) != v for c, v in extra.items()):
            if row["origin"] == "file":
                _update(db, table, row["id"], extra)
                counts["changed"] += 1
            else:
                counts["kept"] += 1
    for key, row in have.items():
        if key not in want:
            if row["origin"] == "file":
                _delete(db, table, "id", row["id"])
                counts["removed"] += 1
            else:
                counts["kept"] += 1


def _mark_changed(old: dict, flag: int) -> bool:
    """Whether a load should write the file's "proposed" flag over the stored mark."""
    if old["file_proposed"] < 0:  # not recorded yet: the mark may have been cleared in place
        return not flag
    return old["file_proposed"] != flag


ITEM_HISTORY = (
    ("roadmap_briefs", "item_id"),
    ("roadmap_proofs", "item_id"),
    ("roadmap_user_tests", "item_id"),
    ("roadmap_packet_parts", "item_id"),
    ("roadmap_date_moves", "subject_id"),
    ("roadmap_owner_history", "subject_id"),
    ("roadmap_events", "subject_id"),
)
# Rows a load writes too. One another writer made is history.
SHARED = (
    ("roadmap_work_links", "item_id"),
    ("roadmap_map_links", "owner_id"),
    ("roadmap_conflict_notes", "item_id"),
    ("roadmap_needs", "source_item_id"),
    ("roadmap_needs", "target_item_id"),
)


def _has_history(db: RegistryDB, item: dict) -> bool:
    if item["shipped_at"]:
        return True
    return any(
        db.execute(f"SELECT 1 FROM {table} WHERE {col} = ? LIMIT 1", [item["id"]])  # noqa: S608
        for table, col in ITEM_HISTORY
    ) or any(
        db.execute(
            f"SELECT 1 FROM {table} WHERE {col} = ? AND origin <> 'file' LIMIT 1",  # noqa: S608
            [item["id"]],
        )
        for table, col in SHARED
    )


def _owner_change(
    db: RegistryDB, subject_id: str, previous: str, owner: str, actor: str, now: float
) -> None:
    _insert(
        db,
        "roadmap_owner_history",
        {
            "id": _new_id("rdo"),
            "subject_id": subject_id,
            "previous_owner": previous,
            "owner": owner,
            "changed_by": actor,
            "changed_at": now,
        },
    )


def _date_move(
    db: RegistryDB, subject_id: str, before: str, after: str, actor: str, now: float
) -> None:
    _insert(
        db,
        "roadmap_date_moves",
        {
            "id": _new_id("rdd"),
            "subject_id": subject_id,
            "from_on": before,
            "to_on": after,
            "moved_by": actor,
            "moved_at": now,
        },
    )


def _load_structure(db: RegistryDB, data: dict, actor: str, now: float) -> dict:
    head = data["roadmap"]
    counts = {
        name: _tally()
        for name in ("initiatives", "items", "milestones", "values", "links", "needs", "conflicts")
    }
    report: dict[str, Any] = {
        "roadmap": head["key"],
        "counts": counts,
        "kept_items": [],
        "kept_initiatives": [],
        "kept_milestones": [],
        "moved_dates": [],
        "removed_needs": [],
    }
    found = _rows(
        db,
        "roadmap_roadmaps",
        ("id", "name", "starts_on", "timezone", "people_json", "leader", "brands_json"),
        "roadmap_key = ?",
        [head["key"]],
    )
    values = {
        "name": head["name"],
        "starts_on": head["starts_on"],
        "timezone": head["timezone"],
        "people_json": json.dumps(data["people"], sort_keys=True),
        "leader": head["leader"],
        "brands_json": head["brands_json"],
    }
    report["created"] = not found
    if found:
        roadmap_id = found[0]["id"]
        if any(found[0][c] != v for c, v in values.items()):
            _update(db, "roadmap_roadmaps", roadmap_id, {**values, "updated_at": now})
    else:
        roadmap_id = _new_id("rdm")
        _insert(
            db,
            "roadmap_roadmaps",
            {
                "id": roadmap_id,
                "roadmap_key": head["key"],
                **values,
                "created_at": now,
                "updated_at": now,
            },
        )
    report["id"] = roadmap_id

    # ── initiatives ──
    cols: tuple[str, ...] = (
        "id",
        "initiative_key",
        "parent_id",
        "name",
        "goal",
        "owner",
        "file_owner",
        "starts_on",
        "ends_on",
        "measure_name",
        "measure_unit",
        "measure_start",
        "measure_target",
        "measure_source",
        "sort_order",
        "dropped",
        "file_measure_json",
    )
    have = {
        row["initiative_key"]: row
        for row in _rows(db, "roadmap_initiatives", cols, "roadmap_id = ?", [roadmap_id])
    }
    ids: dict[str, str] = {}
    parents = {ini["parent"] for ini in data["initiatives"]}
    for ini in data["initiatives"]:
        old = have.get(ini["key"])
        measure = ini["measure"]
        values = {
            "roadmap_id": roadmap_id,
            "initiative_key": ini["key"],
            "parent_id": ids.get(ini["parent"], ""),
            "name": ini["name"],
            "goal": ini["goal"],
            "starts_on": ini["starts_on"],
            "ends_on": ini["ends_on"],
            "sort_order": ini["order"],
            "dropped": 0,
        }
        # A measure set in place stays until the file's own measure changes, or the
        # file leaves the initiative unable to hold one.
        fields = {f"measure_{k}": measure[k] for k in ("name", "unit", "start", "target", "source")}
        file_measure = json.dumps(fields, sort_keys=True)
        starts, ends = ini["starts_on"], ini["ends_on"]
        holds = ini["key"] not in parents and bool(starts and ends and starts < ends)
        if old is None or not holds or old["file_measure_json"] != file_measure:
            values |= {**fields, "file_measure_json": file_measure}
        if old is None or old["file_owner"] != ini["owner"]:
            values["owner"] = values["file_owner"] = ini["owner"]
        if old is not None:
            values.pop("roadmap_id")
            if "owner" in values and old["owner"] != values["owner"]:
                _owner_change(db, old["id"], old["owner"], values["owner"], actor, now)
        ids[ini["key"]] = _upsert(
            db, "roadmap_initiatives", "rdn", old, values, counts["initiatives"]
        )
        stored = {
            row["measured_on"]: row
            for row in _rows(
                db,
                "roadmap_measure_values",
                ("id", "measured_on", "measured_value", "source", "origin"),
                "initiative_id = ?",
                [ids[ini["key"]]],
            )
        }
        for value in measure["values"]:
            row = stored.get(value["on"])
            values = {"measured_value": value["value"], "source": value["source"]}
            if row is None:
                values = {
                    "initiative_id": ids[ini["key"]],
                    "measured_on": value["on"],
                    **values,
                    "recorded_at": now,
                }
            elif row["origin"] != "file":
                if any(row[c] != v for c, v in values.items()):
                    counts["values"]["kept"] += 1
                continue
            _upsert(db, "roadmap_measure_values", "rdv", row, values, counts["values"])
        listed = {value["on"] for value in measure["values"]}
        for on, row in stored.items():
            if on in listed:
                continue
            if row["origin"] != "file":
                counts["values"]["kept"] += 1
                continue
            _delete(db, "roadmap_measure_values", "id", row["id"])
            counts["values"]["removed"] += 1
        _sync_links(
            db,
            "roadmap_map_links",
            "rdl",
            "owner_id",
            ids[ini["key"]],
            ("map_key", "job_ext_id"),
            {pair: {} for pair in ini["map_jobs"]},
            counts["links"],
        )

    # ── items ──
    cols = (
        "id",
        "item_key",
        "initiative_id",
        "item_kind",
        "title",
        "exit_sentence",
        "milestone_key",
        "owner",
        "file_owner",
        "plan_on",
        "due_on",
        "file_on",
        "proposed",
        "file_proposed",
        "shipped_at",
        "sort_order",
        "dropped",
    )
    have = {
        row["item_key"]: row
        for row in _rows(db, "roadmap_items", cols, "roadmap_id = ?", [roadmap_id])
    }
    for item in data["items"]:
        old = have.pop(item["key"], None)
        values = {
            "initiative_id": ids[item["initiative"]],
            "item_kind": item["kind"],
            "title": item["title"],
            "exit_sentence": item["exit"],
            "milestone_key": item["milestone"],
            "sort_order": item["order"],
            "dropped": 0,
        }
        if old is None:
            values |= {
                "roadmap_id": roadmap_id,
                "item_key": item["key"],
                "owner": item["owner"],
                "file_owner": item["owner"],
                "plan_on": item["date"],
                "due_on": item["date"],
                "file_on": item["date"],
                "proposed": item["proposed"],
                "file_proposed": item["proposed"],
            }
        else:
            if old["file_owner"] != item["owner"]:
                values["owner"] = values["file_owner"] = item["owner"]
                if old["owner"] != item["owner"]:
                    _owner_change(db, old["id"], old["owner"], item["owner"], actor, now)
            moved = old["file_on"] != item["date"]
            if moved:
                values["due_on"] = values["file_on"] = item["date"]
            # A date the app moved keeps its own "proposed" mark until the file moves.
            # The file's flag is noted only when this load can act on it.
            if moved or old["due_on"] == item["date"]:
                values["file_proposed"] = item["proposed"]
                if moved or _mark_changed(old, item["proposed"]):
                    values["proposed"] = item["proposed"]
            if moved and old["due_on"] != item["date"]:
                _date_move(db, old["id"], old["due_on"], item["date"], actor, now)
                report["moved_dates"].append(
                    {"item": item["key"], "from": old["due_on"], "to": item["date"]}
                )
        item["id"] = _upsert(db, "roadmap_items", "rdi", old, values, counts["items"])
        _sync_links(
            db,
            "roadmap_map_links",
            "rdl",
            "owner_id",
            item["id"],
            ("map_key", "job_ext_id"),
            {pair: {} for pair in item["map_jobs"]},
            counts["links"],
        )
        _sync_links(
            db,
            "roadmap_work_links",
            "rdw",
            "item_id",
            item["id"],
            ("work_id",),
            {(work,): {} for work in item["work"]},
            counts["links"],
            on_insert={"linked_at": now},
        )

    # ── rows the file no longer lists ──
    holding: set[str] = set()
    for key, row in have.items():
        kept = _has_history(db, row)
        # Another roadmap may be waiting for this item: say which of its items.
        if not (kept and row["dropped"]):
            for road, other in db.execute(
                "SELECT r.roadmap_key, i.item_key FROM roadmap_needs n "
                "JOIN roadmap_items i ON i.id = n.target_item_id "
                "JOIN roadmap_roadmaps r ON r.id = i.roadmap_id "
                "WHERE n.source_item_id = ? AND i.roadmap_id <> ? AND i.dropped = 0 "
                "ORDER BY 1, 2",
                [row["id"], roadmap_id],
            ):
                report["removed_needs"].append({"item": key, "needed_by": f"{road}/{other}"})
        if kept:
            report["kept_items"].append(key)
            if not row["dropped"]:
                _update(db, "roadmap_items", row["id"], {"dropped": 1})
                counts["items"]["changed"] += 1
            holding.add(row["initiative_id"])
            # The file can no longer name this item, so no later load could clear its note.
            if db.execute(
                "SELECT 1 FROM roadmap_conflict_notes WHERE item_id = ? AND origin = 'file'",
                [row["id"]],
            ):
                db.execute(
                    "DELETE FROM roadmap_conflict_notes WHERE item_id = ? AND origin = 'file'",
                    [row["id"]],
                )
                counts["conflicts"]["removed"] += 1
            continue
        _delete(db, "roadmap_needs", "source_item_id", row["id"])
        _delete(db, "roadmap_needs", "target_item_id", row["id"])
        _delete(db, "roadmap_map_links", "owner_id", row["id"])
        _delete(db, "roadmap_work_links", "item_id", row["id"])
        _delete(db, "roadmap_conflict_notes", "item_id", row["id"])
        _delete(db, "roadmap_items", "id", row["id"])
        counts["items"]["removed"] += 1

    gone = {
        row["id"]: row
        for row in _rows(
            db,
            "roadmap_initiatives",
            ("id", "initiative_key", "parent_id", "dropped"),
            "roadmap_id = ?",
            [roadmap_id],
        )
        if row["initiative_key"] not in ids
    }
    for row in list(gone.values()):
        if db.execute(
            "SELECT 1 FROM roadmap_owner_history WHERE subject_id = ? "
            "UNION ALL SELECT 1 FROM roadmap_events WHERE subject_id = ?",
            [row["id"], row["id"]],
        ) or any(
            db.execute(
                f"SELECT 1 FROM {table} WHERE {col} = ? AND origin <> 'file' LIMIT 1",  # noqa: S608
                [row["id"]],
            )
            for table, col in (
                ("roadmap_measure_values", "initiative_id"),
                ("roadmap_map_links", "owner_id"),
            )
        ):
            holding.add(row["id"])
    for row_id in list(holding):
        while row_id in gone:
            holding.add(row_id)
            row_id = gone[row_id]["parent_id"]
    for row_id, row in gone.items():
        if row_id in holding:
            report["kept_initiatives"].append(row["initiative_key"])
            if not row["dropped"]:
                _update(db, "roadmap_initiatives", row_id, {"dropped": 1})
                counts["initiatives"]["changed"] += 1
            continue
        _delete(db, "roadmap_measure_values", "initiative_id", row_id)
        _delete(db, "roadmap_map_links", "owner_id", row_id)
        _delete(db, "roadmap_initiatives", "id", row_id)
        counts["initiatives"]["removed"] += 1

    # ── milestones and conflict notes ──
    cols = (
        "id",
        "milestone_key",
        "name",
        "summary",
        "due_on",
        "file_on",
        "proposed",
        "file_proposed",
        "journey_json",
        "decision_question",
        "decision_owner",
        "decision_result",
        "decided_question",
        "decided_result",
        "sort_order",
        "dropped",
    )
    have = {
        row["milestone_key"]: row
        for row in _rows(db, "roadmap_milestones", cols, "roadmap_id = ?", [roadmap_id])
    }
    for ms in data["milestones"]:
        old = have.pop(ms["key"], None)
        values = {
            "name": ms["name"],
            "summary": ms["summary"],
            "journey_json": json.dumps(ms["journey"], sort_keys=True),
            "decision_question": ms["question"],
            "decision_owner": ms["decider"],
            "sort_order": ms["order"],
            "dropped": 0,
        }
        dated = {
            "due_on": ms["date"],
            "file_on": ms["date"],
            "proposed": ms["proposed"],
            "file_proposed": ms["proposed"],
        }
        # A stored result stays with the question it answered: it is set aside when
        # the question changes and comes back when the question does.
        if old and old["decision_question"] != ms["question"]:
            returns = old["decided_question"] == ms["question"]
            back = old["decided_result"] if returns else ""
            values["decision_result"] = back
            if old["decision_result"]:
                values["decided_question"] = old["decision_question"]
                values["decided_result"] = old["decision_result"]
            elif back:
                values["decided_question"] = values["decided_result"] = ""
        if old is None:
            values |= {"roadmap_id": roadmap_id, "milestone_key": ms["key"], **dated}
        elif old["file_on"] != ms["date"]:
            values |= dated
            if old["due_on"] != ms["date"]:
                _date_move(db, old["id"], old["due_on"], ms["date"], actor, now)
                report["moved_dates"].append(
                    {"milestone": ms["key"], "from": old["due_on"], "to": ms["date"]}
                )
        elif old["due_on"] == ms["date"]:
            values["file_proposed"] = ms["proposed"]
            if _mark_changed(old, ms["proposed"]):
                values["proposed"] = ms["proposed"]
        _upsert(db, "roadmap_milestones", "rdq", old, values, counts["milestones"])
    for key, row in have.items():
        if (
            row["decision_result"]
            or row["decided_result"]
            or db.execute(
                "SELECT 1 FROM roadmap_date_moves WHERE subject_id = ? "
                "UNION ALL SELECT 1 FROM roadmap_events WHERE subject_id = ?",
                [row["id"], row["id"]],
            )
        ):
            report["kept_milestones"].append(key)
            if not row["dropped"]:
                _update(db, "roadmap_milestones", row["id"], {"dropped": 1})
                counts["milestones"]["changed"] += 1
            continue
        _delete(db, "roadmap_milestones", "id", row["id"])
        counts["milestones"]["removed"] += 1

    by_key = {item["key"]: item["id"] for item in data["items"]}
    notes = {by_key[c["item"]]: c for c in data["conflicts"]}
    for item_id in by_key.values():
        noted = _rows(
            db,
            "roadmap_conflict_notes",
            ("id", "note", "until_on", "origin"),
            "item_id = ?",
            [item_id],
        )
        note = notes.get(item_id)
        if noted and noted[0]["origin"] != "file":
            if note is None or (note["text"], note["until"]) != (
                noted[0]["note"],
                noted[0]["until_on"],
            ):
                counts["conflicts"]["kept"] += 1
            continue
        if note is None:
            if noted:
                _delete(db, "roadmap_conflict_notes", "id", noted[0]["id"])
                counts["conflicts"]["removed"] += 1
            continue
        values = {"note": note["text"], "until_on": note["until"]}
        if not noted:
            values["item_id"] = item_id
        _upsert(
            db,
            "roadmap_conflict_notes",
            "rdc",
            noted[0] if noted else None,
            values,
            counts["conflicts"],
        )
    return report


def _load_needs(db: RegistryDB, data: dict, report: dict) -> None:
    """Needs, after every file's items exist. The same cycle rule as ``blocks``."""
    for item in data["items"]:
        want: dict[tuple, dict] = {}
        for need in item["needs"]:
            found = db.execute(
                "SELECT i.id FROM roadmap_items i JOIN roadmap_roadmaps r ON r.id = i.roadmap_id "
                "WHERE r.roadmap_key = ? AND i.item_key = ? AND i.dropped = 0",
                [need["roadmap"], need["item"]],
            )
            if not found:
                raise RegistryError(
                    f"item {item['key']!r} needs {need['roadmap']}/{need['item']}, "
                    "which is not loaded"
                )
            want[(found[0][0],)] = {"result": need["result"]}
        _sync_links(
            db,
            "roadmap_needs",
            "rdx",
            "target_item_id",
            item["id"],
            ("source_item_id",),
            want,
            report["counts"]["needs"],
        )


def _check_cycles(db: RegistryDB) -> None:
    edges: dict[str, list[str]] = {}
    for source, target in db.execute(
        "SELECT n.source_item_id, n.target_item_id FROM roadmap_needs n "
        "JOIN roadmap_items s ON s.id = n.source_item_id "
        "JOIN roadmap_items t ON t.id = n.target_item_id "
        "WHERE s.dropped = 0 AND t.dropped = 0"
    ):
        edges.setdefault(source, []).append(target)
    for source, targets in edges.items():
        for target in targets:
            if reaches(target, source, lambda node: edges.get(node, [])):
                title = db.execute("SELECT item_key FROM roadmap_items WHERE id = ?", [target])
                raise RegistryError(f"that dependency would make a needs cycle at {title[0][0]!r}")


def _unmatched(db: RegistryDB, data: dict) -> dict:
    """Links the file names whose other end is not in the registry yet."""
    tickets = sorted({work for item in data["items"] for work in item["work"]})
    missing_work = [
        t.upper()
        for t in tickets
        if not db.execute("SELECT 1 FROM registry_work WHERE id = ?", [t])
    ]
    jobs = sorted(
        {pair for row in (*data["initiatives"], *data["items"]) for pair in row["map_jobs"]}
    )
    missing_jobs = [
        f"{map_key}/{job}"
        for map_key, job in jobs
        if not db.execute(
            "SELECT 1 FROM map_nodes n JOIN map_maps m ON m.id = n.map_id "
            "WHERE m.map_key = ? AND n.node_kind = 'job' AND n.ext_id = ?",
            [map_key, job],
        )
    ]
    return {"work_not_found": missing_work, "map_jobs_not_found": missing_jobs}


def load(
    db: RegistryDB,
    payloads: list[Any],
    *,
    actor: str,
    dry_run: bool = True,
    now: Callable[[], float] | float | None = None,
) -> list[dict]:
    """Load the files in one transaction, or with ``dry_run`` report and write nothing."""
    files = [parse_file(p) for p in payloads]
    keys = [f["roadmap"]["key"] for f in files]
    if len(set(keys)) != len(keys):
        raise RegistryError("a roadmap key appears in more than one file")
    stamp = time.time() if now is None else now() if callable(now) else now
    reports: list[dict] = []
    try:
        # Held from the first statement, so two loads cannot each pass the cycle
        # check and together make a cycle. SQLite's write transaction does the same.
        with db.transaction_holding(
            "SELECT pg_advisory_xact_lock(?)", (LOCK_KEY,), seconds=LOCK_WAIT_SECONDS
        ):
            for data in files:
                reports.append(_load_structure(db, data, actor, stamp))
            for data, report in zip(files, reports, strict=True):
                _load_needs(db, data, report)
            _check_cycles(db)
            for data, report, payload in zip(files, reports, payloads, strict=True):
                report |= _unmatched(db, data)
                report["file_sha256"] = hashlib.sha256(
                    json.dumps(payload, sort_keys=True).encode()
                ).hexdigest()
                report["dry_run"] = dry_run
                _insert(
                    db,
                    "roadmap_imports",
                    {
                        "id": _new_id("rdm"),
                        "roadmap_id": report.pop("id"),
                        "actor": actor,
                        "file_sha256": report["file_sha256"],
                        "counts": json.dumps(report["counts"], sort_keys=True),
                        "created_at": stamp,
                    },
                )
            if dry_run:
                raise _Rollback
    except _Rollback:
        pass
    except RegistryError:
        raise
    except Exception as exc:
        if is_unique_violation(exc):
            raise RegistryError("another load of this roadmap is running; try again") from None
        raise
    return reports


# ── the command ──────────────────────────────────────────────────────


def read_files(paths: list[str]) -> list[dict]:
    """Read and validate every file. The error names the file, never its content."""
    out = []
    for raw in paths:
        name = Path(raw).name
        try:
            payload = json.loads(Path(raw).read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError):
            raise RegistryError(f"{name}: cannot read the file") from None
        except ValueError:
            raise RegistryError(f"{name}: not valid JSON") from None
        try:
            parse_file(payload)
        except RegistryError as exc:
            raise RegistryError(f"{name}: {exc}") from None
        out.append(payload)
    return out


def _open_unchanged() -> RegistryDB:
    """The registry as it is: a trial run creates no file and applies no migration."""
    url, path = default_location()
    refused = RegistryError("the Roadmap tables do not exist yet: start the server or load once")
    if url is None and not Path(path).exists():
        raise refused
    db = RegistryDB(url=url, path=path, migrate_schema=False)
    try:
        db.execute("SELECT leader FROM roadmap_roadmaps LIMIT 1")
    except Exception:
        db.close()
        raise refused from None
    return db


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m mira.registry.roadmap_import")
    parser.add_argument("files", nargs="+", metavar="FILE")
    parser.add_argument("--dry-run", action="store_true", help="report what a load would do")
    args = parser.parse_args(argv)
    try:
        payloads = read_files(args.files)  # refuse a bad file before touching the registry
        from mira.registry import get_registry
        from mira.registry.access import operator_context

        access = operator_context()
        if args.dry_run:
            db = _open_unchanged()
        else:
            registry = get_registry()
            assert registry is not None
            db = registry.db
        reports = load(db, payloads, actor=access.principal, dry_run=args.dry_run)
    except RegistryError as exc:
        sys.stdout.write(json.dumps({"refused": str(exc)}) + "\n")
        return 1
    sys.stdout.write(json.dumps({"roadmaps": reports}, sort_keys=True, default=str) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
