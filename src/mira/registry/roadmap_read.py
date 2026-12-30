"""Everything the Roadmap views read, built on one ``roadmap_state.Roadmap``.

States, counts and verdicts come from all stored facts, so every reader sees the
same numbers. What a reader may not see is only named less: ticket keys and
decision ids pass the corpus rules, and boxes and sessions are the ones the
Agents page already shows (the API passes them in as ``fleet``).

Snapshots keep one row per day and per ISO week. "What changed since" compares
today's facts with the last day snapshot at or before the asked day.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Callable
from contextlib import suppress
from datetime import date, datetime, timedelta
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from mira.registry import access as _access
from mira.registry import roadmap_inherit
from mira.registry import roadmap_signals as signals
from mira.registry import roadmap_state as rs
from mira.registry.access import AccessContext, current_policy
from mira.registry.db import RegistryDB
from mira.registry.model import NotFound, RegistryError
from mira.registry.repository_scope import disabled_repositories, record_visible
from mira.registry.service import _work_status_sql
from mira.registry.tables import work_key

logger = logging.getLogger(__name__)

HIDDEN = "[hidden]"
# Response fields that hold words a person or a file wrote. Ids and keys are not here.
_FREE_TEXT = frozenset(
    [
        "brands",
        "brands_used",
        "check",
        "detail",
        "exit",
        "fact",
        "goal",
        "initiative_name",
        "name",
        "proposes",
        "question",
        "result",
        "source",
        "summary",
        "text",
        "title",
        "used_by",
        "value_source",
    ]
)
_DECISION_ID = re.compile(r"\b(?:dec|reg)_[0-9a-f]{6,}\b")
_TICKET_KEY = re.compile(r"\b[A-Za-z][A-Za-z0-9]*-\d+\b")

FRIDAY = 4
LATER_ROWS = 8
# A person's section lists this many of their next items.
NEXT_ITEMS = 5
# Team counts items with no brief that are due within this many days.
BRIEF_LEAD_DAYS = 60
YEAR_AHEAD_DAYS = 150  # the timeline reaches at least this far past today
YEAR_TAIL_DAYS = 45  # and this far past the last milestone
SINCE = ("yesterday", "friday")
FILTERS = ("all", "needs", "behind", "below", "no_owner")
_IN_BATCH = 500
# When a ticket was made. An imported ticket with no source time has none: the
# day the mirror read it is not guessed to be it.
_CREATED_SQL = (
    "(CASE WHEN w.source_created_at > 0 THEN w.source_created_at "
    "WHEN w.source_system = '' THEN w.created_at ELSE 0 END)"
)


def _rows(db: RegistryDB, sql: str, ids: list, cols: tuple[str, ...]) -> list[dict]:
    """``sql`` holds ``{marks}`` for an IN list; long lists are read in batches."""
    out = []
    for start in range(0, len(ids), _IN_BATCH):
        batch = ids[start : start + _IN_BATCH]
        marks = ", ".join("?" for _ in batch)
        out += [
            dict(zip(cols, row, strict=True)) for row in db.execute(sql.format(marks=marks), batch)
        ]
    return out


def _by(rows: list[dict], key: str) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for row in rows:
        out.setdefault(row[key], []).append(row)
    return out


def _iso(value: str) -> date | None:
    return date.fromisoformat(value) if value else None


def _required(value: str) -> date:
    return date.fromisoformat(value)


class View:
    """A loaded roadmap: the state model and what the views show beside it.

    It runs many statements. Build and read it inside one
    ``db.transaction(snapshot=True)`` so a load cannot change the rows between them.
    """

    def __init__(
        self,
        db: RegistryDB,
        key: str,
        now: float,
        marked: Callable[[], dict[str, set[str]]] | None = None,
    ) -> None:
        """``marked`` gives ``marked_work``'s answer to a caller that loads several."""
        head = db.execute(
            "SELECT id, roadmap_key, name, starts_on, timezone, people_json, leader, brands_json "
            "FROM roadmap_roadmaps WHERE roadmap_key = ?",
            [key],
        )
        if not head:
            raise NotFound(f"no roadmap {key!r}")
        self.db, self.now = db, now
        self._marked = marked
        self.id, self.key, self.name, starts_on, zone, people, leader, brands = head[0]
        self.brands: list[str] = json.loads(brands or "[]")
        self.zone = ZoneInfo(zone)
        self.today = datetime.fromtimestamp(now, self.zone).date()
        self.people = {p["id"]: p["name"] for p in json.loads(people or "[]")}
        self.item_ids: dict[str, str] = {}  # item key -> row id
        self.links: dict[str, list[tuple[str, str]]] = {}  # row id -> (map key, job)
        self.work: dict[str, list[str]] = {}  # item key -> work ids, inherited ones too
        # item key -> inherited work id -> (its parent, when the link above it was made)
        self.inherited: dict[str, dict[str, tuple[str, float]]] = {}
        self.pulls: dict[str, list[dict]] = {}  # item key -> linked pull requests
        self.initiative_ids: dict[str, str] = {}
        self.levels: dict[str, tuple[int, int]] = {}  # item key -> (brands, uses)
        self.usage: dict[str, list[dict]] = {}  # item key -> weekly records
        self.item_brands: dict[str, list[str]] = {}  # item key -> its own roadmap's brands
        self.brand_lists = {self.id: self.brands}  # roadmap row id -> brands
        self.zones = {self.id: self.zone}  # roadmap row id -> its calendar
        self.item_zones: dict[str, ZoneInfo] = {}  # item key -> its own roadmap's calendar
        self.value_sources: dict[tuple[str, date], str] = {}  # (initiative, day)

        initiatives, names = self._initiatives([self.id])
        item_rows = self._item_rows("i.roadmap_id IN ({marks})", [self.id])

        def needs_where(column: str, ids: list[str]) -> list[dict]:
            return _rows(
                db,
                "SELECT source_item_id, target_item_id, result FROM roadmap_needs "
                f"WHERE {column} IN ({{marks}})",
                ids,
                ("source", "target", "result"),
            )

        own = [r["id"] for r in item_rows]
        need_rows = needs_where("target_item_id", own)
        # Needed items of other roadmaps, and what they need in turn.
        known = set(own)
        outside_rows: list[dict] = []
        pending = sorted({r["source"] for r in need_rows} - known)
        while pending:
            found = self._item_rows("i.id IN ({marks})", pending)
            outside_rows += found
            known |= set(pending)
            more = needs_where("target_item_id", [r["id"] for r in found])
            need_rows += more
            pending = sorted({r["source"] for r in more} - known)
        # Items of other roadmaps that need one of these.
        dependents = [r for r in needs_where("source_item_id", own) if r["target"] not in set(own)]
        need_rows += dependents
        waiting = sorted({r["target"] for r in dependents} - known)
        outside_rows += self._item_rows("i.id IN ({marks})", waiting)
        outside_ids = sorted({r["roadmap_id"] for r in outside_rows})
        outside_initiatives, outside_names = self._initiatives(outside_ids)
        names |= outside_names
        for row in _rows(
            db,
            "SELECT id, brands_json, timezone FROM roadmap_roadmaps WHERE id IN ({marks})",
            outside_ids,
            ("id", "brands", "zone"),
        ):
            self.brand_lists[row["id"]] = json.loads(row["brands"] or "[]")
            # Another roadmap's bad zone must not break this one.
            with suppress(ValueError, ZoneInfoNotFoundError):
                self.zones[row["id"]] = ZoneInfo(row["zone"])

        items = self._items(item_rows, names, outside=False)
        outside = self._items(outside_rows, names, outside=True)
        keys = {row_id: key for key, row_id in self.item_ids.items()}
        milestones = [
            rs.Milestone(
                key=m["key"],
                name=m["name"],
                due_on=_iso(m["due"]),
                proposed=bool(m["proposed"]),
                summary=m["summary"],
                decision_question=m["question"],
                decision_owner=m["decider"],
                decision_result=m["result"],
                journey=json.loads(m["journey"]),
                order=m["order"],
            )
            for m in _rows(
                db,
                "SELECT milestone_key, name, summary, due_on, proposed, journey_json, "
                "decision_question, decision_owner, decision_result, sort_order "
                "FROM roadmap_milestones WHERE dropped = 0 AND roadmap_id IN ({marks})",
                [self.id],
                (
                    "key",
                    "name",
                    "summary",
                    "due",
                    "proposed",
                    "journey",
                    "question",
                    "decider",
                    "result",
                    "order",
                ),
            )
        ]
        notes = [
            rs.ConflictNote(keys[n["item"]], n["note"], _iso(n["until"]))
            for n in _rows(
                db,
                "SELECT item_id, note, until_on FROM roadmap_conflict_notes "
                "WHERE item_id IN ({marks})",
                [r["id"] for r in item_rows],
                ("item", "note", "until"),
            )
        ]
        self.rm = rs.Roadmap(
            today=self.today,
            starts_on=_iso(starts_on),
            initiatives=initiatives,
            items=items,
            outside=outside,
            outside_initiatives=outside_initiatives,
            milestones=milestones,
            needs=[
                rs.Need(keys[source], keys[target], n["result"])
                # One need can be read from both its ends; a dropped item has no key.
                for (source, target), n in {
                    (n["source"], n["target"]): n for n in need_rows
                }.items()
                if source in keys and target in keys
            ],
            conflict_notes=notes,
            leader=leader,
        )
        self.starts_on = self.rm.starts_on

    # ── loading ───────────────────────────────────────────────────────

    def _on(self, stamp: float) -> date:
        return datetime.fromtimestamp(stamp, self.zone).date()

    def _day(self, stamp: float) -> date | None:
        return self._on(stamp) if stamp else None

    def _proofs(self, key: str, rows: list[dict]) -> list[rs.Proof]:
        """One-day records as stored, and one proof for each week that reached the level."""
        zone = self.item_zones.get(key, self.zone)

        def on(stamp: float) -> date:
            return datetime.fromtimestamp(stamp, zone).date()

        out = [
            rs.Proof(on(p["at"]), bool(p["met"]), p["by"], p["source"])
            for p in rows
            if p["at"] and not p["week"]
        ]
        self.usage[key] = [p for p in rows if p["week"]]
        brands, uses = self.levels.get(key, (0, 0))
        if not (brands and uses):
            return out
        for week, found in self.weeks(key).items():
            passed = [p for p in found.values() if p["uses"] >= uses]
            if len(passed) >= brands:
                arrived = max(on(p["at"]) for p in passed)
                sources = ", ".join(sorted({p["source"] for p in passed}))
                day = min(week + timedelta(days=6), arrived)
                out.append(rs.Proof(day, True, f"{len(passed)} brands", sources))
        return out

    def weeks(self, key: str) -> dict[date, dict[str, dict]]:
        """Each week's highest record of each brand, brands of the item's roadmap only."""
        listed = {b.casefold() for b in self.item_brands.get(key, [])}
        out: dict[date, dict[str, dict]] = {}
        for p in self.usage.get(key, []):
            brand = p["by"].casefold()
            if listed and brand not in listed:
                continue
            found = out.setdefault(_required(p["week"]), {})
            if brand not in found or (p["uses"], -p["at"]) > (
                found[brand]["uses"],
                -found[brand]["at"],
            ):
                found[brand] = p
        return out

    def _map_links(self, db: RegistryDB, owner_ids: list[str]) -> None:
        """The Map jobs of initiatives or items, by row id."""
        for link in _rows(
            db,
            "SELECT owner_id, map_key, job_ext_id FROM roadmap_map_links "
            "WHERE owner_id IN ({marks}) ORDER BY map_key, job_ext_id",
            owner_ids,
            ("id", "map", "job"),
        ):
            self.links.setdefault(link["id"], []).append((link["map"], link["job"]))

    def _initiatives(self, roadmap_ids: list[str]) -> tuple[list[rs.Initiative], dict[str, str]]:
        """Initiatives of these roadmaps and each row id's key in this view."""
        rows = _rows(
            self.db,
            "SELECT i.id, i.roadmap_id, r.roadmap_key, i.parent_id, i.initiative_key, i.name, "
            "i.goal, i.owner, i.starts_on, i.ends_on, i.measure_name, i.measure_unit, "
            "i.measure_start, i.measure_target, i.measure_source, i.sort_order "
            "FROM roadmap_initiatives i JOIN roadmap_roadmaps r ON r.id = i.roadmap_id "
            "WHERE i.dropped = 0 AND i.roadmap_id IN ({marks})",
            roadmap_ids,
            (
                "id",
                "roadmap",
                "road_key",
                "parent",
                "key",
                "name",
                "goal",
                "owner",
                "starts",
                "ends",
                "m_name",
                "m_unit",
                "m_start",
                "m_target",
                "m_source",
                "order",
            ),
        )
        names = {
            r["id"]: r["key"] if r["roadmap"] == self.id else f"{r['road_key']}/{r['key']}"
            for r in rows
        }
        values = _by(
            _rows(
                self.db,
                "SELECT initiative_id, measured_on, measured_value, source "
                "FROM roadmap_measure_values "
                "WHERE initiative_id IN ({marks})",
                [r["id"] for r in rows],
                ("id", "on", "value", "source"),
            ),
            "id",
        )
        self._map_links(self.db, [r["id"] for r in rows])
        out = []
        for r in rows:
            measure = None
            if r["m_name"]:
                measure = rs.Measure(
                    name=r["m_name"],
                    unit=r["m_unit"],
                    start=r["m_start"],
                    target=r["m_target"],
                    source=r["m_source"],
                    values=tuple((_required(v["on"]), v["value"]) for v in values.get(r["id"], [])),
                )
            if r["roadmap"] == self.id:
                self.initiative_ids[r["key"]] = r["id"]
                for v in values.get(r["id"], []):
                    self.value_sources[r["key"], _required(v["on"])] = v["source"]
            out.append(
                rs.Initiative(
                    key=names[r["id"]],
                    name=r["name"],
                    goal=r["goal"],
                    parent=names.get(r["parent"], ""),
                    owner=r["owner"],
                    starts_on=_iso(r["starts"]),
                    ends_on=_iso(r["ends"]),
                    measure=measure,
                    order=r["order"],
                )
            )
        return out, names

    def _item_rows(self, where: str, ids: list[str]) -> list[dict]:
        cols = (
            "id",
            "roadmap_id",
            "road_key",
            "initiative",
            "key",
            "kind",
            "title",
            "exit",
            "milestone",
            "owner",
            "plan",
            "due",
            "proposed",
            "shipped",
            "order",
        )
        return _rows(
            self.db,
            "SELECT i.id, i.roadmap_id, r.roadmap_key, i.initiative_id, i.item_key, i.item_kind, "
            "i.title, i.exit_sentence, i.milestone_key, i.owner, i.plan_on, i.due_on, "
            "i.proposed, i.shipped_at, i.sort_order FROM roadmap_items i "
            f"JOIN roadmap_roadmaps r ON r.id = i.roadmap_id WHERE i.dropped = 0 AND {where}",
            ids,
            cols,
        )

    def _items(self, rows: list[dict], names: dict[str, str], *, outside: bool) -> list[rs.Item]:
        if not rows:
            return []  # Nothing to link, so nothing to scan ticket bodies for.
        db, ids = self.db, [r["id"] for r in rows]

        def child(table: str, cols: str, names_: tuple[str, ...], col: str = "item_id"):
            sql = f"SELECT {col}, {cols} FROM {table} WHERE {col} IN ({{marks}})"
            return _by(_rows(db, sql, ids, ("id", *names_)), "id")

        brief_cols = (
            "status",
            "result",
            "journey",
            "proof_check",
            "proof_level",
            "outcome_check",
            "builds_on",
            "lives_at",
            "look",
            "proposes",
            "drafted_at",
            "approved_by",
            "approved_at",
            "note",
            "system_approved_by",
            "system_approved_at",
            "proof_brands",
            "proof_uses",
        )
        briefs = child("roadmap_briefs", ", ".join(brief_cols), brief_cols)
        proofs = child(
            "roadmap_proofs",
            "seen_at, used_by, met, source, week_on, uses",
            ("at", "by", "met", "source", "week", "uses"),
        )
        tests = child(
            "roadmap_user_tests",
            "tester, result, note, tested_at, recorded_by",
            ("tester", "result", "note", "at", "by"),
        )
        parts = child("roadmap_packet_parts", "part, content_json", ("part", "content"))
        moves = child(
            "roadmap_date_moves",
            "from_on, to_on, moved_at",
            ("from", "to", "at"),
            col="subject_id",
        )
        self._map_links(db, ids)
        work = child("roadmap_work_links", "work_id, linked_at", ("work", "linked_at"))
        names_of = {r["id"]: f"{r['road_key']}/{r['key']}" for r in rows}
        marked = self._marked() if self._marked else roadmap_inherit.marked_work(db)
        own = signals.own_works(db, names_of, marked)
        inherited = roadmap_inherit.inherited(db, own, marked)
        linked = signals.links(
            db, names_of, self.now, {i: own[i] | inherited[i].keys() for i in ids}
        )
        out = []
        for r in rows:
            row_id = r["id"]
            key = f"{r['road_key']}/{r['key']}" if outside else r["key"]
            self.item_ids[key] = row_id
            found = linked[row_id]
            self.item_brands[key] = self.brand_lists.get(r["roadmap_id"], [])
            self.item_zones[key] = self.zones.get(r["roadmap_id"], self.zone)
            linked_at = {w["work"]: w["linked_at"] for w in work.get(row_id, [])}
            self.work[key] = sorted(own[row_id] | inherited[row_id].keys())
            self.inherited[key] = {
                child_id: (parent, linked_at.get(root, 0))
                for child_id, (parent, root) in inherited[row_id].items()
            }
            self.pulls[key] = found.pulls
            brief = rs.Brief()
            if row_id in briefs:
                b = briefs[row_id][0]
                self.levels[key] = (b.pop("proof_brands"), b.pop("proof_uses"))
                brief = rs.Brief(
                    drafted_on=self._day(b.pop("drafted_at")),
                    approved_on=self._day(b.pop("approved_at"))
                    if b["status"] == "approved"
                    else None,
                    system_approved_on=self._day(b.pop("system_approved_at")),
                    **{k: v for k, v in b.items() if k not in ("id", "drafted_at", "approved_at")},
                )
            content = {p["part"]: json.loads(p["content"]) for p in parts.get(row_id, [])}
            talks = [
                rs.Conversation(
                    role=c.get("role", ""),
                    topic=c.get("topic", ""),
                    who=c.get("who", ""),
                    answer=c.get("answer", ""),
                    planned_on=_iso(c.get("planned_on", "")),
                    held_on=_iso(c.get("held_on", "")),
                )
                for c in content.get(1, {}).get("conversations", [])
            ]
            out.append(
                rs.Item(
                    key=key,
                    title=r["title"],
                    initiative=names[r["initiative"]],
                    kind=r["kind"],
                    owner=r["owner"],
                    plan_on=_required(r["plan"]),
                    due_on=_required(r["due"]),
                    proposed=bool(r["proposed"]),
                    exit_sentence=r["exit"],
                    milestone=r["milestone"],
                    shipped_on=self._day(r["shipped"]),
                    in_flight=rs.in_flight(found.ticket_flying, found.session, found.facts()),
                    linked=found.ticket_linked or bool(found.pulls),
                    ticket_open=found.ticket_open,
                    brief=brief,
                    conversations=talks,
                    requirements=content.get(2, {}),
                    setup=content.get(5, {}),
                    test_plan=content.get(7, {}),
                    proofs=self._proofs(key, proofs.get(row_id, [])),
                    proof_today=datetime.fromtimestamp(self.now, self.item_zones[key]).date(),
                    tests=sorted(
                        (
                            rs.UserTest(
                                self._on(t["at"]),
                                t["result"] == "pass",
                                t["tester"],
                                t["note"],
                                t["at"],
                                t["by"],
                            )
                            for t in tests.get(row_id, [])
                            if t["at"]
                        ),
                        key=rs.test_order,
                    ),
                    moves=[
                        (self._on(m["at"]), _required(m["from"]), _required(m["to"]))
                        for m in sorted(moves.get(row_id, []), key=lambda m: m["at"])
                    ],
                    order=r["order"],
                )
            )
        return out

    # ── shared shapes ─────────────────────────────────────────────────

    def person(self, pid: str) -> dict | None:
        return {"id": pid, "name": self.people.get(pid, pid)} if pid else None

    def is_person(self, a: str, b: str) -> bool:
        return bool(a) and a.casefold() == b.casefold()

    def item(self, key: str) -> dict:
        """The one row shape of a checkpoint or deliverable."""
        rm = self.rm
        item, z = rm.all_items[key], rm.state(key)
        owner = rm.owner_of(key)
        ini = rm.measures.get(item.initiative)
        parts = rm.parts(key)
        return {
            "key": key,
            "kind": item.kind,
            "title": item.title,
            "exit": item.exit_sentence,
            "initiative": {
                "key": item.initiative,
                "name": ini.name if ini else "",
                "parent": ini.parent if ini else "",
            },
            "milestone": item.milestone or None,
            "owner": self.person(owner),
            "date": item.due_on,
            "plan_date": item.plan_on,
            "proposed": item.proposed,
            "state": z.state,
            "word": z.word,
            "late_days": z.late_days,
            "unused_days": z.unused_days,
            "stale": z.stale,
            "brief": z.brief,
            "user_test": z.test,
            "last_proof": z.last_seen,
            "shipped_on": item.shipped_on if z.shipped else None,
            "parts_ready": sum(1 for p in parts[:5] if p == rs.READY),
            "next": rm.next_action(key),
        }

    def due(self, keys: list[str]) -> list[str]:
        return [k for k in keys if self.rm.all_items[k].due_on <= self.today]

    def step_counts(self, keys: list[str]) -> dict:
        states = [self.rm.state(k) for k in keys]
        due = self.due(keys)
        return {
            "total": len(keys),
            "due": len(due),
            "due_in_use": sum(1 for k in due if self.rm.state(k).live),
            "late": sum(1 for z in states if z.late_days),
            "states": {s: sum(1 for z in states if z.state == s) for s in rs.STATES},
        }

    def measure(self, key: str) -> dict | None:
        found = self.rm.measure(key)
        if found is not None:
            found["value_source"] = self.value_sources.get((key, found["value_on"]), "")
        return found

    def initiative(self, key: str, needs: list[dict], changes: dict, fleet: dict | None) -> dict:
        """The one row shape of an initiative, leaf or parent."""
        rm = self.rm
        ini = rm.initiatives[key]
        parent = bool(rm.children.get(key))
        keys = rm.counted(key)
        nxt = rm.next_checkpoint(keys)
        subtree = {key, *rm._descendants(key)}
        mine = set(rm.items_of(key))
        spans = [rm.initiatives[k] for k in subtree]
        return {
            "key": key,
            "name": ini.name,
            "goal": ini.goal,
            "parent": ini.parent or None,
            "owner": self.person(ini.owner),
            "track": rm.track(key).as_dict(),
            "target": rm.target(key).as_dict(),
            # Worst first, for sorting.
            "track_rank": rm.track(key).rank,
            "target_rank": rm.target(key).rank,
            "starts_on": min((i.starts_on for i in spans if i.starts_on), default=None),
            "ends_on": max((i.ends_on for i in spans if i.ends_on), default=None),
            "measure": None if parent else self.measure(key),
            "counts": self.step_counts(keys),
            "steps": [] if parent else [self._step(k) for k in keys],
            "next": None if nxt is None else self.item(nxt),
            "changes": [r for r in changes.get("rows", []) if r.get("initiative") in subtree],
            "needs_you": sum(1 for n in needs if n.get("initiative") in subtree),
            "agents_working": len(
                [s for s in (fleet or {}).get("sessions", []) if self.session_items(s) & mine]
            ),
        }

    def _step(self, key: str) -> dict:
        z = self.rm.state(key)
        return {"key": key, "state": z.state, "word": z.word, "date": self.rm.items[key].due_on}

    def session_items(self, session: dict) -> set[str]:
        """This roadmap's items a live session works on, by its ticket or the item it names."""
        if "items" in session:  # Matched before the ticket was hidden.
            return set(session["items"])
        ticket = str(session.get("ticket") or "").strip().lower()
        road, _, item = str(session.get("roadmap_item") or "").partition("/")
        found = {item} if road == self.key and item in self.rm.items else set()
        if ticket:
            found |= {k for k, works in self.work.items() if ticket in works and k in self.rm.items}
        return found

    # ── what this reader may see ──────────────────────────────────────

    def _visible_ids(self, table: str, alias: str, ids: set[str], access: AccessContext) -> set:
        pred, params = _access.visible_sql(access, alias)
        found: set[str] = set()
        ordered = sorted(ids)
        for start in range(0, len(ordered), _IN_BATCH):
            batch = ordered[start : start + _IN_BATCH]
            marks = ", ".join("?" for _ in batch)
            found |= {
                r[0]
                for r in self.db.execute(
                    f"SELECT {alias}.id FROM {table} {alias} "  # noqa: S608
                    f"WHERE {alias}.id IN ({marks}) AND {pred}",
                    [*batch, *params],
                )
            }
        return found

    def readable(self, value: Any, access: AccessContext) -> Any:
        """``value`` with every ticket key and decision id the reader may not read hidden.

        A decision id, or a text that is only a ticket key, shows only when the
        reader can read that record. A ticket key inside longer text is hidden
        when the record exists and the reader cannot read it.
        """
        texts: list[str] = []

        def walk(v: Any, change) -> Any:
            if isinstance(v, str):
                return change(v)
            if isinstance(v, dict):
                return {walk(k, change): walk(x, change) for k, x in v.items()}
            if isinstance(v, list):
                return [walk(x, change) for x in v]
            return v

        def collect(text: str) -> str:
            texts.append(text)
            return text

        walk(value, collect)
        clean = self._cleaner(texts, access)
        return value if clean is None else walk(value, clean)

    def readable_text(self, value: Any, access: AccessContext) -> Any:
        """A response with ``readable`` applied to its free-text fields only."""
        texts: list[str] = []

        def walk(v: Any, change, free: bool = False) -> Any:
            if isinstance(v, str):
                return change(v) if free else v
            if isinstance(v, dict):
                return {k: walk(x, change, k in _FREE_TEXT) for k, x in v.items()}
            if isinstance(v, list):
                return [walk(x, change, free) for x in v]
            return v

        def collect(text: str) -> str:
            texts.append(text)
            return text

        walk(value, collect)
        # A name like "box-1" is only a key in shape, so an unknown one stays.
        clean = self._cleaner(texts, access, known_only=True)
        return value if clean is None else walk(value, clean)

    def _cleaner(
        self, texts: list[str], access: AccessContext, *, known_only: bool = False
    ) -> Callable[[str], str] | None:
        """What ``readable`` does to each of ``texts``; ``None`` when nothing to hide."""
        tickets = {m.lower() for t in texts for m in _TICKET_KEY.findall(t)}
        decisions = {m for t in texts for m in _DECISION_ID.findall(t)}
        if not tickets and not decisions:
            return None
        marks = sorted(tickets)
        known = {
            r["id"]
            for r in _rows(
                self.db, "SELECT id FROM registry_work WHERE id IN ({marks})", marks, ("id",)
            )
        }
        open_tickets = self._visible_ids("registry_work", "w", tickets, access)
        open_decisions = self._visible_ids("registry_decisions", "d", decisions, access)

        def clean(text: str) -> str:
            alone = work_key(text)
            if alone and alone not in open_tickets and (alone in known or not known_only):
                return HIDDEN
            text = _DECISION_ID.sub(lambda m: m[0] if m[0] in open_decisions else HIDDEN, text)
            return _TICKET_KEY.sub(
                lambda m: HIDDEN if m[0].lower() in known - open_tickets else m[0], text
            )

        return clean

    def readable_fleet(self, fleet: dict, access: AccessContext) -> dict:
        """The fleet with no ticket, PR or task of a ticket the reader may not read."""
        sessions = fleet.get("sessions", [])
        keys = {
            work_key(str(s.get(name) or "")) for s in sessions for name in ("ticket", "pr", "task")
        } - {""}
        known = {
            r["id"]
            for r in _rows(
                self.db, "SELECT id FROM registry_work WHERE id IN ({marks})", sorted(keys), ("id",)
            )
        }
        hidden = known - self._visible_ids("registry_work", "w", keys, access)
        out = []
        for session in sessions:
            row = {**session, "items": sorted(self.session_items(session))}
            if work_key(str(session.get("ticket") or "")) in hidden:
                row |= {"ticket": "", "pr": "", "task": ""}
            else:
                # A task or PR text can name another ticket.
                for name in ("pr", "task"):
                    text = row.get(name)
                    if not isinstance(text, str) or not text:
                        continue
                    if not work_key(text):
                        row[name] = self.readable(text, access)
                    elif work_key(text) in hidden:
                        row[name] = ""
            out.append(row)
        return {**fleet, "sessions": out}

    def rows(self, needs: list[dict]) -> list[dict]:
        items = self.rm.items
        return [
            {
                **r,
                "owner": self.person(r.get("owner", "")),
                "item_kind": items[r["item"]].kind if r.get("item") in items else None,
            }
            for r in needs
        ]


