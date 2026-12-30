"""What agent work says about roadmap items: the facts behind Building and Shipped.

Pull requests arrive from the GitHub webhook and merge reports, releases from
``POST /api/registry/observe-deploy``, and sessions name their item when they
register. ``links`` joins them to items; ``roadmap_state`` decides what they
mean. Nothing here writes proofs, user tests or measured values.

An item is named ``roadmap-key/item-key``.
"""

from __future__ import annotations

import logging
import re
import uuid
from collections.abc import Iterable
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from typing import Any

from mira.registry import roadmap_inherit
from mira.registry import roadmap_state as rs
from mira.registry.db import RegistryDB
from mira.registry.repository_scope import (
    disabled_repositories,
    endpoint_visible_sql,
    record_visible,
)
from mira.registry.roadmap_import import LOCK_KEY, LOCK_WAIT_SECONDS
from mira.registry.service import _work_status_sql
from mira.registry.tables import work_key

logger = logging.getLogger(__name__)

_IN_BATCH = 500
_FORK = "fork"
# Held to put a report by, and from the last look for one until the stamp commits.
_INTAKE_KEY = 1652_9001
_INTAKE = "SELECT pg_advisory_xact_lock(?)"
_BRANCH_KEY = re.compile(r"(?<![A-Za-z0-9])[A-Za-z][A-Za-z0-9]*-\d+(?![A-Za-z0-9])")
_PR_URL = re.compile(r"^https://github\.com/([\w.-]+/[\w.-]+)/pull/([1-9]\d{0,9})/?$")


@dataclass
class Links:
    """What is linked to one item."""

    works: set[str] = field(default_factory=set)  # work item ids
    pulls: list[dict] = field(default_factory=list)  # repo, number, url, state, deployed_at, works
    ticket_flying: bool = False  # linked work is in progress or in review
    ticket_linked: bool = False  # linked work that is not retired
    ticket_open: bool = False  # linked work that is neither done nor canceled
    session: bool = False  # a live agent session works on it
    held: bool = False  # unreleased work in a switched-off repository keeps it from shipping
    off_released: float = 0.0  # the last release there, which still dates a shipment
    off_linked: bool = False  # a pull request there is linked to it

    def facts(self) -> list[rs.Pull]:
        return [rs.Pull(p["state"], p["deployed_at"]) for p in self.pulls]


def enabled() -> bool:
    """``KORY_SOURCE_ROADMAP_SIGNALS=off``: item status follows tickets only, as before.
    Facts are still recorded, so switching back on catches up."""
    return roadmap_inherit.signals_enabled()


def _serial(db: RegistryDB) -> AbstractContextManager[None]:
    """One writer at a time, with loads and roadmap writes. A shipment is permanent,
    so no link may change between reading an item's pull requests and stamping it."""
    return db.transaction_holding(
        "SELECT pg_advisory_xact_lock(?)", (LOCK_KEY,), seconds=LOCK_WAIT_SECONDS
    )


def _select(db: RegistryDB, sql: str, values: Iterable[Any], params: tuple = ()) -> list[tuple]:
    """``sql`` holds ``{marks}`` for an IN list; ``params`` come before it."""
    out: list[tuple] = []
    ordered = sorted(set(values))
    for start in range(0, len(ordered), _IN_BATCH):
        batch = ordered[start : start + _IN_BATCH]
        marks = ", ".join("?" for _ in batch)
        out += db.execute(sql.format(marks=marks), [*params, *batch])
    return out


def own_works(
    db: RegistryDB, items: dict[str, str], marked: dict[str, set[str]]
) -> dict[str, set[str]]:
    """Each item's own work: the linked, and what a ticket body names."""
    works: dict[str, set[str]] = {row_id: set() for row_id in items}
    for row_id, work, origin in _select(
        db,
        "SELECT item_id, work_id, origin FROM roadmap_work_links WHERE item_id IN ({marks})",
        items,
    ):
        if origin != "session" or enabled():
            works[row_id].add(work)
    ids = {name: row_id for row_id, name in items.items()}
    for work, names in marked.items():
        for name in names & ids.keys():
            works[ids[name]].add(work)
    return works


