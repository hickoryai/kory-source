"""The planning graph: tickets, their groups and their decisions, in one read.

A ticket, a decision, and every count of them pass the reader's access check
(``access.visible_sql``). Roadmap states and verdicts come from
``roadmap_read.View`` and ``roadmap_state``; nothing here works one out. Retired
work is not part of the graph.

The window applies to finished tickets only. One that last moved before it is not
sent as a row, and each group it belongs to counts it in ``left_out``. A finished
ticket with no known last move is sent. Empty fields are left out of rows.
"""

from __future__ import annotations

from collections.abc import Iterable
from functools import cache

from mira.registry import access as _access
from mira.registry import roadmap_inherit, wording
from mira.registry.access import AccessContext, current_policy
from mira.registry.db import RegistryDB
from mira.registry.process_map_read import _LIVE
from mira.registry.repository_scope import disabled_repositories, record_visible
from mira.registry.roadmap_read import _CREATED_SQL, View
from mira.registry.roadmap_signals import enabled as signals_enabled
from mira.registry.service import _OPERATIVE_REL, _work_status_sql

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


def _parents(db: RegistryDB, tickets: dict[str, dict]) -> dict[str, str]:
    """Child work id -> parent work id, both readable."""
    out: dict[str, str] = {}
    for parent, child in db.execute(
        "SELECT r.source_id, r.target_id FROM registry_relationships r "  # noqa: S608
        f"WHERE r.type = 'parent_of' AND {_OPERATIVE_REL} ORDER BY r.created_at, r.id"
    ):
        if parent in tickets and child in tickets:
            out.setdefault(child, parent)
    return out


def _placements(db: RegistryDB) -> list[tuple[str, str, str]]:
    """``(work id, map key, job id)`` of every placed ticket."""
    return db.execute(
        "SELECT l.work_id, m.map_key, n.ext_id FROM map_work_links l "
        "JOIN map_nodes n ON n.id = l.node_id JOIN map_maps m ON m.id = l.map_id "
        "WHERE l.state = 'placed' ORDER BY m.map_key, n.ext_id"
    )


def _decisions(db: RegistryDB, access: AccessContext | None) -> dict[str, list[str]]:
    """Ticket key in upper case -> its readable live decisions, newest first.

    Ids only: a decision's wording is read where its own rules apply to it.
    """
    pred, params = _access.visible_sql(access, "d")
    out: dict[str, list[str]] = {}
    for ticket, decision in db.execute(
        f"SELECT d.ticket, d.id FROM registry_decisions d WHERE d.status IN ({_LIVE}) "  # noqa: S608
        f"AND d.ticket <> '' AND {pred} ORDER BY d.updated_at DESC, d.id",
        params,
    ):
        out.setdefault(ticket, []).append(decision)
    return out


def _pulls(db: RegistryDB, access: AccessContext, tickets: dict[str, dict]) -> dict[str, dict]:
    """Work id -> one pull request, under the Roadmap's rules for showing one.

    None from a switched-off repository, none that also names work the reader may
    not see, and under a corpus policy none at all for a reader outside the corpus.
    """
    if not signals_enabled() or (current_policy() is not None and not access.has_corpus):
        return {}
    named: dict[tuple[str, int], set[str]] = {}
    found: dict[tuple[str, int], tuple[str, str, float]] = {}
    for work, repo, number, url, state, deployed_at, updated_at in db.execute(
        "SELECT f.ref, p.repo, p.pr_number, p.url, p.state, p.deployed_at, p.updated_at "
        "FROM roadmap_pr_refs f JOIN roadmap_pull_requests p "
        "ON p.repo = f.repo AND p.pr_number = f.pr_number "
        "WHERE f.kind = 'work' AND p.confirmed = 1 AND p.state <> 'fork'"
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
) -> dict:
    """The whole graph as ``viewer`` may read it. Run it in one snapshot transaction."""
    days = WINDOWS[window]
    tickets = _tickets(db, access)
    since = None if days is None else now - days * _DAY
    left = {
        work
        for work, t in tickets.items()
        if since is not None and t["state"] in _FINISHED and 0 < t["moved"] < since
    }
    counts = _Counts(left)
    parents = _parents(db, tickets)
    children: dict[str, list[str]] = {}
    for child, parent in parents.items():
        children.setdefault(parent, []).append(child)

    placed: dict[tuple[str, str], set[str]] = {}
    jobs_of: dict[str, list[str]] = {}
    for work, map_key, job in _placements(db):
        if work in tickets:
            placed.setdefault((map_key, job), set()).add(work)
            jobs_of.setdefault(work, []).append(f"{map_key}/{job}")
    decisions = _decisions(db, access)

    def decisions_of(works: Iterable[str]) -> set[str]:
        return {d for w in works for d in decisions.get(w.upper(), ())}

    items_of: dict[str, list[str]] = {}
    roadmaps = _roadmaps(db, now, access, counts, items_of)
    pulls = _pulls(db, access, tickets)

    sent = sorted(tickets.keys() - left)
    # A title gets the wording rules the Work page applies to it.
    titled = [
        {"kind": "work", "id": w, "title": tickets[w]["title"]} for w in sorted({*sent, *children})
    ]
    titles = {r["id"]: r["title"] for r in wording.present(db, titled, viewer)}

    rows, by_ticket = [], {}
    for work in sent:
        t = tickets[work]
        rows.append(
            _filled(
                {
                    "key": t["key"],
                    "title": titles[work],
                    "state": t["state"],
                    "parent": tickets[parents[work]]["key"] if work in parents else "",
                    "jobs": jobs_of.get(work),
                    "items": items_of.get(work),
                    "moved": int(t["moved"]) or None,
                    "age": int(max(0, now - t["created"]) // _DAY) if t["created"] else None,
                    "pr": pulls.get(work),
                }
            )
        )
        if found := decisions.get(work.upper()):
            by_ticket[t["key"]] = found
    return {
        "window": window,
        "as_of": int(now),
        "tickets": rows,
        "epics": [
            {
                "key": tickets[w]["key"],
                "title": titles[w],
                "state": tickets[w]["state"],
                "left_out": counts.of(children[w]),
            }
            for w in sorted(children)
        ],
        "maps": _maps(db, placed, counts, decisions_of),
        "roadmaps": roadmaps,
        "decisions": by_ticket,
        # All of them, and those in no epic, on no job and on no roadmap item.
        "left_out": {
            "total": len(left),
            "no_epic": len(left - parents.keys()),
            "no_job": len(left - jobs_of.keys()),
            "no_item": len(left - items_of.keys()),
        },
    }