# ── snapshots and changes ────────────────────────────────────────────


def snapshot_data(view: View) -> dict:
    rm = view.rm
    items = {}
    for key, item in rm.items.items():
        z = rm.state(key)
        items[key] = {
            "state": z.state,
            "late": bool(z.late_days),
            "stale": z.stale,
            "brief": z.brief,
            "test": z.test,
            "date": item.due_on.isoformat(),
            "talks": sum(1 for c in item.conversations if c.held_on and c.held_on <= view.today),
        }
    initiatives = {}
    for key, ini in rm.initiatives.items():
        track, target = rm.track(key), rm.target(key)
        initiatives[key] = {
            "owner": ini.owner,
            "track": track.as_dict(),
            "target": target.as_dict(),
            "counts": view.step_counts(rm.counted(key)),
        }
    return {"items": items, "initiatives": initiatives}


def write_snapshots(db: RegistryDB, now: float) -> int:
    """Today's and this week's row of every roadmap. A later run the same day replaces them.

    A roadmap that cannot be read or written is logged and skipped.
    """
    written = 0
    for (key,) in db.execute("SELECT roadmap_key FROM roadmap_roadmaps"):
        try:
            _write_snapshot(db, key, now)
        except Exception as exc:  # One bad roadmap must not cost the others theirs.
            # The type only: a message could quote the roadmap's own words.
            logger.warning("Roadmap snapshot failed: %s", type(exc).__name__)
            continue
        written += 1
    return written


