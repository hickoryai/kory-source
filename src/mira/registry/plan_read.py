"""The planning graph: tickets, their groups and their decisions, in one read.

A ticket, a decision, and every count of them pass the reader's access check
(``access.visible_sql``). Roadmap states and verdicts come from
``roadmap_read.View`` and ``roadmap_state``; nothing here works one out. Retired
work is not part of the graph.

The window applies to finished tickets only. One that last moved before it is not
sent as a row, and each group it belongs to counts it in ``left_out``. One with
children is still sent as an epic, so no count includes it. A finished ticket with
no known last move is sent. Empty fields are left out of rows.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from functools import cache

from mira.registry import access as _access
from mira.registry import roadmap_inherit, wording
from mira.registry.access import AccessContext, current_policy
from mira.registry.db import RegistryDB
from mira.registry.process_map_read import _LIVE
from mira.registry.provenance import ProvenanceStore
from mira.registry.repository_scope import disabled_repositories, record_visible
from mira.registry.roadmap_read import _CREATED_SQL, View
from mira.registry.roadmap_signals import enabled as signals_enabled
from mira.registry.service import _OPERATIVE_REL, Registry, _work_status_sql, ticket_decisions_sql

# Days of finished work each window keeps; ``None`` keeps all of it.
WINDOWS: dict[str, int | None] = {"30": 30, "90": 90, "365": 365, "all": None}
DEFAULT_WINDOW = "90"
_DAY = 86400
_FINISHED = ("done", "canceled")
# When a ticket last moved. As with ``_CREATED_SQL``, an imported ticket with no
# source time has none: the day the mirror wrote it is not guessed to be it.
_MOVED_SQL = (
    "(CASE WHEN w.source_updated_at > 0 THEN w.source_updated_at "
    "WHEN w.source_system = '' THEN w.updated_at ELSE 0 END)"
)
# The pull request shown for a ticket that has more than one: open before merged
# before closed, then the newest change.
_PULL_RANK = {"open": 2, "merged": 1, "deployed": 1, "closed": 0}
# Ticket keys in one decisions statement; each is bound twice.
_KEY_BATCH = 5000
# Decisions whose list rows are read in one statement.
_ROW_BATCH = 500


def _filled(row: dict) -> dict:
    return {k: v for k, v in row.items() if v not in (None, "", [])}


def _tickets(db: RegistryDB, access: AccessContext | None) -> dict[str, dict]:
    """Every readable ticket by work id. Descriptions are not read."""
    pred, params = _access.visible_sql(access, "w")
    return {
        r[0]: {
            "key": r[1] or r[0].upper(),
            "title": r[2],
            "state": r[3],
            "created": r[4],
            "moved": r[5],
        }
        for r in db.execute(
            f"SELECT w.id, w.ticket, w.title, {_work_status_sql('w.')}, {_CREATED_SQL}, "  # noqa: S608
            f"{_MOVED_SQL} FROM registry_work w WHERE w.status <> 'retired' AND {pred}",
            params,
        )
    }


def _family(db: RegistryDB, tickets: dict[str, dict]) -> tuple[dict[str, str], dict[str, set[str]]]:
    """Child -> the parent its row names, and parent -> all its children. All readable."""
    parents: dict[str, str] = {}
    children: dict[str, set[str]] = {}
    for parent, child in db.execute(
        "SELECT r.source_id, r.target_id FROM registry_relationships r "  # noqa: S608
        f"WHERE r.type = 'parent_of' AND {_OPERATIVE_REL} ORDER BY r.created_at, r.id"
    ):
        if parent in tickets and child in tickets:
            parents.setdefault(child, parent)
            children.setdefault(parent, set()).add(child)
    return parents, children


def _placements(db: RegistryDB) -> list[tuple[str, str, str]]:
    """``(work id, map key, job id)`` of every placed ticket."""
    return db.execute(
        "SELECT l.work_id, m.map_key, n.ext_id FROM map_work_links l "
        "JOIN map_nodes n ON n.id = l.node_id JOIN map_maps m ON m.id = l.map_id "
        "WHERE l.state = 'placed' ORDER BY m.map_key, n.ext_id"
    )


def _free_aliases(db: RegistryDB, tickets: dict[str, dict]) -> set[str]:
    """The ticket keys in lower case that stand for their ticket in a ``records``
    link: those that no stored work item has as its id."""
    aliases = sorted({t["key"].lower() for t in tickets.values()} - tickets.keys())
    owned: set[str] = set()  # by a work item the graph does not read under that id
    for start in range(0, len(aliases), _KEY_BATCH):
        batch = aliases[start : start + _KEY_BATCH]
        marks = ", ".join("?" for _ in batch)
        owned |= {
            r[0]
            for r in db.execute(
                f"SELECT w.id FROM registry_work w WHERE w.id IN ({marks})",  # noqa: S608
                batch,
            )
        }
    return set(aliases) - owned


def _decisions(
    db: RegistryDB, access: AccessContext | None, tickets: dict[str, dict], free: set[str]
) -> dict[str, dict[str, float]]:
    """Work id -> its readable live decisions, each with the time it last changed.

    A decision belongs to a ticket under ``ticket_decisions_sql``: its ``ticket``
    field in any case, or a ``records`` link from the ticket that is in force. A
    link's source is the work item with that id, and counts for that item alone.
    A key in lower case stands for its ticket only when no stored work item has
    that id. Ids only: a decision's wording is read where its own rules apply to it.
    """
    pred, params = _access.visible_sql(access, "d")
    works: dict[str, list[str]] = {}  # ticket key -> work ids
    for work, t in tickets.items():
        works.setdefault(t["key"].upper(), []).append(work)
    keys = sorted(works)
    found: dict[str, dict[str, float]] = {}  # work id -> decision id -> changed
    for start in range(0, len(keys), _KEY_BATCH):
        batch = keys[start : start + _KEY_BATCH]
        belongs = ticket_decisions_sql(batch, operative=True)
        assert belongs  # a batch holds at least one key
        matches, bound = belongs
        # Link source -> the work ids it counts for.
        sources = {key.lower(): works[key] for key in batch if key.lower() in free}
        sources.update({work: [work] for key in batch for work in works[key]})
        # The shared rule already matches links from a key in lower case.
        own = sorted(sources.keys() - {key.lower() for key in batch})
        if own:
            marks = ", ".join("?" for _ in own)
            matches = (
                f"({matches} OR id IN (SELECT r.target_id FROM registry_relationships r "  # noqa: S608
                f"WHERE r.type = 'records' AND r.source_id IN ({marks}) AND {_OPERATIVE_REL}))"
            )
            bound = [*bound, *own]
        readable = {
            r[0]: (r[1].upper(), r[2])
            for r in db.execute(
                "SELECT d.id, d.ticket, d.updated_at FROM registry_decisions d "  # noqa: S608
                f"WHERE d.status IN ({_LIVE}) AND {matches} AND {pred}",
                [*bound, *params],
            )
        }
        for decision, (key, changed) in readable.items():
            for work in works.get(key, ()):
                found.setdefault(work, {})[decision] = changed
        marks = ", ".join("?" for _ in sources)
        for source, decision in db.execute(
            "SELECT r.source_id, r.target_id FROM registry_relationships r "  # noqa: S608
            f"WHERE r.type = 'records' AND {_OPERATIVE_REL} AND r.source_id IN ({marks})",
            list(sources),
        ):
            if decision in readable:
                for work in sources[source]:
                    found.setdefault(work, {})[decision] = readable[decision][1]
    return found


def _linked(
    db: RegistryDB,
    access: AccessContext,
    tickets: dict[str, dict],
    free: set[str],
    decision: str,
) -> str:
    """The row ``ref`` a link to ``decision`` opens. Empty when there is none, when
    a key alone would name two rows, or when the reader may not read the decision.

    A row that records it under its own id comes first, then one that records it
    under its key in lower case, where ``free`` lets that key stand for one row.
    Where the decision names a ticket, only a row with that key is taken, and none
    when a retired item of that key records it. The name alone is taken only when
    every recording source is accounted for. A link from a work item the reader
    cannot open counts as absent.
    """
    pred, params = _access.visible_sql(access, "d")
    found = db.execute(
        f"SELECT d.ticket FROM registry_decisions d WHERE d.id = ? AND {pred}",  # noqa: S608
        [decision, *params],
    )
    if not found:
        return ""
    key = (found[0][0] or "").upper()
    sources = [
        r[0]
        for r in db.execute(
            "SELECT r.source_id FROM registry_relationships r "  # noqa: S608
            f"WHERE r.type = 'records' AND r.target_id = ? AND {_OPERATIVE_REL} "
            "ORDER BY r.created_at, r.id",
            [decision],
        )
    ]
    by_alias: dict[str, list[str]] = {}
    for work, t in tickets.items():
        if t["key"].lower() in free:
            by_alias.setdefault(t["key"].lower(), []).append(work)

    def named(works: Iterable[str]) -> list[str]:
        return [w for w in works if not key or tickets[w]["key"].upper() == key]

    stored: dict[str, str] = {}  # source that is no row -> the key of its item
    hidden: set[str] = set()  # work items the reader cannot open
    if key:
        # A retired item is not a row, and still says which ticket it is.
        readable, bound = _access.visible_sql(access, "w")
        outside = [s for s in dict.fromkeys(sources) if s not in tickets]
        for start in range(0, len(outside), _KEY_BATCH):
            batch = outside[start : start + _KEY_BATCH]
            marks = ", ".join("?" for _ in batch)
            for work, ticket, opens in db.execute(
                f"SELECT w.id, w.ticket, CASE WHEN {readable} THEN 1 ELSE 0 END "  # noqa: S608
                f"FROM registry_work w WHERE w.id IN ({marks})",
                [*bound, *batch],
            ):
                if opens:
                    stored[work] = (ticket or work).upper()
                else:
                    hidden.add(work)
        if key in stored.values():
            return ""
    recorded = named(s for s in sources if s in tickets) or named(
        by_alias[s][0] for s in sources if len(by_alias.get(s, ())) == 1
    )
    if key and not recorded and {*tickets, *by_alias, *stored, *hidden}.issuperset(sources):
        rows = named(tickets)
        recorded = rows if len(rows) == 1 else []
    return tickets[recorded[0]]["ref"] if recorded else ""


_ROW_FIELDS = (
    "id",
    "author_kind",
    "author",
    "authority_tier",
    "created_at",
    "source_created_at",
    "source_system",
    "source_id",
    "model",
)


def _name_rows(tickets: dict[str, dict]) -> None:
    """Give each ticket the ``ref`` its rows are told apart by: its key, or its work
    id when another readable work item has the same key or uses that key as its ref."""
    seen = Counter(t["key"].upper() for t in tickets.values())
    by_key: dict[str, str] = {}  # unshared key -> its work id
    moving: list[str] = []  # work ids that become refs
    for work, t in tickets.items():
        t["ref"] = t["key"]
        if seen[t["key"].upper()] > 1:
            moving.append(work)
        else:
            by_key[t["key"]] = work
    while moving:
        work = moving.pop()
        tickets[work]["ref"] = work
        if work in by_key:  # another row's key is this id, so that row moves too
            moving.append(by_key.pop(work))


def _by_ticket(
    decisions: dict[str, dict[str, float]], tickets: dict[str, dict], sent: Iterable[str]
) -> dict[str, list[str]]:
    """Row ``ref`` -> the decisions of each work item that is sent, newest first."""
    held = {tickets[work]["ref"]: decisions[work] for work in sent if work in decisions}
    return {ref: sorted(ids, key=lambda i: (-ids[i], i)) for ref, ids in sorted(held.items())}


def _decision_rows(
    db: RegistryDB, access: AccessContext, viewer: wording.Viewer, ids: list[str]
) -> dict[str, dict]:
    """Decision id -> what a list shows of it: its title as ``viewer`` may read it,
    whether that is a written plain title, and who decided it and when. ``ids``
    have passed the access check."""
    titles = wording.shown_titles(db, ids, viewer)
    provenance = ProvenanceStore(Registry(db))
    out: dict[str, dict] = {}
    for start in range(0, len(ids), _ROW_BATCH):
        batch = ids[start : start + _ROW_BATCH]
        marks = ", ".join("?" for _ in batch)
        found = [
            dict(zip(_ROW_FIELDS, r, strict=True))
            for r in db.execute(
                f"SELECT {', '.join(_ROW_FIELDS)} FROM registry_decisions "  # noqa: S608
                f"WHERE id IN ({marks})",
                batch,
            )
        ]
        agents = provenance.agent_summaries(found, access)
        for row in found:
            decision = row["id"]
            title, written = titles[decision]
            out[decision] = _filled(
                {
                    "plain_title": title,
                    "author_kind": row["author_kind"],
                    "author": row["author"],
                    "authority_tier": row["authority_tier"],
                    "agent_attribution": agents.get(decision),
                    "created_at": row["created_at"],
                    "source_created_at": row["source_created_at"] or None,
                }
            ) | {"plain_title_written": written}
    return out


def _pulls(db: RegistryDB, access: AccessContext, tickets: dict[str, dict]) -> dict[str, dict]:
    """Work id -> one pull request, under the Roadmap's rules for showing one.

    Only pull requests that name a ticket of the graph are read, with all the work
    each one names. None from a switched-off repository, none that also names work the reader may
    not see, and under a corpus policy none at all for a reader outside the corpus.
    """
    if not tickets or not signals_enabled():
        return {}
    if current_policy() is not None and not access.has_corpus:
        return {}
    named: dict[tuple[str, int], set[str]] = {}
    found: dict[tuple[str, int], tuple[str, str, float]] = {}
    readable, bound = _access.visible_sql(access, "w")
    for work, repo, number, url, state, deployed_at, updated_at in db.execute(
        "SELECT f.ref, p.repo, p.pr_number, p.url, p.state, p.deployed_at, p.updated_at "  # noqa: S608
        "FROM roadmap_pr_refs f JOIN roadmap_pull_requests p "
        "ON p.repo = f.repo AND p.pr_number = f.pr_number "
        "WHERE f.kind = 'work' AND p.confirmed = 1 AND p.state <> 'fork' "
        "AND (f.repo, f.pr_number) IN (SELECT c.repo, c.pr_number FROM roadmap_pr_refs c "
        "JOIN registry_work w ON w.id = c.ref "
        f"WHERE c.kind = 'work' AND w.status <> 'retired' AND {readable})",
        bound,
    ):
        named.setdefault((repo, number), set()).add(work)
        if state == "merged" and deployed_at:
            state = "deployed"
        found[repo, number] = (url, state, updated_at)
    # A named ticket that exists and is not readable hides its pull request.
    unread = sorted(set().union(*named.values()) - tickets.keys()) if named else []
    hidden: set[str] = set()
    if unread:
        pred, params = _access.visible_sql(access, "w")
        for start in range(0, len(unread), 500):
            batch = unread[start : start + 500]
            marks = ", ".join("?" for _ in batch)
            hidden |= {
                r[0]
                for r in db.execute(
                    f"SELECT w.id FROM registry_work w WHERE w.id IN ({marks}) "  # noqa: S608
                    f"AND NOT ({pred})",
                    [*batch, *params],
                )
            }
    disabled = disabled_repositories()
    best: dict[str, tuple[tuple, dict]] = {}
    for (repo, number), (url, state, updated_at) in found.items():
        works = named[repo, number]
        if works & hidden or not record_visible(
            {"repo": repo, "repo_platform": "github"}, disabled
        ):
            continue
        rank = (_PULL_RANK.get(state, 0), updated_at, repo, number)
        for work in works:
            if work not in best or rank > best[work][0]:
                best[work] = (rank, {"url": url, "state": state})
    return {work: pull for work, (_, pull) in best.items()}


class _Counts:
    """Which tickets the window left out, and how many of them a group holds."""

    def __init__(self, left: set[str]) -> None:
        self.left = left

    def of(self, works: Iterable[str]) -> int:
        return len(self.left.intersection(works))


def _maps(
    db: RegistryDB,
    placed: dict[tuple[str, str], set[str]],
    counts: _Counts,
    decisions_of,
) -> list[dict]:
    by_map: dict[str, dict[str, dict]] = {}
    for r in db.execute(
        "SELECT map_id, id, node_kind, ext_id, parent_id, title, group_name FROM map_nodes "
        "ORDER BY group_order, sort_order, ext_id"
    ):
        by_map.setdefault(r[0], {})[r[1]] = {
            "kind": r[2],
            "ext": r[3],
            "parent": r[4],
            "title": r[5],
            "group": r[6],
        }
    out = []
    for map_id, key, name in db.execute(
        "SELECT id, map_key, name FROM map_maps ORDER BY name, map_key"
    ):
        nodes = by_map.get(map_id, {})
        jobs: list[dict] = []
        under: dict[str, set[str]] = {}
        for node in nodes.values():
            if node["kind"] != "job":
                continue
            activity, above = "", nodes.get(node["parent"])
            if above and above["kind"] == "activity":
                activity, above = above["title"], nodes.get(above["parent"])
            works = placed.get((key, node["ext"]), set())
            if above:
                under.setdefault(above["ext"], set()).update(works)
            jobs.append(
                _filled(
                    {
                        "id": f"{key}/{node['ext']}",
                        "process": above["ext"] if above else "",
                        "activity": activity,
                        "title": node["title"],
                    }
                )
                | {"decisions": len(decisions_of(works)), "left_out": counts.of(works)}
            )
        processes = [
            _filled({"id": n["ext"], "title": n["title"], "group": n["group"]})
            | {"left_out": counts.of(under.get(n["ext"], ()))}
            for n in nodes.values()
            if n["kind"] == "process"
        ]
        out.append({"key": key, "name": name, "processes": processes, "jobs": jobs})
    return out


def _roadmaps(
    db: RegistryDB,
    now: float,
    access: AccessContext,
    counts: _Counts,
    held: dict[str, list[str]],
) -> list[dict]:
    """Each roadmap's initiatives and items. ``held`` is filled: work id -> item refs."""
    out = []
    marked = cache(lambda: roadmap_inherit.marked_work(db))  # one body scan for all
    for (key,) in db.execute("SELECT roadmap_key FROM roadmap_roadmaps ORDER BY name, roadmap_key"):
        view = View(db, key, now, marked)
        rm = view.rm

        def jobs(row_id: str, view: View = view) -> list[str]:
            return [f"{m}/{j}" for m, j in view.links.get(row_id, [])]

        items = []
        for item_key, item in rm.items.items():
            ref = f"{key}/{item_key}"
            for work in view.work[item_key]:
                held.setdefault(work, []).append(ref)
            z = rm.state(item_key)
            items.append(
                _filled(
                    {
                        "key": ref,
                        "initiative": item.initiative,
                        "title": item.title,
                        "kind": item.kind,
                        "state": z.state,
                        "word": z.word,
                        "late_days": z.late_days or None,
                        "idle": z.idle or None,
                        "unlinked": None if z.linked else True,
                        "date": item.due_on.isoformat(),
                        "milestone": item.milestone,
                        "jobs": jobs(view.item_ids[item_key]),
                    }
                )
                | {"left_out": counts.of(view.work[item_key])}
            )
        initiatives = [
            _filled(
                {
                    "key": ini_key,
                    "name": ini.name,
                    "parent": ini.parent,
                    "track": rm.track(ini_key).as_dict(),
                    "target": rm.target(ini_key).as_dict(),
                    "jobs": jobs(view.initiative_ids[ini_key]),
                }
            )
            | {"left_out": counts.of(w for k in rm.items_of(ini_key) for w in view.work[k])}
            for ini_key, ini in rm.initiatives.items()
        ]
        block = {"key": key, "name": view.name, "initiatives": initiatives, "items": items}
        out.append(view.readable_text(block, access))
    return out