def links(
    db: RegistryDB,
    items: dict[str, str],
    now: float,
    works: dict[str, set[str]] | None = None,
) -> dict[str, Links]:
    """What is linked to each item. ``items`` is item row id -> its name.

    ``works`` is each item's work, inherited work too, when the caller has it.
    """
    if not items:
        return {}
    if works is None:
        marked = roadmap_inherit.marked_work(db)
        own = own_works(db, items, marked)
        below = roadmap_inherit.inherited(db, own, marked)
        works = {row_id: own[row_id] | below[row_id].keys() for row_id in items}
    every = set().union(*works.values()) if works else set()
    status = _work_status_sql("w.")
    stands = dict(
        _select(
            db,
            f"SELECT w.id, {status} FROM registry_work w "  # noqa: S608
            "WHERE w.status <> 'retired' AND w.id IN ({marks})",
            every,
        )
    )
    flying = {work for work, group in stands.items() if group in ("progress", "review")}
    unfinished = {work for work, group in stands.items() if group not in ("done", "canceled")}

    refs: dict[tuple[str, str], set[tuple[str, int]]] = {}
    for kind, values in (("work", every), ("item", set(items.values()))):
        for ref, repo, number in _select(
            db,
            "SELECT ref, repo, pr_number FROM roadmap_pr_refs WHERE kind = ? AND ref IN ({marks})",
            values,
            (kind,),
        ):
            refs.setdefault((kind, ref), set()).add((repo, int(number)))
    wanted: dict[str, set[int]] = {}
    for repo, number in set().union(*refs.values()) if refs and enabled() else ():
        wanted.setdefault(repo, set()).add(number)
    pulls: dict[tuple[str, int], dict] = {}
    disabled = disabled_repositories()
    for repo, numbers in wanted.items():
        for number, url, state, deployed_at in _select(
            db,
            "SELECT pr_number, url, state, deployed_at FROM roadmap_pull_requests "
            "WHERE confirmed = 1 AND state <> 'fork' AND repo = ? AND pr_number IN ({marks})",
            numbers,
            (repo,),
        ):
            pulls[repo, int(number)] = {
                "repo": repo,
                "number": int(number),
                "url": url,
                "state": state,
                "deployed_at": deployed_at,
                "works": set(),
            }
        # Every work item a pull request names, linked here or not: a reader's rules apply to all.
        for ref, number in _select(
            db,
            "SELECT ref, pr_number FROM roadmap_pr_refs "
            "WHERE kind = 'work' AND repo = ? AND pr_number IN ({marks})",
            numbers,
            (repo,),
        ):
            if (repo, int(number)) in pulls:
                pulls[repo, int(number)]["works"].add(ref)

    # A switched-off repository moves no item: its sessions and pull requests are not
    # counted. One of its pull requests still unreleased does hold Shipped back.
    off = {
        key
        for key in pulls
        if not record_visible({"repo": key[0], "repo_platform": "github"}, disabled)
    }
    visible, visible_params = endpoint_visible_sql()
    live = db.execute(
        "SELECT ticket, roadmap_item FROM registry_agent_sessions "  # noqa: S608
        "WHERE status = 'live' AND expires_at > ? AND (ticket <> '' OR roadmap_item <> '') "
        f"AND {visible}",
        [now, *visible_params],
    )
    live = live if enabled() else []
    tickets = {str(t).strip().lower() for t, _ in live if t}
    named = {n for _, n in live if n}

    out = {}
    for row_id, name in items.items():
        own = works[row_id]
        keys = set(refs.get(("item", name), ()))
        for work in own:
            keys |= refs.get(("work", work), set())
        out[row_id] = Links(
            works=own,
            pulls=[pulls[k] for k in sorted(keys) if k in pulls and k not in off],
            held=any(
                pulls[k]["state"] != rs.PULL_CLOSED
                and not (pulls[k]["state"] == rs.PULL_MERGED and pulls[k]["deployed_at"])
                for k in keys & off
            ),
            off_linked=any(k in pulls for k in keys & off),
            off_released=max((pulls[k]["deployed_at"] for k in keys & off), default=0.0),
            ticket_flying=bool(own & flying),
            ticket_linked=any(work in stands for work in own),
            ticket_open=bool(own & unfinished),
            session=name in named or bool(own & tickets),
        )
    return out