def _write_snapshot(db: RegistryDB, key: str, now: float) -> None:
    with db.reader() as reader, reader.transaction(snapshot=True):
        view = View(reader, key, now)
        data = json.dumps(snapshot_data(view), sort_keys=True)
    monday = view.today - timedelta(days=view.today.weekday())
    with db.transaction():
        for period, as_of in (("day", view.today), ("week", monday)):
            db.execute(
                "INSERT INTO roadmap_snapshots "
                "(id, roadmap_id, period, as_of, data_json, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (roadmap_id, period, as_of) "
                "DO UPDATE SET data_json = excluded.data_json, "
                "updated_at = excluded.updated_at",
                [f"rds_{uuid4().hex[:12]}", view.id, period, as_of.isoformat(), data, now],
            )


def baseline_day(today: date, since: str) -> date:
    if since == "friday":
        return today - timedelta(days=(today.weekday() - FRIDAY - 1) % 7 + 1)
    return today - timedelta(days=1)


def changes(view: View, since: str = "friday") -> dict:
    """What changed since the last snapshot on or before the asked day."""
    day = baseline_day(view.today, since)
    found = view.db.execute(
        "SELECT as_of, data_json FROM roadmap_snapshots WHERE roadmap_id = ? AND period = 'day' "
        "AND as_of <= ? ORDER BY as_of DESC LIMIT 1",
        [view.id, day.isoformat()],
    )
    if not found:
        return {"since": day, "available": False, "from": None, "rows": []}
    old, now = json.loads(found[0][1]), snapshot_data(view)
    rm, out = view.rm, []

    def row(kind: str, order: int, key: str, detail: str = "") -> None:
        item = rm.items[key]
        ini = rm.initiatives.get(item.initiative)
        z = rm.state(key)
        out.append(
            (
                order,
                {
                    "state": z.state,
                    "word": z.word,
                    "initiative_name": ini.name if ini else "",
                    "type": kind,
                    "title": item.title,
                    "detail": detail,
                    "item": key,
                    "item_kind": item.kind,
                    "initiative": item.initiative,
                    "owner": view.person(rm.owner_of(key)),
                },
            )
        )

    level = rs.LEVEL
    for key, b in now["items"].items():
        a = old["items"].get(key)
        if a is None:
            continue
        if level[b["state"]] >= level[rs.IN_USE] > level[a["state"]]:
            row("In use", 0, key)
        elif b["state"] == rs.SHIPPED and level[a["state"]] < level[rs.SHIPPED]:
            row("Shipped", 1, key)
        elif b["stale"] and not a["stale"]:
            row("Stale proof", 2, key)
        if b["late"] and not a["late"]:
            row("Late", 3, key)
        if b["state"] == rs.BUILDING and level[a["state"]] < level[rs.BUILDING]:
            row("Building", 6, key)
        elif b["brief"] == "approved" != a["brief"] and level[b["state"]] < level[rs.SHIPPED]:
            row("Briefed", 7, key)
        if b["test"] == "pass" != a["test"] and b["state"] == rs.SHIPPED:
            row("User test passed", 4, key)
        if b["talks"] > a["talks"] and level[b["state"]] < level[rs.BUILDING]:
            row("Conversation held", 5, key)
        if b["date"] != a["date"]:
            old_day = rm.day(date.fromisoformat(a["date"]))
            row("Date moved", 4, key, f"{old_day} to {rm.date_text(rm.items[key])}")
    for key, b in now["initiatives"].items():
        a = old["initiatives"].get(key)
        if a is None:
            continue
        name = rm.initiatives[key].name
        base = {"title": name, "initiative": key, "owner": view.person(b["owner"])}
        if b["owner"] != a["owner"]:
            before = view.people.get(a["owner"], a["owner"]) or "No one"
            after = view.people.get(b["owner"], b["owner"]) or "No one"
            out.append((5, {"type": "New owner", "detail": f"{before} to {after}", **base}))
        if b["target"]["word"] == "Target met" != a["target"]["word"]:
            out.append((-1, {"type": "Target met", "detail": b["target"]["fact"], **base}))
    return {
        "since": day,
        "available": True,
        "from": date.fromisoformat(found[0][0]),
        "rows": [r for _, r in sorted(out, key=lambda p: p[0])],
    }