def graph(
    db: RegistryDB,
    now: float,
    access: AccessContext,
    viewer: wording.Viewer,
    window: str = DEFAULT_WINDOW,
    decision: str = "",
) -> dict:
    """The whole graph as ``viewer`` may read it. Run it in one snapshot transaction."""
    days = WINDOWS[window]
    tickets = _tickets(db, access)
    _name_rows(tickets)
    since = None if days is None else now - days * _DAY
    old = {
        work
        for work, t in tickets.items()
        if since is not None and t["state"] in _FINISHED and 0 < t["moved"] < since
    }
    parents, children = _family(db, tickets)
    # An old ticket with children is still sent, as an epic, so it is not left out.
    left = old - children.keys()
    counts = _Counts(left)

    placed: dict[tuple[str, str], set[str]] = {}
    jobs_of: dict[str, list[str]] = {}
    for work, map_key, job in _placements(db):
        if work in tickets:
            placed.setdefault((map_key, job), set()).add(work)
            jobs_of.setdefault(work, []).append(f"{map_key}/{job}")
    free = _free_aliases(db, tickets)
    decisions = _decisions(db, access, tickets, free)

    def decisions_of(works: Iterable[str]) -> set[str]:
        return {d for w in works for d in decisions.get(w, ())}

    items_of: dict[str, list[str]] = {}
    roadmaps = _roadmaps(db, now, access, counts, items_of)
    pulls = _pulls(db, access, tickets)

    sent = sorted(tickets.keys() - old)
    # A title gets the wording rules the Work page applies to it.
    titled = [
        {"kind": "work", "id": w, "title": tickets[w]["title"]} for w in sorted({*sent, *children})
    ]
    titles = {r["id"]: r["title"] for r in wording.present(db, titled, viewer)}

    def named(work: str) -> dict:
        t = tickets[work]
        return {"key": t["key"]} | ({"id": t["ref"]} if t["ref"] != t["key"] else {})

    def where(work: str) -> dict:
        return {
            "parent": tickets[parents[work]]["ref"] if work in parents else "",
            "jobs": jobs_of.get(work),
            "items": items_of.get(work),
        }

    rows = []
    for work in sent:
        t = tickets[work]
        rows.append(
            _filled(
                {
                    **named(work),
                    "title": titles[work],
                    "state": t["state"],
                    **where(work),
                    "moved": int(t["moved"]) or None,
                    "age": int(max(0, now - t["created"]) // _DAY) if t["created"] else None,
                    "pr": pulls.get(work),
                }
            )
        )
    held = _by_ticket(decisions, tickets, {*sent, *children})
    # Over every ticket, so a row the window leaves out is named too.
    linked = (
        {"linked": {"decision": decision, "row": _linked(db, access, tickets, free, decision)}}
        if decision
        else {}
    )
    return {
        **linked,
        "window": window,
        "as_of": int(now),
        "tickets": rows,
        "epics": [
            {
                **named(w),
                "title": titles[w],
                "state": tickets[w]["state"],
                **_filled(where(w)),
                "left_out": counts.of(children[w]),
            }
            for w in sorted(children)
        ],
        "maps": _maps(db, placed, counts, decisions_of),
        "roadmaps": roadmaps,
        "decisions": held,
        "decision_rows": _decision_rows(
            db, access, viewer, sorted({d for ids in held.values() for d in ids})
        ),
        # All of them, and those in no epic, on no job and on no roadmap item.
        "left_out": {
            "total": len(left),
            "no_epic": len(left - parents.keys()),
            "no_job": len(left - jobs_of.keys()),
            "no_item": len(left - items_of.keys()),
        },
    }
