"""The Roadmap's one state function, its two verdicts and everything built on them.

Pure: no database, no clock, no request. Every view, count, verdict and list
reads from here, so they cannot disagree. Callers pass ``today`` as a calendar
day in the roadmap's timezone; a fact dated after it is ignored.

States of a checkpoint or deliverable::

    to_come -> briefed -> building -> shipped -> in_use -> met
                                        ^          |
                                        +----------+  proof older than 30 days

``late`` is a flag: past the current date and not yet shipped.

``idle`` is a flag: not shipped, work is linked, none of its tickets is open and
nothing is under way. An item with no linked work is not linked yet, never idle.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta

TO_COME, BRIEFED, BUILDING, SHIPPED, IN_USE, MET = (
    "to_come",
    "briefed",
    "building",
    "shipped",
    "in_use",
    "met",
)
STATES = (TO_COME, BRIEFED, BUILDING, SHIPPED, IN_USE, MET)
WORDS = {
    TO_COME: "To come",
    BRIEFED: "Briefed",
    BUILDING: "Building",
    SHIPPED: "Shipped",
    IN_USE: "In use",
    MET: "Met",
}
LEVEL = {state: i for i, state in enumerate(STATES)}
CHECKPOINT, DELIVERABLE = "checkpoint", "deliverable"
READY, WAITING, MISSING = "ready", "waiting", "missing"
PART_NAMES = (
    "Conversations",
    "Requirements",
    "Conditions of done",
    "Builds on and where it lives",
    "Agent setup",
    "Implementation steps",
    "User test",
    "Rollout and proof",
)

PULL_OPEN, PULL_MERGED, PULL_CLOSED = "open", "merged", "closed"

PROOF_DAYS = 30  # proof older than this falls back to shipped
UNUSED_DAYS = 14  # shipped and unused longer than this needs someone
OFF_TRACK_DAYS = 14  # late longer than this is off track
BELOW_SHARE = 0.9  # under this share of the expected progress is below target
SLIP_DAYS = 14  # a late item is forecast this far from today
FOLLOW_DAYS = 7  # an item follows a slipped need by at least this much
DECISION_DAYS = 21  # a decision is due this close to its milestone
TALK_DAYS = 7  # a conversation planned this close counts as waiting
WEEK_DAYS = 7  # "the next 7 days" and "shipped this week"

BEHIND_WORDS = ("Behind", "Off track")
GOOD_TARGETS = ("On target", "Target met")

TRACK_RANK = {"Off track": 3, "Behind": 2, "On track": 1, "Not started": 0}
TARGET_RANK = {
    "Below target": 4,
    "No measure": 3,
    "Not started": 2,
    "On target": 1,
    "Target met": 0,
}
# Needs you: each type starts at its own urgency and its next rows step down, so
# the types interleave and the first rows show each urgent one.
URGENCY = {
    "Late": (0.0, 1.1),
    "Decision due": (0.5, 1.0),
    "Brief to approve": (1.0, 1.7),
    "User test to run": (1.6, 2.4),
    "Conversation to hold": (2.1, 2.6),
    "New system proposed": (2.5, 2.0),
    "Conflict": (3.4, 2.6),
    "No proof": (4.0, 2.6),
    "Stale proof": (4.3, 3.0),
    "No owner": (6.0, 3.0),
    "No measure": (9.0, 3.5),
}


@dataclass(frozen=True)
class Conversation:
    role: str
    topic: str = ""
    who: str = ""
    answer: str = ""
    planned_on: date | None = None
    held_on: date | None = None


@dataclass(frozen=True)
class Proof:
    seen_on: date
    met: bool
    used_by: str = ""
    source: str = ""


@dataclass(frozen=True)
class UserTest:
    tested_on: date
    passed: bool
    tester: str = ""
    note: str = ""
    tested_at: float = 0.0  # orders tests of one day
    recorded_by: str = ""


@dataclass(frozen=True)
class Brief:
    status: str = ""  # "", waiting, new_system, approved, sent_back
    drafted_on: date | None = None
    approved_on: date | None = None
    approved_by: str = ""
    result: str = ""
    journey: str = ""
    proof_check: str = ""
    proof_level: str = ""
    outcome_check: str = ""
    builds_on: str = ""
    lives_at: str = ""
    look: str = ""
    proposes: str = ""
    note: str = ""  # why it was sent back
    system_approved_by: str = ""
    system_approved_on: date | None = None


@dataclass(frozen=True)
class Pull:
    """A linked pull request. ``deployed_at`` 0 means no release has reported it."""

    state: str
    deployed_at: float = 0.0


def released_at(pulls: Sequence[Pull]) -> float:
    """When linked work shipped, or 0. The one Shipped rule.

    At least one pull request, and every one not closed unmerged is merged and
    released. A ticket's state is not a condition. A merge alone never ships.
    """
    counted = [p for p in pulls if p.state != PULL_CLOSED]
    if not counted or any(p.state != PULL_MERGED or not p.deployed_at for p in counted):
        return 0.0
    return max(p.deployed_at for p in counted)


def in_flight(ticket: bool, session: bool, pulls: Sequence[Pull]) -> bool:
    """Whether linked work is under way: a ticket in progress or review, a live
    session, or a pull request that is open or merged and not yet released."""
    return (
        ticket
        or session
        or any(p.state == PULL_OPEN or p.state == PULL_MERGED and not p.deployed_at for p in pulls)
    )


@dataclass
class Item:
    key: str
    title: str
    initiative: str
    plan_on: date
    due_on: date
    kind: str = CHECKPOINT
    owner: str = ""
    proposed: bool = False
    exit_sentence: str = ""
    milestone: str = ""
    shipped_on: date | None = None
    in_flight: bool = False  # linked work is under way (``in_flight``)
    linked: bool = False  # a ticket or a pull request is linked to it
    ticket_open: bool = False  # a linked ticket is neither done nor canceled
    brief: Brief = field(default_factory=Brief)
    conversations: list[Conversation] = field(default_factory=list)
    requirements: dict = field(default_factory=dict)  # part 2 content
    setup: dict = field(default_factory=dict)  # part 5 content
    test_plan: dict = field(default_factory=dict)  # part 7 content: tester, where, script
    proofs: list[Proof] = field(default_factory=list)
    tests: list[UserTest] = field(default_factory=list)
    moves: list[tuple[date, date, date]] = field(default_factory=list)  # (on, from, to)
    order: int = 0
    proof_today: date | None = None  # today in its own roadmap's calendar; None = the view's


@dataclass(frozen=True)
class Measure:
    name: str
    start: float
    target: float
    unit: str = ""
    source: str = ""
    values: tuple[tuple[date, float], ...] = ()


@dataclass
class Initiative:
    key: str
    name: str
    goal: str = ""
    parent: str = ""
    owner: str = ""
    starts_on: date | None = None
    ends_on: date | None = None
    measure: Measure | None = None
    order: int = 0


@dataclass
class Milestone:
    key: str
    name: str
    due_on: date | None = None
    proposed: bool = False
    summary: str = ""
    decision_question: str = ""
    decision_owner: str = ""
    decision_result: str = ""
    journey: list = field(default_factory=list)
    order: int = 0


@dataclass(frozen=True)
class Need:
    """``source`` gives ``result`` to ``target``."""

    source: str
    target: str
    result: str = ""


@dataclass(frozen=True)
class ConflictNote:
    item: str
    text: str
    until: date | None = None


@dataclass(frozen=True)
class ItemState:
    state: str
    late_days: int
    unused_days: int
    stale: bool
    brief: str  # "none", "waiting", "new_system" or "approved"
    test: str  # "no", "run", "pass" or "fail"
    last_seen: date | None
    linked: bool
    idle: bool

    @property
    def shipped(self) -> bool:
        return LEVEL[self.state] >= LEVEL[SHIPPED]

    @property
    def live(self) -> bool:
        return LEVEL[self.state] >= LEVEL[IN_USE]

    @property
    def word(self) -> str:
        return "Late" if self.late_days else WORDS[self.state]


@dataclass(frozen=True)
class Verdict:
    """A word and the fact behind it. The word is never shown alone."""

    word: str
    fact: str
    rank: int

    def as_dict(self) -> dict:
        return {"word": self.word, "fact": self.fact}


def _track(word: str, fact: str) -> Verdict:
    return Verdict(word, fact, TRACK_RANK[word])


def _target(word: str, fact: str) -> Verdict:
    return Verdict(word, fact, TARGET_RANK[word])


# What people read for the two levels of a roadmap's tree. Working names, so they are
# written here only. Keys, tables and the file format keep "initiative". The UI's copy
# is in ``ui/mira/src/lib/roadmap-names.ts``.
TOP = "initiative"
SUB = "sub initiative"


def level_title(parent: str | None) -> str:
    """The heading for one entry: a sub initiative has an initiative above it."""
    return (SUB if parent else TOP).capitalize()


def plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


class Roadmap:
    """One roadmap on one day. Items of other roadmaps that are needed are included.

    ``items`` holds this roadmap's own items; ``outside`` holds needed items of
    another roadmap, which only feed conflicts, forecasts and the graph.
    """

    def __init__(
        self,
        *,
        today: date,
        starts_on: date | None = None,
        initiatives: Iterable[Initiative] = (),
        items: Iterable[Item] = (),
        outside: Iterable[Item] = (),
        outside_initiatives: Iterable[Initiative] = (),
        milestones: Iterable[Milestone] = (),
        needs: Iterable[Need] = (),
        conflict_notes: Iterable[ConflictNote] = (),
        leader: str = "",
    ) -> None:
        self.today = today
        self.starts_on = starts_on
        self.leader = leader  # approves new systems
        self.initiatives = {i.key: i for i in sorted(initiatives, key=lambda i: i.order)}
        self.items = {o.key: o for o in sorted(items, key=lambda o: (o.order, o.key))}
        self.all_items = {**{o.key: o for o in outside}, **self.items}
        self.measures = {i.key: i for i in outside_initiatives}
        self.measures.update(self.initiatives)
        self.milestones = sorted(
            milestones, key=lambda m: (m.due_on is None, m.due_on or date.max, m.order)
        )
        self.needs = [n for n in needs if n.source in self.all_items and n.target in self.all_items]
        self.conflict_notes = list(conflict_notes)
        self.needs_of: dict[str, list[Need]] = {}
        for need in self.needs:
            self.needs_of.setdefault(need.target, []).append(need)
        self.children: dict[str, list[str]] = {}
        for ini in self.initiatives.values():
            self.children.setdefault(ini.parent, []).append(ini.key)
        self._states: dict[str, ItemState] = {}
        self._forecasts: dict[str, date] = {}

    @property
    def started(self) -> bool:
        return self.starts_on is None or self.today >= self.starts_on

    # ── words and dates ───────────────────────────────────────────────

    def day(self, value: date | None) -> str:
        if value is None:
            return ""
        text = f"{value:%b} {value.day}"
        return text if value.year == self.today.year else f"{text}, {value.year}"

    def date_text(self, item: Item) -> str:
        return self.day(item.due_on) + ("?" if item.proposed else "")

    # ── one item ──────────────────────────────────────────────────────

    def state(self, key: str) -> ItemState:
        found = self._states.get(key)
        if found is None:
            found = self._states[key] = self._state(self.all_items[key])
        return found

    def _state(self, item: Item) -> ItemState:
        today = self.today
        brief = item.brief
        approved = brief.approved_on is not None and brief.approved_on <= today
        if approved:
            brief_word = "approved"
        elif brief.status not in ("", "sent_back") and (
            brief.drafted_on is None or brief.drafted_on <= today
        ):
            brief_word = "new_system" if brief.status == "new_system" else "waiting"
        else:
            brief_word = "none"
        state, unused, stale, test, last_seen = TO_COME, 0, False, "no", None
        if approved:
            state = BRIEFED
            if item.in_flight and all(p == READY for p in self.planning_parts(item)):
                state = BUILDING
        if item.shipped_on is not None and item.shipped_on <= today:
            state = SHIPPED
            unused = (today - item.shipped_on).days
            tests = sorted((t for t in item.tests if t.tested_on <= today), key=test_order)
            test = ("pass" if tests[-1].passed else "fail") if tests else "run"
            proof_today = item.proof_today or today
            met = [p.seen_on for p in item.proofs if p.met and p.seen_on <= proof_today]
            last_seen = max(met) if met else None
            if last_seen is not None and test == "pass":
                age = (proof_today - last_seen).days
                if age > PROOF_DAYS:
                    stale, unused = True, age
                else:
                    state, unused = IN_USE, 0
                    if self._at_target(item.initiative):
                        state = MET
        late = 0
        if today > item.due_on and LEVEL[state] < LEVEL[SHIPPED]:
            late = (today - item.due_on).days
        idle = (
            item.linked
            and not item.ticket_open
            and not item.in_flight
            and LEVEL[state] < LEVEL[SHIPPED]
        )
        return ItemState(state, late, unused, stale, brief_word, test, last_seen, item.linked, idle)

    def planning_parts(self, item: Item) -> list[str]:
        """Parts 1 to 5 of the work packet. They never depend on the item's state."""
        today = self.today
        approved = item.brief.approved_on is not None and item.brief.approved_on <= today
        talks = item.conversations
        held = [c for c in talks if c.held_on is not None and c.held_on <= today]
        soon = any(c.planned_on and (c.planned_on - today).days <= TALK_DAYS for c in talks)
        conversations = (
            READY if talks and len(held) == len(talks) else WAITING if held or soon else MISSING
        )
        if self._reached(item.requirements.get("approved_at")):
            requirements = READY
        elif item.requirements.get("requirements") or held:
            requirements = WAITING
        else:
            requirements = MISSING
        conditions = READY if approved else WAITING if item.brief.status else MISSING
        builds_on = READY if approved else WAITING if item.brief.builds_on else MISSING
        if self._reached(item.setup.get("ready_at")):
            setup = READY
        else:
            setup = WAITING if any(item.setup.values()) else MISSING
        return [conversations, requirements, conditions, builds_on, setup]

    def _reached(self, value: object) -> bool:
        """A stored date that is today or earlier."""
        try:
            return date.fromisoformat(str(value)[:10]) <= self.today
        except ValueError:
            return False

    def parts(self, key: str) -> list[str]:
        """All eight parts, each ``ready``, ``waiting`` or ``missing``."""
        item, z = self.all_items[key], self.state(key)
        steps = READY if z.shipped else WAITING if z.state == BUILDING else MISSING
        test = READY if z.test == "pass" else WAITING if z.shipped else MISSING
        proof = READY if z.live else WAITING if z.shipped else MISSING
        return [*self.planning_parts(item), steps, test, proof]

    def owner_of(self, key: str) -> str:
        item = self.all_items[key]
        if item.owner:
            return item.owner
        ini = self.measures.get(item.initiative)
        return ini.owner if ini else ""

    def next_action(self, key: str) -> dict:
        """The one next thing to do, and who does it."""
        item, z, today = self.all_items[key], self.state(key), self.today
        owner = self.owner_of(key)
        talk = next((c for c in item.conversations if not (c.held_on and c.held_on <= today)), None)

        def act(text: str, by: str, tone: str = "ink") -> dict:
            return {"text": text, "by": by, "tone": tone}

        leader = self.leader or "The leader"
        if not owner and not z.live:
            return act("Assign an owner", leader, "amber")
        if z.shipped:
            if z.live:
                return act("Nothing: it is in daily use", "Automatic", "muted")
            if z.stale:
                return act("Find out why staff stopped using it", owner, "amber")
            if z.test == "fail":
                return act("Send it back to Building. The user test failed.", owner, "amber")
            if z.test == "run":
                return act("Run the user test", owner, "amber")
            return act("Ask for the rollout", owner, "amber")
        if z.brief == "new_system":
            what = item.brief.proposes or "the new system"
            return act(f"Approve {what}, or name an existing one", leader, "amber")
        if z.brief != "approved":
            if talk:
                text = f"Hold the conversation with the {talk.role}"
                due = talk.planned_on is not None and talk.planned_on <= today
                if z.brief == "none" and talk.planned_on and talk.planned_on > today:
                    text += f", planned for {self.day(talk.planned_on)}"
                return act(text, owner, "amber" if due else "ink")
            if z.brief == "waiting":
                return act("Approve the brief", owner, "amber")
            if z.late_days:
                return act("Finish the brief", owner, "amber")
            return act("Nothing: agents are drafting the brief", "Agents", "muted")
        if z.late_days:
            what = (
                "Move the date, cut scope or add a box"
                if z.state == BUILDING
                else "Start the build or move the date"
            )
            return act(what, owner, "red")
        if z.state == BUILDING:
            return act("Nothing: agents are building", "Agents", "muted")
        missing = [PART_NAMES[i].lower() for i, p in enumerate(self.parts(key)[:5]) if p != READY]
        if missing:
            return act(f"Finish {missing[0]}", owner, "ink")
        return act("Start the build", owner, "ink")

    # ── forecasts and conflicts ───────────────────────────────────────

    def forecast(self, key: str, _seen: frozenset[str] = frozenset()) -> date:
        """The day it ships: done already, 14 days out when late, else its date.

        It never ships before what it needs, and follows a slipped need by a week.
        """
        found = self._forecasts.get(key)
        if found is not None:
            return found
        item, z = self.all_items[key], self.state(key)
        if z.shipped and item.shipped_on:
            out = item.shipped_on
        else:
            out = self.today + timedelta(days=SLIP_DAYS) if z.late_days else item.due_on
            for need in self.needs_of.get(key, ()):
                other = need.source
                if other in _seen or self.state(other).shipped:
                    continue
                when = self.forecast(other, _seen | {key})
                slipped = when > self.all_items[other].due_on
                out = max(out, when + timedelta(days=FOLLOW_DAYS if slipped else 0))
        self._forecasts[key] = out
        return out

    def conflicts(self) -> list[dict]:
        """Something due before the thing it needs. Gone once either side ships."""
        out = []
        for need in self.needs:
            a, b = self.all_items[need.source], self.all_items[need.target]
            if (
                need.target in self.items
                and a.due_on > b.due_on
                and not self.state(a.key).shipped
                and not self.state(b.key).shipped
            ):
                text = f"due {self.date_text(b)}, before {a.title}"
                out.append({"item": b.key, "text": text})
        for note in self.conflict_notes:
            if note.item not in self.items or self.state(note.item).shipped:
                continue
            if note.until is None or self.today <= note.until:
                out.append({"item": note.item, "text": note.text})
        return out

    # ── measures and verdicts ─────────────────────────────────────────

    def measure(self, key: str) -> dict | None:
        """The measure today: value, progress and the expected value on the straight line.

        ``None`` when the initiative has no measure. ``value`` is ``None`` when
        nothing was recorded yet.
        """
        ini = self.measures.get(key)
        if ini is None or ini.measure is None:
            return None
        m = ini.measure
        known = [v for on, v in sorted(m.values) if on <= self.today]
        out = {
            "name": m.name,
            "unit": m.unit,
            "source": m.source,
            "start": m.start,
            "target": m.target,
            "value": known[-1] if known else None,
            "value_on": max((on for on, _ in m.values if on <= self.today), default=None),
            "started": ini.starts_on is None or self.today >= ini.starts_on,
            "progress": None,
            "expected": None,
            "expected_progress": None,
        }
        span = m.target - m.start
        if ini.starts_on and ini.ends_on and span and out["started"]:
            days = max(1, (ini.ends_on - ini.starts_on).days)
            share = min(1.0, max(0.0, (self.today - ini.starts_on).days / days))
            out["expected"] = m.start + span * share
            out["expected_progress"] = share
        if known and span:
            out["progress"] = (known[-1] - m.start) / span
        return out

    def expected_on(self, key: str, day: date) -> float | None:
        """The straight line from the start value to the target, on ``day``."""
        ini = self.measures.get(key)
        if ini is None or ini.measure is None or not (ini.starts_on and ini.ends_on):
            return None
        days = max(1, (ini.ends_on - ini.starts_on).days)
        share = min(1.0, max(0.0, (day - ini.starts_on).days / days))
        return ini.measure.start + (ini.measure.target - ini.measure.start) * share

    def _at_target(self, key: str) -> bool:
        q = self.measure(key)
        return bool(q and q["started"] and q["progress"] is not None and q["progress"] >= 1)

    def target(self, key: str) -> Verdict:
        """The outcome verdict of an initiative, or the worst below a parent."""
        if self.children.get(key):
            return self._worst_target(self.leaves(key))
        q = self.measure(key)
        if q is None:
            return _target("No measure", "nothing proves the goal")
        if not q["started"]:
            return _target("Not started", f"measured from {self.day(self.measures[key].starts_on)}")
        if q["value"] is None:
            return _target("No measure", "no value recorded")
        unit = q["unit"]
        if q["progress"] is not None and q["progress"] >= 1:
            return _target(
                "Target met",
                f"{amount(q['value'], unit)} now, target {amount(q['target'], unit)}",
            )
        if q["expected"] is None:
            return _target("On target", f"{amount(q['value'], unit)} now")
        fact = f"{amount(q['value'], unit)} now, {amount(q['expected'], unit)} expected"
        below = (q["progress"] or 0.0) < BELOW_SHARE * q["expected_progress"]
        return _target("Below target" if below else "On target", fact)

    def pace(self, keys: list[str], extra: str = "") -> Verdict:
        """The track verdict of a set of items."""
        states = [self.state(k) for k in keys]
        late = [z.late_days for z in states if z.late_days]
        unused = [z.unused_days for z in states if z.unused_days > UNUSED_DAYS]
        late_fact = ""
        if late:
            up_to = "up to " if len(late) > 1 else ""
            late_fact = f"{len(late)} late, {up_to}{plural(max(late), 'day')}"
        if late and max(late) > OFF_TRACK_DAYS:
            return _track("Off track", late_fact)
        if extra:
            return _track("Off track", extra)
        if late:
            return _track("Behind", late_fact)
        if unused:
            up_to = "up to " if len(unused) > 1 else ""
            return _track("Behind", f"{len(unused)} unused, {up_to}{max(unused)} days")
        if not keys:
            return _track("Not started", "no dated steps")
        due = [k for k in keys if self.all_items[k].due_on <= self.today]
        if not due:
            first = min((self.all_items[k] for k in keys), key=lambda o: o.due_on)
            started = any(LEVEL[z.state] > LEVEL[BRIEFED] for z in states)
            return _track(
                "On track" if started else "Not started", f"first due {self.date_text(first)}"
            )
        shipped = sum(1 for k in due if self.state(k).shipped)
        if shipped < len(due):
            # Nothing is late here, so what has not shipped is due today.
            today = f"{len(due) - shipped} due today"
            return _track("On track", f"{shipped} of {len(due)} due shipped, {today}")
        if len(due) == len(keys):
            return _track("On track", f"all {len(due)} shipped")
        return _track("On track", f"{shipped} of {len(due)} due shipped")

    def next_milestone(self) -> Milestone | None:
        dated = [m for m in self.milestones if m.due_on]
        return next(
            (m for m in dated if (m.due_on or date.min) >= self.today), dated[-1] if dated else None
        )

    def _by_date(self, items: Iterable[Item]) -> list[str]:
        return [o.key for o in sorted(items, key=lambda o: (o.due_on, o.order, o.key))]

    def items_of(self, key: str) -> list[str]:
        """Item keys of an initiative and everything below it, by date."""
        keys = {key, *self._descendants(key)}
        return self._by_date(o for o in self.items.values() if o.initiative in keys)

    def own_items(self, key: str) -> list[str]:
        """Item keys held by this initiative itself, by date."""
        return self._by_date(o for o in self.items.values() if o.initiative == key)

    def _own_counted(self, key: str) -> list[str]:
        keys = self.own_items(key)
        return [k for k in keys if self.items[k].kind == CHECKPOINT] or keys

    def counted(self, key: str) -> list[str]:
        """The steps every total and verdict of an initiative counts.

        For it and each initiative below it: its checkpoints, or its
        deliverables when it has no checkpoint.
        """
        found = [k for i in (key, *self._descendants(key)) for k in self._own_counted(i)]
        return self._by_date(self.items[k] for k in found)

    def next_checkpoint(self, keys: list[str]) -> str | None:
        """The first of ``keys`` still to ship that is due today or later."""
        open_keys = [
            k for k in keys if self.items[k].due_on >= self.today and not self.state(k).shipped
        ]
        return min(open_keys, key=lambda k: self.items[k].due_on, default=None)

    def _latest_forecast(self, keys: Iterable[str]) -> date | None:
        """The day a milestone's open deliverables among ``keys`` are all shipped."""
        return max((self.forecast(k) for k in keys if not self.state(k).shipped), default=None)

    def _own_track(self, key: str) -> Verdict:
        extra = ""
        mine = set(self.own_items(key))
        upcoming = self.next_milestone()
        # A passed milestone counts until what it waits for has shipped.
        for ms in self.milestones:
            if not ms.due_on or not upcoming or ms.due_on > (upcoming.due_on or date.min):
                continue
            latest = self._latest_forecast(k for k in self.deliverables(ms.key) if k in mine)
            if latest and latest > ms.due_on:
                extra = f"moves {ms.key} to {self.day(latest)}"
                break
        return self.pace(self._own_counted(key), extra)

    def track(self, key: str) -> Verdict:
        """The pace verdict of an initiative, or the worst below a parent.

        A parent's own steps count beside its initiatives, so they are never hidden.
        """
        if not self.children.get(key):
            return self._own_track(key)
        below = [(k, self.track(k)) for k in self.leaves(key)]
        own = [
            (k, self._own_track(k))
            for k in (key, *self._descendants(key))
            if self.children.get(k) and self.own_items(k)
        ]
        return self._worst(below, own, track=True)

    def _descendants(self, key: str) -> list[str]:
        out: list[str] = []
        for child in self.children.get(key, ()):
            out += [child, *self._descendants(child)]
        return out

    def leaves(self, key: str) -> list[str]:
        return [k for k in self._descendants(key) if not self.children.get(k)]

    def _worst(
        self,
        below: list[tuple[str, Verdict]],
        own: Sequence[tuple[str, Verdict]] = (),
        *,
        track: bool,
    ) -> Verdict:
        """A parent shows its worst child and names it."""

        def first_due(k: str) -> date:
            return min((self.items[i].due_on for i in self.items_of(k)), default=date.max)

        found = sorted([*below, *own], key=lambda p: (-p[1].rank, first_due(p[0])))
        key, worst = found[0]
        total = plural(len(below), SUB)
        if track and worst.rank < 2:
            count = sum(1 for _, v in below if v.rank)
            if not worst.rank or not count:
                return worst
            share = f"all {total}" if count == len(below) else f"{count} of {total}"
            return _track(worst.word, share)
        if not track and worst.rank == 0:
            return _target(worst.word, f"all {total}")
        same = sum(1 for _, v in found if v.word == worst.word)
        fact = self.initiatives[key].name
        if same > 1:
            fact += f" +{same - 1}"
        elif track:
            fact += ", " + worst.fact.split(",")[0].split(" to ")[0]
        return Verdict(worst.word, fact, worst.rank)

    def _worst_target(self, keys: list[str]) -> Verdict:
        return self._worst([(k, self.target(k)) for k in keys], track=False)

    # ── milestones ────────────────────────────────────────────────────

    def deliverables(self, milestone: str) -> list[str]:
        return [
            o.key for o in self.items.values() if o.milestone == milestone and o.kind == DELIVERABLE
        ]

    def milestone(self, key: str) -> dict:
        ms = next(m for m in self.milestones if m.key == key)
        keys = self.deliverables(key)
        states = [self.state(k) for k in keys]
        open_keys = [k for k in keys if not self.state(k).shipped]
        forecast = None
        if ms.due_on and keys:
            forecast = self._latest_forecast(open_keys) or max(
                self.items[k].shipped_on or ms.due_on for k in keys
            )
        extra = ""
        if forecast and ms.due_on and open_keys and forecast > ms.due_on:
            days = (forecast - ms.due_on).days
            extra = f"forecast {plural(days, 'day')} past {self.day(ms.due_on)}"
        initiatives = list(dict.fromkeys(self.items[k].initiative for k in keys))
        target = (
            self._worst_target(initiatives)
            if initiatives
            else _target("No measure", "nothing proves the goal")
        )
        return {
            "milestone": ms,
            "items": keys,
            "in_use": sum(1 for z in states if z.live),
            "late": sum(1 for z in states if z.late_days),
            "forecast": forecast,
            "track": self.pace(keys, extra),
            "target": target,
        }

    def chain(self, milestone: str) -> list[str]:
        """The path that decides a milestone's date, earliest first."""
        open_keys = [k for k in self.deliverables(milestone) if not self.state(k).shipped]
        if not open_keys:
            return []

        def unshipped(key: str) -> list[str]:
            return [
                n.source for n in self.needs_of.get(key, ()) if not self.state(n.source).shipped
            ]

        depths: dict[str, int] = {}

        def depth(key: str, seen: frozenset[str] = frozenset()) -> int:
            if key not in depths:
                below = [depth(k, seen | {key}) for k in unshipped(key) if k not in seen]
                depths[key] = 1 + max(below, default=0)
            return depths[key]

        current = max(open_keys, key=lambda k: (self.forecast(k), depth(k)))
        path = [current]
        while True:
            nxt = [k for k in unshipped(current) if k not in path]
            if not nxt:
                return path
            current = max(nxt, key=self.forecast)
            path.insert(0, current)

    # ── lists ─────────────────────────────────────────────────────────

    def coming(self, person: str = "") -> list[str]:
        """Unshipped items due from today through the next seven days."""
        horizon = self.today + timedelta(days=WEEK_DAYS)
        found = (
            o
            for o in self.items.values()
            if self.today <= o.due_on <= horizon
            and not self.state(o.key).shipped
            and (not person or self.owner_of(o.key).casefold() == person.casefold())
        )
        return self._by_date(found)

    def shipped_this_week(self, keys: Iterable[str]) -> list[str]:
        """Those of ``keys`` shipped in the last seven days, today included."""
        since = self.today - timedelta(days=WEEK_DAYS)
        return [
            k for k in keys if self.state(k).shipped and since < (self.items[k].shipped_on or since)
        ]

    def unused(self, key: str) -> bool:
        return self.state(key).unused_days > UNUSED_DAYS

    def unowned_ready(self) -> list[str]:
        """Items nobody owns that have not shipped and wait for nothing."""
        return [
            k
            for k in self.items
            if not self.owner_of(k)
            and not self.state(k).shipped
            and all(self.state(n.source).shipped for n in self.needs_of.get(k, []))
        ]

    # ── Needs you ─────────────────────────────────────────────────────

    def needs_you(self, person: str = "") -> list[dict]:
        """The one list behind both the count and the rows, most urgent first."""
        rows = self._urgent_rows() if self.started else self._launch_rows()
        if person:
            rows = [r for r in rows if r.get("owner", "").casefold() == person.casefold()]
        return rows

    def _row(self, kind: str, title: str, *, days: int | None = None, **extra) -> dict:
        return {"type": kind, "title": title, "age_days": days, **extra}

    def _item_row(self, kind: str, key: str, detail: str, **extra) -> dict:
        item = self.items[key]
        return self._row(
            kind,
            item.title,
            detail=detail,
            owner=self.owner_of(key),
            item=key,
            initiative=item.initiative,
            **extra,
        )

    def leaf_initiatives(self) -> list[Initiative]:
        return [i for i in self.initiatives.values() if not self.children.get(i.key)]

    def _launch_rows(self) -> list[dict]:
        """Before the first day: what must be settled before anything can run."""
        rows: list[dict] = []
        leaves = self.leaf_initiatives()
        parents = [i for i in self.initiatives.values() if self.children.get(i.key)]
        unshipped = [o for o in self.items.values() if not self.state(o.key).shipped]
        deliverables = [o for o in unshipped if o.kind == DELIVERABLE]

        def add(kind: str, n: int, title: str, detail: str = "") -> None:
            if n:
                rows.append(self._row(kind, title, detail=detail, owner=""))

        n = sum(1 for i in leaves if not i.owner) + sum(
            1 for i in parents if i.parent and not i.owner
        )
        add("Owners", n, f"Assign an owner to {plural(n, SUB)}")
        n = sum(1 for i in parents if not i.parent and not i.owner)
        add("Owners", n, f"Name a sponsor for {plural(n, TOP)}")
        n = sum(1 for i in leaves if i.measure is None)
        add("Measures", n, f"Define a measure for {plural(n, 'goal')}")
        n = sum(1 for o in deliverables if o.brief.status in ("", "sent_back"))
        add("Briefs", n, f"Write a brief for {plural(n, 'deliverable')}", "needed before building")
        n = sum(1 for o in deliverables if not o.brief.proof_check)
        add("Proof", n, f"Define a proof check for {plural(n, 'deliverable')}")
        n = sum(1 for o in unshipped if o.proposed)
        add("Dates", n, f"Agree {plural(n, 'proposed date')}", "marked with a ?")
        for c in self.conflicts():
            rows.append(self._item_row("Conflict", c["item"], c["text"]))
        if unshipped:
            first = min(unshipped, key=lambda o: (o.due_on, o.order))
            ini = self.initiatives.get(first.initiative)
            rows.append(
                self._row(
                    "First due",
                    first.title,
                    days=(first.due_on - self.today).days,
                    detail=f"{ini.name if ini else ''}, {self.date_text(first)}",
                    owner=self.owner_of(first.key),
                    item=first.key,
                )
            )
        return rows

    def _urgent_rows(self) -> list[dict]:
        today = self.today
        rows: list[dict] = []
        states = [(o, self.state(o.key)) for o in self.items.values()]
        for o, z in sorted(states, key=lambda p: -p[1].late_days):
            if z.late_days:
                detail = f"due {self.date_text(o)}"
                rows.append(self._item_row("Late", o.key, detail, days=z.late_days))
        for ms in self.milestones:
            if ms.due_on and ms.decision_question and not ms.decision_result:
                left = (ms.due_on - today).days
                if left <= DECISION_DAYS:
                    rows.append(
                        self._row(
                            "Decision due",
                            ms.decision_question,
                            days=-left,
                            detail=f"due {self.day(ms.due_on)}",
                            owner=ms.decision_owner,
                            milestone=ms.key,
                        )
                    )
        by_date = sorted(states, key=lambda p: (p[0].due_on, p[0].order))
        for o, z in by_date:
            if z.brief == "new_system" and not z.shipped:
                days = (today - o.brief.drafted_on).days if o.brief.drafted_on else None
                row = self._item_row("New system proposed", o.key, o.brief.proposes, days=days)
                rows.append(row | {"owner": self.leader})
        for c in self.conflicts():
            rows.append(self._item_row("Conflict", c["item"], c["text"]))
        for o, z in by_date:
            talks_held = all(c.held_on and c.held_on <= today for c in o.conversations)
            if z.brief == "waiting" and talks_held and not z.shipped:
                days = (today - o.brief.drafted_on).days if o.brief.drafted_on else None
                rows.append(
                    self._item_row("Brief to approve", o.key, f"due {self.date_text(o)}", days=days)
                )
        for o, z in sorted(states, key=lambda p: -p[1].unused_days):
            failed = z.state == SHIPPED and z.test == "fail"
            if z.unused_days <= UNUSED_DAYS and not failed:
                continue
            if z.stale:
                kind, detail = "Stale proof", f"last seen {self.day(z.last_seen)}"
            elif failed:
                on = max(t.tested_on for t in o.tests if t.tested_on <= today)
                kind, detail = "No proof", f"user test failed {self.day(on)}"
            else:
                if z.last_seen is not None:
                    missing = f"seen in use {self.day(z.last_seen)}, user test not run"
                elif z.test == "pass":
                    missing = "no use recorded yet"
                else:
                    missing = "no use recorded and user test not run"
                kind, detail = "No proof", f"shipped {self.day(o.shipped_on)}, {missing}"
            rows.append(self._item_row(kind, o.key, detail, days=z.unused_days))
        age = (today - self.starts_on).days if self.starts_on else None
        for ini in self.initiatives.values():
            if ini.owner:
                continue
            detail = "nobody is accountable" if ini.parent else f"{TOP}, no sponsor"
            rows.append(
                self._row(
                    "No owner",
                    ini.name,
                    days=age,
                    detail=detail,
                    owner="",
                    initiative=ini.key,
                )
            )
        for ini in self.leaf_initiatives():
            if ini.measure is None:
                rows.append(
                    self._row(
                        "No measure",
                        ini.name,
                        days=age,
                        detail=ini.goal,
                        owner=ini.owner,
                        initiative=ini.key,
                    )
                )
        for o, z in by_date:
            if z.brief != "approved" and o.due_on >= today and not z.shipped:
                open_talks = [c for c in o.conversations if not (c.held_on and c.held_on <= today)]
                talk = next((c for c in open_talks if c.planned_on and c.planned_on <= today), None)
                if talk is None and z.brief == "waiting":
                    # A brief cannot wait on a conversation that has no day.
                    talk = next((c for c in open_talks if c.planned_on is None), None)
                if talk:
                    since = talk.planned_on or o.brief.drafted_on or today
                    rows.append(
                        self._item_row(
                            "Conversation to hold",
                            o.key,
                            f"with the {talk.role}",
                            days=(today - since).days,
                        )
                    )
            if (
                z.state == SHIPPED
                and not z.stale
                and z.unused_days <= UNUSED_DAYS
                and z.test == "run"
            ):
                detail = f"shipped {self.day(o.shipped_on)}"
                rows.append(self._item_row("User test to run", o.key, detail, days=z.unused_days))
        seen: dict[str, int] = {}
        ranked = []
        for i, row in enumerate(rows):
            base, step = URGENCY[row["type"]]
            n = seen[row["type"]] = seen.get(row["type"], -1) + 1
            ranked.append((base + step * n, i, row))
        return [row for _, _, row in sorted(ranked, key=lambda r: r[:2])]


def test_order(test: UserTest) -> tuple[date, float, bool, str, str]:
    """Oldest first; the last one is the verdict. At the same time, a fail is last."""
    return test.tested_on, test.tested_at, not test.passed, test.tester, test.note


def amount(value: float, unit: str) -> str:
    """A measure value with its unit: ``61%``, ``$1.2k``, ``7``."""
    # Fixed point at any size; adding 0.0 turns -0.0 into 0.0.
    number = f"{round(value, 1) + 0.0:.1f}".removesuffix(".0")
    if unit.startswith("$"):
        return f"${number}{unit[1:]}"
    if unit == "%":
        return f"{round(value)}%"
    return number