# ── the views ────────────────────────────────────────────────────────


def list_roadmaps(db: RegistryDB, now: float, access: AccessContext) -> list[dict]:
    out = []
    for (key,) in db.execute("SELECT roadmap_key FROM roadmap_roadmaps ORDER BY name, roadmap_key"):
        view = View(db, key, now)
        row = {
            "key": key,
            "name": view.name,
            "starts_on": view.starts_on,
            "initiatives": len(view.rm.initiatives),
            "items": len(view.rm.items),
            "needs_you": len(view.rm.needs_you()),
        }
        out.append(view.readable_text(row, access))
    return out


def _head(view: View) -> dict:
    return {
        "roadmap": {"key": view.key, "name": view.name, "starts_on": view.starts_on},
        "as_of": view.today,
        "started": view.rm.started,
        "people": [{"id": k, "name": v} for k, v in view.people.items()],
    }


def _timeline(view: View) -> list[dict]:
    return [milestone_summary(view, m.key) for m in view.rm.milestones]


def milestone_summary(view: View, key: str) -> dict:
    found = view.rm.milestone(key)
    ms = found["milestone"]
    briefs = sum(1 for k in found["items"] if view.rm.state(k).brief == "approved")
    return {
        "key": ms.key,
        "name": ms.name,
        "summary": ms.summary,
        "date": ms.due_on,
        "proposed": ms.proposed,
        "days_left": (ms.due_on - view.today).days if ms.due_on else None,
        "deliverables": len(found["items"]),
        "in_use": found["in_use"],
        "briefs_approved": briefs,
        "steps": [view._step(k) for k in found["items"]],
        "late": found["late"],
        "forecast": found["forecast"],
        "track": found["track"].as_dict(),
        "target": found["target"].as_dict(),
        "decision": None
        if not ms.decision_question
        else {
            "question": ms.decision_question,
            "owner": view.person(ms.decision_owner),
            "result": ms.decision_result or None,
        },
    }


def today(view: View, person: str, since: str) -> dict:
    """The daily page: what needs attention, what changed and what is due next."""
    rm = view.rm
    changed = changes(view, since)
    if person:
        changed["rows"] = [
            r
            for r in changed["rows"]
            if view.is_person((r.get("owner") or {}).get("id", ""), person)
        ]
    coming = rm.coming(person)
    horizon = view.today + timedelta(days=rs.WEEK_DAYS)

    def mine(key: str) -> bool:
        return not person or view.is_person(rm.owner_of(key), person)

    later = sorted(
        (
            o
            for o in rm.items.values()
            if o.due_on > horizon and not rm.state(o.key).shipped and mine(o.key)
        ),
        key=lambda o: (o.due_on, o.order, o.key),
    )
    milestones_soon = [
        milestone_summary(view, m.key)
        for m in rm.milestones
        if m.due_on
        and view.today <= m.due_on <= horizon
        and (not person or any(mine(k) for k in rm.deliverables(m.key)))
    ]
    return {
        **_head(view),
        "person": view.person(person),
        "needs_you": view.rows(rm.needs_you(person)),
        "changes": changed,
        "next_7_days": [view.item(k) for k in coming],
        "next_7_days_milestones": milestones_soon,
        "later": [view.item(o.key) for o in later[:LATER_ROWS]],
    }