def _try_lock(db: RegistryDB) -> bool:
    """Take the lock in this transaction only if it is free. SQLite writers already
    serialize."""
    if not db.server:
        return True
    return bool(db.execute("SELECT pg_try_advisory_xact_lock(?)", (LOCK_KEY,))[0][0])


def settle(db: RegistryDB, now: float) -> int:
    """Mark released pull requests, then stamp each item that has shipped. Returns how many."""
    with _serial(db):
        return _settle(db, now)


def _pending(db: RegistryDB) -> bool:
    return bool(db.execute("SELECT 1 FROM roadmap_pending_links LIMIT 1"))


def _released(db: RegistryDB, items: dict[str, str], now: float) -> dict[str, float]:
    """Item row id -> when it shipped, for those that have."""
    return {
        row_id: max(at, found.off_released)
        for row_id, found in links(db, items, now).items()
        if not found.held and (at := rs.released_at(found.facts()))
    }


def _settle(db: RegistryDB, now: float) -> int:
    if not enabled():
        return 0
    with db.transaction():
        _drain(db)
        db.execute(
            "UPDATE roadmap_pull_requests SET deployed_at = "
            "(SELECT d.deployed_at FROM roadmap_deploys d "
            "WHERE d.repo = roadmap_pull_requests.repo "
            "AND d.sha = roadmap_pull_requests.merge_sha) "
            "WHERE state = 'merged' AND deployed_at = 0 AND EXISTS "
            "(SELECT 1 FROM roadmap_deploys d WHERE d.repo = roadmap_pull_requests.repo "
            "AND d.sha = roadmap_pull_requests.merge_sha)"
        )
    items = {
        row_id: f"{road}/{key}"
        for row_id, road, key in db.execute(
            "SELECT i.id, r.roadmap_key, i.item_key FROM roadmap_items i "
            "JOIN roadmap_roadmaps r ON r.id = i.roadmap_id "
            "WHERE i.dropped = 0 AND i.shipped_at = 0"
        )
    }
    if not items:
        return 0
    released = _released(db, items, now)
    # One put by while this was working may make an item shipped, or hold it back.
    if _pending(db):
        _drain(db)
        released = _released(db, items, now)
    if db.server:
        db.execute(_INTAKE, (_INTAKE_KEY,))
    if _pending(db):  # None can arrive from here until the stamp commits.
        _drain(db)
        released = _released(db, items, now)
    for row_id, at in sorted(released.items()):
        db.execute("UPDATE roadmap_items SET shipped_at = ? WHERE id = ?", [at, row_id])
    return len(released)


# ── facts arriving ───────────────────────────────────────────────────


def _add_ref(db: RegistryDB, repo: str, number: int, kind: str, ref: str, origin: str) -> None:
    db.execute(
        "INSERT INTO roadmap_pr_refs (repo, pr_number, kind, ref, origin) "
        "VALUES (?, ?, ?, ?, ?) ON CONFLICT (repo, pr_number, kind, ref, origin) DO NOTHING",
        [repo, number, kind, ref, origin],
    )


def _store_pull(
    db: RegistryDB,
    now: float,
    repo: str,
    number: int,
    *,
    state: str,
    url: str = "",
    merge_sha: str = "",
    merged_at: float = 0.0,
    reopened: bool = False,
) -> None:
    """Insert or move one pull request. Merged is final; closed reopens only when told."""
    db.execute(
        "INSERT INTO roadmap_pull_requests (repo, pr_number, url, state, updated_at) "
        "VALUES (?, ?, ?, ?, ?) ON CONFLICT (repo, pr_number) DO NOTHING",
        [repo, number, url, rs.PULL_OPEN, now],
    )
    where = "repo = ? AND pr_number = ?"
    if url:
        db.execute(f"UPDATE roadmap_pull_requests SET url = ? WHERE {where}", [url, repo, number])  # noqa: S608
    if state == rs.PULL_MERGED:
        db.execute(
            "UPDATE roadmap_pull_requests SET state = ?, merge_sha = ?, merged_at = ?, "  # noqa: S608
            f"updated_at = ? WHERE {where} AND state NOT IN (?, ?)",
            [state, merge_sha.lower(), merged_at, now, repo, number, rs.PULL_MERGED, _FORK],
        )
        # A merge report may have given a short SHA, which no release matches.
        sha = merge_sha.lower()
        held = db.execute(
            f"SELECT merge_sha FROM roadmap_pull_requests WHERE {where}", [repo, number]
        )  # noqa: S608
        if len(sha) > len(held[0][0]) and sha.startswith(held[0][0]):
            db.execute(
                f"UPDATE roadmap_pull_requests SET merge_sha = ? WHERE {where} AND deployed_at = 0",  # noqa: S608
                [sha, repo, number],
            )
        return
    held = (
        [rs.PULL_MERGED, _FORK]
        if reopened or state == rs.PULL_CLOSED
        else [rs.PULL_MERGED, rs.PULL_CLOSED, _FORK]
    )
    marks = ", ".join("?" for _ in held)
    db.execute(
        f"UPDATE roadmap_pull_requests SET state = ?, updated_at = ? "  # noqa: S608
        f"WHERE {where} AND state NOT IN ({marks})",
        [state, now, repo, number, *held],
    )