def _month_end(day: date) -> date:
    return (day.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)


# In-use count of a day snapshot, by (snapshot id, updated_at): a rewritten row is a new key.
_USED: dict[tuple[str, float], int] = {}
_USED_KEPT = 20_000


def _used_before_today(view: View) -> dict[date, int]:
    """How many items were in use on each earlier day. A snapshot is parsed once per process."""
    rows = list(
        view.db.execute(
            "SELECT id, as_of, updated_at FROM roadmap_snapshots "
            "WHERE roadmap_id = ? AND period = 'day' AND as_of < ? ORDER BY as_of",
            [view.id, view.today.isoformat()],
        )
    )
    if len(_USED) > _USED_KEPT:
        _USED.clear()
    # Answer from a local copy: another request may clear the shared cache at any point.
    counts: dict[str, int] = {}
    new = []
    for row_id, _, updated in rows:
        cached = _USED.get((row_id, updated))
        if cached is None:
            new.append(row_id)
        else:
            counts[row_id] = cached
    for start in range(0, len(new), 500):
        part = new[start : start + 500]
        for row_id, updated, data in view.db.execute(
            "SELECT id, updated_at, data_json FROM roadmap_snapshots "
            f"WHERE id IN ({', '.join('?' for _ in part)})",
            part,
        ):
            counts[row_id] = _USED[(row_id, updated)] = sum(
                1
                for i in json.loads(data)["items"].values()
                if rs.LEVEL[i["state"]] >= rs.LEVEL[rs.IN_USE]
            )
    return {
        date.fromisoformat(as_of): counts[row_id] for row_id, as_of, _ in rows if row_id in counts
    }


def year(view: View) -> dict:
    """The rolling timeline. History comes from the daily snapshots, the plan from dates."""
    rm = view.rm
    used = _used_before_today(view)
    used[view.today] = sum(1 for k in rm.items if rm.state(k).live)
    dates = [o.due_on for o in rm.items.values()]
    ends = [m.due_on for m in rm.milestones if m.due_on]
    first = min([view.today, *([view.starts_on] if view.starts_on else []), *used]).replace(day=1)
    last = _month_end(
        max(
            view.today + timedelta(days=YEAR_AHEAD_DAYS),
            max(ends, default=view.today) + timedelta(days=YEAR_TAIL_DAYS),
        )
    )
    months = []
    start = first
    while start <= last:
        end = _month_end(start)
        seen = [n for on, n in used.items() if start <= on <= end]
        months.append(
            {
                "from": start,
                "to": end,
                "due": sum(1 for d in dates if start <= d <= end),
                # The month's last known count; none for a month still to come.
                "in_use": seen[-1] if seen and start <= view.today else None,
            }
        )
        start = end + timedelta(days=1)
    return {
        "from": first,
        "to": last,
        "months": months,
        "used": [{"on": on, "in_use": n} for on, n in sorted(used.items())],
        "planned": [
            {"on": on, "due": sum(1 for d in dates if d <= on)}
            for on in sorted({view.today, last, *(d for d in dates if view.today < d <= last)})
        ],
        "items": len(dates),
    }


def _launch(view: View, mine: list[str]) -> dict | None:
    """The answers before the first day, when nothing has a state to count.

    Measures to define count ``mine``. Unowned and unsponsored rows belong to no
    person, so those two count the whole roadmap.
    """
    rm = view.rm
    if rm.started or view.starts_on is None:
        return None
    leaves = rm.leaf_initiatives()
    companies = [rm.initiatives[k] for k in rm.children.get("", [])]
    first = next((m for m in rm.milestones if m.due_on), None)
    return {
        "starts_on": view.starts_on,
        "days": (view.starts_on - view.today).days,
        "initiatives_unowned": sum(1 for i in leaves if i.parent and not i.owner),
        "companies": len(companies),
        "companies_unsponsored": sum(1 for i in companies if not i.owner),
        "goals_without_measure": sum(1 for k in mine if rm.initiatives[k].measure is None),
        "first_milestone": None if first is None else milestone_summary(view, first.key),
    }


def overview(view: View, fleet: dict, person: str = "") -> dict:
    """The answers, the one list, what changed, the timeline and the table.

    With ``person``, the answers, the table and the fleets count only what they own,
    and the changes are those on rows they own. Before the start, the unowned and
    unsponsored counts stay for the whole roadmap.
    """
    rm = view.rm
    needs = rm.needs_you()
    changed = changes(view, "friday")

    def mine(key: str) -> bool:
        return not person or view.is_person(rm.initiatives[key].owner, person)

    leaves = [i.key for i in rm.leaf_initiatives() if mine(i.key)]
    targets = [rm.target(k).word for k in leaves]
    tracks = [rm.track(k).word for k in leaves]
    if person:
        steps = [k for leaf in leaves for k in rm.counted(leaf)]
    else:
        steps = [k for top in rm.children.get("", []) for k in rm.counted(top)]
    counts = view.step_counts(steps)
    due_in_use = {k for k in view.due(steps) if rm.state(k).live}
    newly = sum(1 for r in changed["rows"] if r["type"] == "In use" and r.get("item") in due_in_use)
    nxt = rm.next_milestone()
    next_summary = None
    if nxt is not None:
        keys = rm.deliverables(nxt.key)
        own = [k for k in keys if rm.items[k].initiative in set(leaves)]
        next_summary = {
            **milestone_summary(view, nxt.key),
            "mine": None
            if not person
            else {"total": len(own), "in_use": sum(1 for k in own if rm.state(k).live)},
        }
    good = sum(1 for w in targets if w in rs.GOOD_TARGETS)
    unmeasured = targets.count("No measure")
    unstarted = targets.count("Not started")
    fleets = team(view, fleet)["people"]
    if person:
        fleets = [p for p in fleets if view.is_person(p["person"]["id"], person)]
        # The same rule as ``today``: the row's own owner, not the initiative's.
        kept = [
            r
            for r in changed["rows"]
            if view.is_person((r.get("owner") or {}).get("id", ""), person)
        ]
        changed = {**changed, "rows": kept}
    return {
        **_head(view),
        "person": view.person(person),
        "answers": {
            "goals": {
                "on_target": good,
                "measured": len(leaves) - unmeasured - unstarted,
                "below": targets.count("Below target"),
                "not_started": unstarted,
                "total": len(leaves),
                "no_measure": unmeasured,
            },
            "pace": {
                "on_track": tracks.count("On track"),
                "behind": tracks.count("Behind"),
                "off_track": tracks.count("Off track"),
                "not_started": tracks.count("Not started"),
                "total": len(leaves),
            },
            "due_in_use": {
                "in_use": counts["due_in_use"],
                "due": counts["due"],
                "late": counts["late"],
                "briefs_to_approve": sum(
                    1
                    for n in needs
                    if n["type"] == "Brief to approve" and n.get("initiative") in set(leaves)
                ),
                "new_this_week": newly if changed["available"] else None,
            },
            "next_milestone": next_summary,
            "launch": _launch(view, leaves),
        },
        "needs_you": view.rows(needs),
        "changes": changed,
        "timeline": _timeline(view),
        "year": year(view),
        "groups": _groups(view, needs, changed, fleet, mine),
        "fleets": fleets,
    }


def _groups(view: View, needs: list, changed: dict, fleet: dict, keep) -> list[dict]:
    """Company initiatives, each with the initiatives below it that pass ``keep``."""
    rm = view.rm
    out = []
    for key in rm.children.get("", []):
        below = rm.leaves(key) if rm.children.get(key) else [key]
        rows = [view.initiative(k, needs, changed, fleet) for k in below if keep(k)]
        if rows:
            out.append({**view.initiative(key, needs, changed, fleet), "initiatives": rows})
    return out


def initiatives(view: View, fleet: dict, chosen: str, person: str) -> dict:
    rm = view.rm
    needs = rm.needs_you()
    changed = changes(view, "friday")
    flagged = {n.get("initiative") for n in needs}
    tests: dict[str, Callable[[str], bool]] = {
        "all": lambda key: True,
        "needs": lambda key: key in flagged,
        "behind": lambda key: rm.track(key).word in rs.BEHIND_WORDS,
        "below": lambda key: rm.target(key).word == "Below target",
        "no_owner": lambda key: not rm.initiatives[key].owner,
    }
    # The rows of the table: a company initiative with nothing below it is its own row.
    rows = [
        k
        for top in rm.children.get("", [])
        for k in (rm.leaves(top) if rm.children.get(top) else [top])
    ]

    def owned(key: str, pid: str) -> bool:
        return view.is_person(rm.initiatives[key].owner, pid)

    def keep(key: str) -> bool:
        return (not person or owned(key, person)) and tests[chosen](key)

    people = {
        p.casefold(): p for p in [*view.people, *(rm.initiatives[k].owner for k in rows)] if p
    }
    return {
        **_head(view),
        "counts": {name: sum(1 for k in rows if test(k)) for name, test in tests.items()},
        "owners": [
            {**(view.person(p) or {}), "count": sum(1 for k in rows if owned(k, p))}
            for p in people.values()
        ],
        "groups": _groups(view, needs, changed, fleet, keep),
    }


def _visible_tickets(view: View, works: list[str], access: AccessContext) -> dict[str, dict]:
    """The linked work the reader may see, by work id, read with one query."""
    pred, params = _access.visible_sql(access, "w")
    status = _work_status_sql("w.")
    out = {}
    ordered = sorted(set(works))
    for start in range(0, len(ordered), _IN_BATCH):
        batch = ordered[start : start + _IN_BATCH]
        marks = ", ".join("?" for _ in batch)
        for work, ticket, title, group, created in view.db.execute(
            f"SELECT w.id, w.ticket, w.title, {status}, {_CREATED_SQL} "  # noqa: S608
            "FROM registry_work w "
            f"WHERE w.id IN ({marks}) AND w.status <> 'retired' AND {pred}",
            [*batch, *params],
        ):
            out[work] = {"ticket": ticket, "title": title, "status": group, "created": created}
    return out


def _pull_rows(
    view: View, key: str, tickets: list[dict], access: AccessContext
) -> tuple[list[dict], list[dict]]:
    """An item's tickets, each with its pull requests, and the pull requests under none.

    A pull request is left out when its repository is switched off, or when it
    names work the reader may not see.
    """
    pulls = view.pulls[key]
    named = {w for p in pulls for w in p["works"]}
    visible = _visible_tickets(view, sorted(named), access)
    known = {
        r["id"]
        for r in _rows(
            view.db,
            "SELECT id FROM registry_work WHERE id IN ({marks})",
            sorted(named),
            ("id",),
        )
    }
    # A pull request has no corpus of its own: under a corpus policy, only a
    # reader of the corpus sees any.
    if current_policy() is not None and not access.has_corpus:
        pulls = []
    disabled = disabled_repositories()
    rows, under = [], {t["ticket"].lower(): [] for t in tickets}
    for pull in pulls:
        repo = {"repo": pull["repo"], "repo_platform": "github"}
        if not record_visible(repo, disabled) or (pull["works"] & known) - set(visible):
            continue
        state = pull["state"]
        row = {
            "repo": pull["repo"],
            "number": pull["number"],
            "url": pull["url"],
            "state": "deployed" if state == rs.PULL_MERGED and pull["deployed_at"] else state,
        }
        held = [under[w] for w in pull["works"] if w in under]
        for entry in held:
            entry.append(row)
        if not held:
            rows.append(row)
    return [{**t, "pull_requests": under[t["ticket"].lower()]} for t in tickets], rows


def _item_tickets(view: View, key: str, visible: dict[str, dict]) -> list[dict]:
    """One item's tickets the reader may see: the linked, then the inherited, newest first.

    An inherited ticket names its parent ticket ("" when the reader may not see
    it) and says whether it was created after the item was linked.
    """
    inherited = view.inherited[key]
    linked, below = [], []
    for work in view.work[key]:
        if work not in visible:
            continue
        ticket = {k: v for k, v in visible[work].items() if k != "created"}
        if work not in inherited:
            linked.append({**ticket, "inherited_from": None, "added_later": False})
            continue
        parent, linked_at = inherited[work]
        created = visible[work]["created"]
        row = {
            **ticket,
            "inherited_from": visible[parent]["ticket"] if parent in visible else "",
            "added_later": bool(linked_at) and created > linked_at,
        }
        below.append((created, work, row))
    return linked + [row for *_, row in sorted(below, key=lambda b: b[:2], reverse=True)]


def _ticket_counts(tickets: list[dict]) -> dict:
    """Canceled and duplicate tickets are in neither count. Backlog is open."""
    done = sum(1 for t in tickets if t["status"] == "done")
    canceled = sum(1 for t in tickets if t["status"] == "canceled")
    return {"done": done, "open": len(tickets) - done - canceled}


def _decision_ids(view: View, tickets: list[dict], access: AccessContext) -> list[str]:
    """Ids only: a decision's wording is read through the registry routes."""
    keys = sorted({t["ticket"] for t in tickets})
    if not keys:
        return []
    pred, params = _access.visible_sql(access, "d")
    marks = ", ".join("?" for _ in keys)
    rows = view.db.execute(
        f"SELECT d.id FROM registry_decisions d WHERE d.ticket IN ({marks}) "
        f"AND d.status = 'recorded' AND {pred} ORDER BY d.id",
        [*keys, *params],
    )
    return [r[0] for r in rows]


def _map_jobs(view: View, row_id: str) -> list[dict]:
    out = []
    for map_key, job in view.links.get(row_id, []):
        found = view.db.execute(
            "SELECT n.title FROM map_nodes n JOIN map_maps m ON m.id = n.map_id "
            "WHERE m.map_key = ? AND n.node_kind = 'job' AND n.ext_id = ?",
            [map_key, job],
        )
        out.append({"map": map_key, "job": job, "title": found[0][0] if found else None})
    return out


def _sessions(view: View, keys: set[str], fleet: dict) -> list[dict]:
    out = []
    for session in fleet.get("sessions", []):
        items = view.session_items(session) & keys
        if items:
            out.append({**session, "items": sorted(items)})
    return out


def _edges(view: View, key: str) -> dict:
    """What an item needs and what needs it. Needs from another roadmap are included."""
    rm = view.rm

    def end(other: str, result: str) -> dict:
        item, z = rm.all_items[other], rm.state(other)
        ini = rm.measures.get(item.initiative)
        return {
            "initiative": {"key": item.initiative, "name": ini.name if ini else ""},
            "kind": item.kind,
            "item": other,
            "title": item.title,
            "state": z.state,
            "word": z.word,
            "date": item.due_on,
            "result": result,
        }

    return {
        "needs": [end(n.source, n.result) for n in rm.needs if n.target == key],
        "unblocks": [end(n.target, n.result) for n in rm.needs if n.source == key],
    }


def initiative_page(view: View, key: str, access: AccessContext, fleet: dict) -> dict:
    rm = view.rm
    if key not in rm.initiatives:
        raise NotFound(f"no initiative {key!r}")
    needs = rm.needs_you()
    changed = changes(view, "friday")
    keys = rm.items_of(key)
    items = []
    visible = _visible_tickets(view, [w for k in keys for w in view.work[k]], access)
    for k in keys:
        item = rm.items[k]
        items.append(
            {
                **view.item(k),
                "moves": [{"on": on, "from": a, "to": b} for on, a, b in item.moves],
                "proof": _proof(view, k),
                "tickets": _item_tickets(view, k, visible),
                **_edges(view, k),
            }
        )
    tickets = [t for i in items for t in i["tickets"]]
    ini = rm.initiatives[key]
    weeks = view.db.execute(
        "SELECT as_of, data_json FROM roadmap_snapshots WHERE roadmap_id = ? AND period = 'week' "
        "ORDER BY as_of",
        [view.id],
    )
    history = []
    for as_of, data in weeks:
        found = json.loads(data)["initiatives"].get(key)
        if found:
            history.append(
                {
                    "week": date.fromisoformat(as_of),
                    "track": found["track"],
                    "target": found["target"],
                    "counts": found["counts"],
                }
            )
    measure = None if rm.children.get(key) else view.measure(key)
    if measure and ini.measure:
        measure["values"] = [
            {"on": on, "value": v, "expected": rm.expected_on(key, on)}
            for on, v in sorted(ini.measure.values)
            if on <= view.today
        ]
    sponsor, company, parent = None, None, ini.parent
    while parent:
        sponsor = view.person(rm.initiatives[parent].owner)
        company = {"key": parent, "name": rm.initiatives[parent].name}
        parent = rm.initiatives[parent].parent
    order = [i.key for i in rm.leaf_initiatives()]
    beside = None
    if key in order and len(order) > 1:
        at = order.index(key)
        beside = [
            {"key": k, "name": rm.initiatives[k].name}
            for k in (order[at - 1], order[(at + 1) % len(order)])
        ]
    decided = [
        milestone_summary(view, m.key)
        for m in rm.milestones
        if m.decision_question and any(rm.items[k].milestone == m.key for k in keys)
    ]
    return {
        **_head(view),
        "neighbors": None if beside is None else {"previous": beside[0], "next": beside[1]},
        "milestone_decisions": decided,
        "needs_types": _needs_types(view, initiative=key),
        "initiative": {
            **view.initiative(key, needs, changed, fleet),
            "sponsor": sponsor,
            "company": company,
            "measure": measure,
            "map_jobs": _map_jobs(view, view.initiative_ids[key]),
        },
        "children": [view.initiative(k, needs, changed, fleet) for k in rm.children.get(key, [])],
        "items": items,
        "sessions": _sessions(view, set(keys), fleet),
        "decisions": _decision_ids(view, tickets, access),
        "history": history,
    }


def _proof(view: View, key: str) -> dict:
    item, z = view.rm.all_items[key], view.rm.state(key)
    brands, uses = view.levels.get(key, (0, 0))
    # The latest week that holds any use, up to today.
    weeks = {
        week: found
        for week, found in view.weeks(key).items()
        if week <= view.today and any(p["uses"] for p in found.values())
    }
    latest = max(weeks, default=None)
    counted = list(weeks[latest].values()) if latest else []
    return {
        "check": item.brief.proof_check,
        "level": item.brief.proof_level,
        "brands_needed": brands or None,
        "uses_needed": uses or None,
        "brands": view.item_brands.get(key, []),
        "brands_total": len(view.item_brands.get(key, [])) or None,
        "week": latest,
        # Brands that reached the level that week, and brands with any use.
        "brands_passed": sum(1 for p in counted if uses and p["uses"] >= uses),
        "brands_used": sorted(p["by"] for p in counted if p["uses"]),
        "last_seen": z.last_seen,
        "records": [
            {"on": p.seen_on, "used_by": p.used_by, "met": p.met, "source": p.source}
            for p in sorted(item.proofs, key=lambda p: p.seen_on)
            if p.seen_on <= view.today
        ],
    }