def observe_pull(
    db: RegistryDB,
    now: float,
    repo: str,
    number: int,
    *,
    action: str,
    state: str,
    url: str = "",
    branch: str = "",
    body: str | None = None,
    merge_sha: str = "",
    merged_at: float | None = None,
    revised_at: float = 0.0,
) -> None:
    """One pull request as a webhook event shows it. Its branch and body links follow it,
    unless a later revision (``revised_at``) has already been read."""
    repo = repo.lower()
    with _serial(db):
        held = db.execute(
            "SELECT refs_at FROM roadmap_pull_requests WHERE repo = ? AND pr_number = ?",
            [repo, number],
        )
        current = not held or revised_at >= held[0][0]
        # An older delivery changes nothing, except that a merge is final.
        if current or state == rs.PULL_MERGED:
            _store_pull(
                db,
                now,
                repo,
                number,
                state=state,
                url=url,
                merge_sha=merge_sha,
                merged_at=merged_at or 0.0,
                # A later revision that is open has been reopened, whatever the event says.
                reopened=action == "reopened" or bool(held and revised_at > held[0][0]),
            )
        db.execute(
            "UPDATE roadmap_pull_requests SET confirmed = 1 WHERE repo = ? AND pr_number = ?",
            [repo, number],
        )
        if current:
            replaced = ["branch"] if body is None else ["branch", "body"]
            found = [("branch", "work", work_key(k)) for k in _BRANCH_KEY.findall(branch)]
            if body is not None:
                found += [("body", "item", n) for n in roadmap_inherit.marked_items(body)]
            db.execute(
                "UPDATE roadmap_pull_requests SET refs_at = ? WHERE repo = ? AND pr_number = ?",
                [revised_at, repo, number],
            )
            marks = ", ".join("?" for _ in replaced)
            db.execute(
                "DELETE FROM roadmap_pr_refs WHERE repo = ? AND pr_number = ? "  # noqa: S608
                f"AND origin IN ({marks})",
                [repo, number, *replaced],
            )
            for origin, kind, ref in found:
                _add_ref(db, repo, number, kind, ref, origin)
        _settle(db, now)


def observe_fork(db: RegistryDB, now: float, repo: str, number: int) -> None:
    """A pull request from another repository. A merge report cannot make it count."""
    repo = repo.lower()
    with _serial(db):
        _store_pull(db, now, repo, number, state=rs.PULL_OPEN)
        db.execute(
            "UPDATE roadmap_pull_requests SET state = ? WHERE repo = ? AND pr_number = ?",
            [_FORK, repo, number],
        )


def observe_merge(
    db: RegistryDB,
    now: float,
    repo: str,
    number: int,
    *,
    merge_sha: str,
    merged_at: float | None,
    session_ids: Iterable[str],
) -> None:
    """A merge a CI job reported. Its sessions say what the pull request belongs to."""
    repo = repo.lower()
    with _serial(db):
        _store_pull(
            db,
            now,
            repo,
            number,
            state=rs.PULL_MERGED,
            url=f"https://github.com/{repo}/pull/{number}",
            merge_sha=merge_sha,
            merged_at=merged_at or 0.0,
        )
        _drain(db)
        for ticket, item, session_repo, platform, pr in _select(
            db,
            "SELECT ticket, roadmap_item, repo, repo_platform, pr "
            "FROM registry_agent_sessions WHERE id IN ({marks})",
            session_ids,
        ):
            if platform not in ("", "github") or session_repo.lower() not in ("", repo):
                continue
            # With no repository of its own, only a full URL says which one it means.
            if _pull_named(pr, session_repo) != (repo, number):
                continue
            if work_key(ticket):
                _add_ref(db, repo, number, "work", work_key(ticket), "session")
            if item:
                _add_ref(db, repo, number, "item", item, "session")
        _settle(db, now)


def _pull_named(pr: str, repo: str) -> tuple[str, int] | None:
    """The pull request a session's ``pr`` names: a GitHub URL, or a number in ``repo``."""
    if url := _PR_URL.match(pr.strip()):
        return url[1].lower(), int(url[2])
    number = pr.strip().lstrip("#")
    if repo and number.isdecimal() and 0 < int(number) < 2**31:
        return repo.lower(), int(number)
    return None


def note_session(db: RegistryDB, now: float, *, item: str, ticket: str, repo: str, pr: str) -> None:
    """Keep what a session that names its item says, past the session's end.

    A request is waiting, so this never waits for the lock: while another writer
    holds it, the report is put by for that writer's successor to link.
    """
    with db.transaction():
        if _try_lock(db):
            _link_session(db, now, item, ticket, repo, pr)
            _settle(db, now)
            return
    # Only a stamp in progress holds this, for as long as it takes to commit.
    with db.transaction_holding(_INTAKE, (_INTAKE_KEY,)):
        db.execute(
            "INSERT INTO roadmap_pending_links (id, item, ticket, repo, pr, linked_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [uuid.uuid4().hex, item, ticket, repo, pr, now],
        )


def _drain(db: RegistryDB) -> None:
    """Link the reports put by while the lock was busy. Only under the lock."""
    for row, item, ticket, repo, pr, at in db.execute(
        "SELECT id, item, ticket, repo, pr, linked_at FROM roadmap_pending_links"
    ):
        _link_session(db, at, item, ticket, repo, pr)
        db.execute("DELETE FROM roadmap_pending_links WHERE id = ?", [row])


def _link_session(db: RegistryDB, at: float, item: str, ticket: str, repo: str, pr: str) -> None:
    road, _, key = item.partition("/")
    found = db.execute(
        "SELECT i.id FROM roadmap_items i JOIN roadmap_roadmaps r ON r.id = i.roadmap_id "
        "WHERE r.roadmap_key = ? AND i.item_key = ?",
        [road, key],
    )
    if not found:
        return
    if work := work_key(ticket):
        db.execute(
            "INSERT INTO roadmap_work_links (id, item_id, work_id, origin, linked_at) "
            "VALUES (?, ?, ?, 'session', ?) ON CONFLICT (item_id, work_id) DO NOTHING",
            [f"rdw_{found[0][0]}_{work}", found[0][0], work, at],
        )
    if pull := _pull_named(pr, repo):
        _add_ref(db, *pull, "item", item, "session")


def observe_deploy(
    db: RegistryDB, now: float, repo: str, shas: Iterable[str], deployed_at: float
) -> dict[str, int]:
    """One production release. Counts what was new, so a repeated report answers zeros."""
    repo = repo.lower()
    commits = sorted({s.lower() for s in shas})
    released = "SELECT COUNT(*) FROM roadmap_pull_requests WHERE repo = ? AND deployed_at <> 0"
    with _serial(db):
        known = _select(
            db,
            "SELECT sha FROM roadmap_deploys WHERE repo = ? AND sha IN ({marks})",
            commits,
            (repo,),
        )
        for sha in commits:
            db.execute(
                "INSERT INTO roadmap_deploys (repo, sha, deployed_at) VALUES (?, ?, ?) "
                "ON CONFLICT (repo, sha) DO NOTHING",
                [repo, sha, deployed_at],
            )
        before = db.execute(released, [repo])[0][0]
        shipped = settle(db, now)
        after = db.execute(released, [repo])[0][0]
    return {
        "commits": len(commits) - len(known),
        "pull_requests": after - before,
        "shipped_items": shipped,
    }