def history(view: View, row_id: str) -> list[dict]:
    """The changes made in place to one initiative, item or milestone, newest first."""
    rows = view.db.execute(
        "SELECT action, person, session_id, via, reason, decision_id, before_json, after_json, "
        "created_at FROM roadmap_events WHERE subject_id = ? ORDER BY created_at DESC, id DESC",
        [row_id],
    )
    return [
        {
            "action": action,
            "person": view.person(person),
            "session": session,
            "via": via,
            "reason": reason,
            "decision": decision,
            "before": json.loads(before),
            "after": json.loads(after),
            "at": datetime.fromtimestamp(at, view.zone).isoformat(timespec="minutes"),
        }
        for action, person, session, via, reason, decision, before, after, at in rows
    ]


# ── versions ─────────────────────────────────────────────────────────
# A change names the version it read, so one made on old facts is refused.

BRIEF_FIELDS = (
    "result",
    "journey",
    "proof_check",
    "proof_level",
    "outcome_check",
    "builds_on",
    "lives_at",
    "look",
    "proposes",
)


def _version(value: Any) -> str:
    text = json.dumps(value, sort_keys=True, default=str)
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def _row_version(db: RegistryDB, sql: str, params: list) -> str:
    return _version([list(r) for r in db.execute(sql, params)])


def item_version(db: RegistryDB, row_id: str) -> str:
    sql = "SELECT owner, due_on, proposed FROM roadmap_items WHERE id = ?"
    return _row_version(db, sql, [row_id])


def initiative_version(db: RegistryDB, row_id: str) -> str:
    sql = (
        "SELECT owner, measure_name, measure_unit, measure_start, measure_target, measure_source "
        "FROM roadmap_initiatives WHERE id = ?"
    )
    return _row_version(db, sql, [row_id])


def milestone_version(db: RegistryDB, row_id: str) -> str:
    sql = (
        "SELECT due_on, proposed, decision_question, decision_result "
        "FROM roadmap_milestones WHERE id = ?"
    )
    return _row_version(db, sql, [row_id])


def brief_version(db: RegistryDB, item_id: str) -> str:
    cols = ("status", *BRIEF_FIELDS, "proof_brands", "proof_uses")
    sql = f"SELECT {', '.join(cols)} FROM roadmap_briefs WHERE item_id = ?"  # noqa: S608
    return _row_version(db, sql, [item_id])


def part_version(db: RegistryDB, item_id: str, part: int) -> str:
    """Parts 3 and 4 are one brief, so they share its version."""
    if part in (3, 4):
        return brief_version(db, item_id)
    sql = "SELECT content_json FROM roadmap_packet_parts WHERE item_id = ? AND part = ?"
    return _row_version(db, sql, [item_id, part])


def milestone_row(view: View, key: str) -> str:
    found = view.db.execute(
        "SELECT id FROM roadmap_milestones WHERE roadmap_id = ? AND milestone_key = ? "
        "AND dropped = 0",
        [view.id, key],
    )
    if not found:
        raise NotFound(f"no milestone {key!r}")
    return found[0][0]


def _needs_types(view: View, **match: str) -> list[str]:
    """The "Needs you" types of one initiative or milestone, for its actions."""
    ((field, key),) = match.items()
    rows = view.rm.needs_you()
    return list(dict.fromkeys(r["type"] for r in rows if r.get(field) == key and not r.get("item")))


def _item_needs(view: View, key: str) -> list[str]:
    """The same for one item, which also needs an owner when it has none."""
    found = [r["type"] for r in view.rm.needs_you() if r.get("item") == key]
    if not view.rm.owner_of(key) and not view.rm.state(key).live:
        found.append("No owner")
    return list(dict.fromkeys(found))


def milestones(view: View) -> dict:
    return {**_head(view), "milestones": _timeline(view)}


def milestone_page(view: View, key: str, fleet: dict) -> dict:
    rm = view.rm
    ms = next((m for m in rm.milestones if m.key == key), None)
    if ms is None:
        raise NotFound(f"no milestone {key!r}")
    keys = rm.deliverables(key)
    return {
        **_head(view),
        "milestone": milestone_summary(view, key),
        "needs_types": _needs_types(view, milestone=key),
        "journey": [
            {
                "title": step["title"],
                "items": [
                    {**view.item(k), "proof": _proof(view, k)}
                    for k in step["items"]
                    if k in rm.items
                ],
            }
            for step in ms.journey
        ],
        "deliverables": [
            {
                **view.item(k),
                "proof": _proof(view, k),
                **_edges(view, k),
                "agents": len(_sessions(view, {k}, fleet)),
            }
            for k in keys
        ],
        "critical_path": rm.chain(key),
    }


def _steps(view: View, key: str, tickets: list[dict], access: AccessContext, fleet: dict) -> dict:
    """Part 6: each ticket with its pull requests, the others, then the live sessions."""
    held, others = _pull_rows(view, key, tickets, access)
    return {
        "tickets": held,
        "counts": _ticket_counts(tickets),
        "pull_requests": others,
        "sessions": _sessions(view, {key}, fleet),
    }


def packet(
    view: View, key: str, access: AccessContext, fleet: dict, *, as_stored: bool = False
) -> dict:
    """One item's work packet: the eight parts, each Ready, Waiting or Missing.

    ``as_stored`` is for a caller that writes parts back: the page hides the
    answer of a conversation not yet held, and writing the list back without it
    would erase it.
    """
    rm = view.rm
    if key not in rm.items:
        raise NotFound(f"no item {key!r}")
    item = rm.items[key]
    z = rm.state(key)
    status = rm.parts(key)
    brief = item.brief
    visible = _visible_tickets(view, view.work[key], access)
    tickets = _item_tickets(view, key, visible)
    content: list[dict[str, Any]] = [
        {
            "conversations": [
                {
                    "role": c.role,
                    "who": c.who,
                    "topic": c.topic,
                    "answer": c.answer
                    if as_stored or (c.held_on and c.held_on <= view.today)
                    else "",
                    "planned_on": c.planned_on,
                    "held_on": c.held_on,
                }
                for c in item.conversations
            ]
        },
        item.requirements,
        {
            "result": brief.result,
            "journey": brief.journey,
            "proof_check": brief.proof_check,
            "proof_level": brief.proof_level,
            "proof_brands": view.levels.get(key, (0, 0))[0] or None,
            "proof_uses": view.levels.get(key, (0, 0))[1] or None,
            "outcome_check": brief.outcome_check,
            "status": z.brief,
            "approved_by": view.person(brief.approved_by),
            "approved_on": brief.approved_on,
            "note": brief.note,
        },
        {
            "builds_on": brief.builds_on,
            "lives_at": brief.lives_at,
            "look": brief.look,
            "proposes": brief.proposes,
            "system_approved_by": view.person(brief.system_approved_by),
            "system_approved_on": brief.system_approved_on,
        },
        item.setup,
        _steps(view, key, tickets, access, fleet),
        {
            **item.test_plan,
            "tests": [
                {
                    "on": t.tested_on,
                    "tester": t.tester,
                    "recorded_by": "" if t.recorded_by == t.tester else t.recorded_by,
                    "result": "pass" if t.passed else "fail",
                    "note": t.note,
                }
                for t in item.tests
                if t.tested_on <= view.today
            ],
        },
        _proof(view, key),
    ]
    # Stored text can name tickets and decisions. Part 6 is filtered already.
    content = [c if i == 5 else view.readable(c, access) for i, c in enumerate(content)]
    missing = [rs.PART_NAMES[i] for i in range(5) if status[i] != rs.READY]
    step = None
    for ms in rm.milestones:
        if ms.key == item.milestone:
            for number, entry in enumerate(ms.journey, 1):
                if key in entry["items"]:
                    step = {"number": number, "title": entry["title"]}
                    break
    return {
        **_head(view),
        "item": view.item(key),
        "moves": [{"on": on, "from": a, "to": b} for on, a, b in item.moves],
        "forecast": None if z.shipped else rm.forecast(key),
        "verdicts": {
            "track": rm.track(item.initiative).as_dict(),
            "target": rm.target(item.initiative).as_dict(),
        },
        "needs_types": _item_needs(view, key),
        "journey_step": step,
        "ready": 5 - len(missing),
        "missing": missing,
        "parts": [
            {"number": i + 1, "name": rs.PART_NAMES[i], "status": status[i], "content": content[i]}
            for i in range(8)
        ],
        "history": view.readable(history(view, view.item_ids[key]), access),
        "map_jobs": _map_jobs(view, view.item_ids[key]),
        "decisions": _decision_ids(view, tickets, access),
        **_edges(view, key),
    }


# Ticket ids one read may name. The Kory Code question card asks in batches of 50.
MAX_CONTEXT_TICKETS = 100


def check_context_tickets(tickets: list[str]) -> None:
    """Refuse more than ``MAX_CONTEXT_TICKETS`` ids, repeats counted.

    Call it before a ``View`` is built, so a refused list reads nothing.
    """
    if len(tickets) > MAX_CONTEXT_TICKETS:
        raise RegistryError(
            f"ask for at most {MAX_CONTEXT_TICKETS} tickets in one call; you sent {len(tickets)}"
        )


def decision_contexts(view: View, tickets: list[str], access: AccessContext) -> dict[str, dict]:
    """What a decision asked on each of ``tickets`` is part of, and what waits on that work.

    ``steps`` runs from the initiative down to the item that counts the
    ticket. ``sets_free`` names the unshipped items that need it, the soonest
    first, and ``more`` counts those behind them. Nothing is guessed: a ticket
    that no item counts, or that the reader may not see, has no steps.
    """
    works = {ticket: work_key(ticket) for ticket in tickets}
    visible = _visible_tickets(view, [w for w in works.values() if w], access)
    rm = view.rm
    # The index and the walk are built once, however many tickets are asked.
    holders: dict[str, list[str]] = {}  # work id -> the items that count it, in roadmap order
    for key in rm.items:
        for work in view.work[key]:
            holders.setdefault(work, []).append(key)
    chosen: dict[str, str] = {}  # ticket -> the item its layers are read from
    for ticket, work in works.items():
        held = holders.get(work, []) if work in visible else []
        if held:
            # An item linked to the ticket itself, before one that counts it through a parent.
            chosen[ticket] = next((k for k in held if work not in view.inherited[k]), held[0])
    items = dict.fromkeys(chosen.values())
    needed_by = _needed_by(view, [view.item_ids[k] for k in items])
    keys = {row_id: key for key, row_id in view.item_ids.items()}
    found = {key: _decision_context(view, key, needed_by, keys) for key in items}
    return {
        ticket: found[chosen[ticket]]
        if ticket in chosen
        else {"steps": [], "sets_free": [], "more": 0}
        for ticket in works
    }


def _needed_by(view: View, item_ids: list[str]) -> dict[str, set[str]]:
    """Each item row reached from ``item_ids``, to the unshipped item rows that need it.

    A view holds every need of its own roadmap's items, so those are not read again.
    It holds only the first items of another roadmap that need one of its own, so
    what waits on another roadmap's item is read here, one step of the walk at a time.
    """
    rm = view.rm
    own = {view.item_ids[key] for key in rm.items}
    out: dict[str, set[str]] = {}
    for need in rm.needs:
        if need.source in rm.items and not rm.state(need.target).shipped:
            out.setdefault(view.item_ids[need.source], set()).add(view.item_ids[need.target])
    seen, pending = set(item_ids), set(item_ids)
    while pending:
        found = set().union(*(out.get(row_id, ()) for row_id in pending & own))
        for row in _rows(
            view.db,
            "SELECT n.source_item_id, i.id, i.shipped_at FROM roadmap_needs n "
            "JOIN roadmap_items i ON i.id = n.target_item_id "
            "WHERE i.dropped = 0 AND n.source_item_id IN ({marks})",
            sorted(pending - own),
            ("source", "target", "shipped"),
        ):
            shipped_on = view._day(row["shipped"])
            if shipped_on is None or shipped_on > view.today:
                out.setdefault(row["source"], set()).add(row["target"])
                found.add(row["target"])
        pending = found - seen
        seen |= found
    return out


def _decision_context(
    view: View, key: str, needed_by: dict[str, set[str]], keys: dict[str, str]
) -> dict:
    rm = view.rm
    item = rm.items[key]
    initiative = rm.initiatives[item.initiative]
    steps = []
    if initiative.parent:
        company = rm.initiatives[initiative.parent]
        steps.append({"layer": rs.level_title(""), "key": company.key, "title": company.name})
    steps.append(
        {
            "layer": rs.level_title(initiative.parent),
            "key": initiative.key,
            "title": initiative.name,
        }
    )
    milestone = next((m for m in rm.milestones if m.key == item.milestone), None)
    if milestone:
        steps.append({"layer": "Milestone", "key": milestone.key, "title": milestone.name})
    steps.append({"layer": item.kind.capitalize(), "key": key, "title": item.title})

    own = view.item_ids[key]
    near = needed_by.get(own, set())
    seen, pending = {own, *near}, list(near)
    while pending:
        found = needed_by.get(pending.pop(), set()) - seen
        seen |= found
        pending += found
    # The first items that wait are always in the view; those behind them are only counted.
    soonest = sorted(
        (keys[row_id] for row_id in near),
        key=lambda k: (rm.all_items[k].due_on, rm.all_items[k].order, k),
    )
    return {
        "steps": steps,
        "sets_free": [{"key": k, "title": rm.all_items[k].title} for k in soonest],
        "more": len(seen - near - {own}),
    }


def calendar(view: View, start: date, end: date) -> dict:
    rm = view.rm
    items = sorted(rm.items.values(), key=lambda o: (o.due_on, o.order))
    return {
        **_head(view),
        "from": start,
        "to": end,
        "items": [view.item(o.key) for o in items if start <= o.due_on <= end],
        "milestones": [
            milestone_summary(view, m.key)
            for m in rm.milestones
            if m.due_on and start <= m.due_on <= end
        ],
    }


def graph(view: View, milestone: str, fleet: dict) -> dict:
    """Deliverables and the needs between them. ``critical_path`` decides the next date."""
    rm = view.rm
    if milestone and all(m.key != milestone for m in rm.milestones):
        raise NotFound(f"no milestone {milestone!r}")
    everything = [o.key for o in rm.items.values() if o.kind == rs.DELIVERABLE]
    chosen = [k for k in everything if not milestone or rm.items[k].milestone == milestone]
    nodes = set(chosen)
    edges = [n for n in rm.needs if n.source in nodes or n.target in nodes]
    nodes |= {e for n in edges for e in (n.source, n.target)}
    nxt = rm.next_milestone()
    decides = milestone or (nxt.key if nxt else "")
    path = rm.chain(decides) if decides else []
    # The deciding path can reach past the direct needs: each step is still a box.
    nodes |= set(path)
    steps = set(zip(path, path[1:], strict=False))
    edges += [n for n in rm.needs if (n.source, n.target) in steps and n not in edges]
    return {
        **_head(view),
        "milestones": _timeline(view),
        "nodes": [
            {
                **view.item(k),
                "outside": k not in rm.items,
                "agents": len(_sessions(view, {k}, fleet)),
            }
            for k in sorted(nodes)
        ],
        "edges": [{"from": n.source, "to": n.target, "result": n.result} for n in edges],
        "critical_path": path,
        "left_out": len([k for k in rm.items if k not in nodes]),
    }


def _brief_to_write(view: View, key: str) -> bool:
    """No brief yet, not shipped, and due soon enough that it should be written now."""
    z = view.rm.state(key)
    soon = view.today + timedelta(days=BRIEF_LEAD_DAYS)
    return z.brief == "none" and not z.shipped and view.rm.items[key].due_on <= soon


def team(view: View, fleet: dict) -> dict:
    rm = view.rm
    boxes, sessions = fleet.get("workstations", []), fleet.get("sessions", [])
    owners = [rm.owner_of(k) for k in rm.items]
    owners += [i.owner for i in rm.initiatives.values()]
    ids: dict[str, str] = {}
    for pid in [*view.people, *owners]:
        if pid:
            ids.setdefault(pid.casefold(), pid)
    people = []
    for pid in ids.values():
        mine = [k for k in rm.items if view.is_person(rm.owner_of(k), pid)]
        states = [rm.state(k) for k in mine]
        own_boxes = [b for b in boxes if view.is_person(str(b.get("owner") or ""), pid)]
        # Another person's agent can run on one of these boxes. It counts only
        # when it proved the box: a name alone can be any machine.
        box_ids = {b.get("id") for b in own_boxes} - {None, ""}
        own_sessions = [
            {
                **s,
                "items": sorted(view.session_items(s)),
                "initiatives": [
                    {"name": name}
                    for name in sorted(
                        {
                            rm.initiatives[rm.items[k].initiative].name
                            for k in view.session_items(s)
                            if rm.items[k].initiative in rm.initiatives
                        }
                    )
                ],
            }
            for s in sessions
            if view.is_person(str(s.get("owner") or ""), pid) or s.get("workstation_id") in box_ids
        ]
        free = [b["capacity"]["free"] for b in own_boxes if b.get("capacity")]
        people.append(
            {
                "person": view.person(pid),
                "initiatives": [
                    {
                        "key": i.key,
                        "name": i.name,
                        "parent": i.parent,
                        "track": rm.track(i.key).as_dict(),
                        "target": rm.target(i.key).as_dict(),
                    }
                    for i in rm.leaf_initiatives()
                    if view.is_person(i.owner, pid)
                ],
                "late": sum(1 for z in states if z.late_days),
                "unused": sum(1 for k in mine if rm.unused(k)),
                "briefs_to_write": sum(1 for k in mine if _brief_to_write(view, k)),
                "workstations": own_boxes,
                "sessions": own_sessions,
                "shipped_this_week": [
                    {"key": k, "title": rm.items[k].title} for k in rm.shipped_this_week(mine)
                ],
                # None when no box's capacity is shown to this reader.
                "free_capacity": sum(free) if free else None,
            }
        )
    ready = [view.item(k) for k in rm.unowned_ready()]
    return {**_head(view), "people": people, "unowned_ready": ready}


def person_section(view: View, pid: str, fleet: dict) -> dict:
    rm = view.rm
    needs = rm.needs_you(pid)
    changed = changes(view, "friday")
    mine = sorted(
        (o for o in rm.items.values() if view.is_person(rm.owner_of(o.key), pid)),
        key=lambda o: (o.due_on, o.order),
    )
    open_items = [o.key for o in mine if not rm.state(o.key).live]
    next_items = [{**view.item(k), "ready": rm.parts(k)[:5]} for k in open_items[:NEXT_ITEMS]]
    found = next(
        (p for p in team(view, fleet)["people"] if view.is_person(p["person"]["id"], pid)), None
    )
    if found is None:
        raise NotFound(f"no person {pid!r} on this roadmap")
    return {
        **_head(view),
        **found,
        "needs_you": view.rows(needs),
        "rows": [
            view.initiative(i.key, needs, changed, fleet)
            for i in rm.leaf_initiatives()
            if view.is_person(i.owner, pid)
        ],
        "next_item": view.item(open_items[0]) if open_items else None,
        "next_items": next_items,
        "history": changed["available"],
        "items": [view.item(o.key) for o in mine],
    }
