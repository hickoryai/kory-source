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
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from mira.registry import roadmap_state as rs
from mira.registry.db import RegistryDB
from mira.registry.service import _OPERATIVE_REL, _work_status_sql
from mira.registry.tables import work_key

logger = logging.getLogger(__name__)

_IN_BATCH = 500
_NAME = r"[A-Za-z0-9._:-]+/[A-Za-z0-9._:-]+"
# A line of a ticket or pull request body that names a roadmap item.
_MARKER = re.compile(rf"(?im)^[ \t]*Roadmap-Item:[ \t]*`?({_NAME})`?[ \t]*\r?$")
_BRANCH_KEY = re.compile(r"(?<![A-Za-z0-9])[A-Za-z][A-Za-z0-9]*-\d+(?![A-Za-z0-9])")
_PR_URL = re.compile(r"^https://github\.com/([\w.-]+/[\w.-]+)/pull/([1-9]\d{0,9})/?$")


@dataclass
class Links:
    """What is linked to one item."""

    works: set[str] = field(default_factory=set)  # work item ids
    pulls: list[dict] = field(default_factory=list)  # repo, number, url, state, deployed_at, works
    ticket_flying: bool = False  # linked work is in progress or in review
    session: bool = False  # a live agent session works on it

    def facts(self) -> list[rs.Pull]:
        return [rs.Pull(p["state"], p["deployed_at"]) for p in self.pulls]


def marked_items(text: str) -> set[str]:
    return set(_MARKER.findall(text or ""))


def _select(db: RegistryDB, sql: str, values: Iterable[Any], params: tuple = ()) -> list[tuple]:
    """``sql`` holds ``{marks}`` for an IN list; ``params`` come before it."""
    out: list[tuple] = []
    ordered = sorted(set(values))
    for start in range(0, len(ordered), _IN_BATCH):
        batch = ordered[start : start + _IN_BATCH]
        marks = ", ".join("?" for _ in batch)
        out += db.execute(sql.format(marks=marks), [*params, *batch])
    return out


def _works(db: RegistryDB, items: dict[str, str]) -> dict[str, set[str]]:
    """Each item's work: the linked, what a ticket body names, and their child work."""
    works: dict[str, set[str]] = {row_id: set() for row_id in items}
    for row_id, work in _select(
        db, "SELECT item_id, work_id FROM roadmap_work_links WHERE item_id IN ({marks})", items
    ):
        works[row_id].add(work)
    ids = {name: row_id for row_id, name in items.items()}
    for work, body in db.execute(
        "SELECT id, body FROM registry_work WHERE LOWER(body) LIKE ? AND status <> 'retired'",
        ["%roadmap-item:%"],
    ):
        for name in marked_items(body):
            if name in ids:
                works[ids[name]].add(work)
    children: dict[str, set[str]] = {}
    seen: set[str] = set()
    pending = set().union(*works.values()) if works else set()
    while pending:
        seen |= pending
        found = _select(
            db,
            "SELECT r.source_id, r.target_id FROM registry_relationships r "  # noqa: S608
            f"WHERE r.type = 'parent_of' AND {_OPERATIVE_REL} AND r.source_id IN ({{marks}})",
            pending,
        )
        for parent, child in found:
            children.setdefault(parent, set()).add(child)
        pending = {child for _, child in found} - seen
    for own in works.values():
        stack = list(own)
        while stack:
            for child in children.get(stack.pop(), ()):
                if child not in own:
                    own.add(child)
                    stack.append(child)
    return works


def links(db: RegistryDB, items: dict[str, str], now: float) -> dict[str, Links]:
    """What is linked to each item. ``items`` is item row id -> its name."""
    if not items:
        return {}
    works = _works(db, items)
    every = set().union(*works.values()) if works else set()
    status = _work_status_sql("w.")
    flying = {
        r[0]
        for r in _select(
            db,
            "SELECT w.id FROM registry_work w WHERE w.status <> 'retired' "  # noqa: S608
            f"AND {status} IN ('progress', 'review') AND w.id IN ({{marks}})",
            every,
        )
    }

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
    for repo, number in set().union(*refs.values()) if refs else ():
        wanted.setdefault(repo, set()).add(number)
    pulls: dict[tuple[str, int], dict] = {}
    for repo, numbers in wanted.items():
        for number, url, state, deployed_at in _select(
            db,
            "SELECT pr_number, url, state, deployed_at FROM roadmap_pull_requests "
            "WHERE repo = ? AND pr_number IN ({marks})",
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

    live = db.execute(
        "SELECT ticket, roadmap_item FROM registry_agent_sessions "
        "WHERE status = 'live' AND expires_at > ? AND (ticket <> '' OR roadmap_item <> '')",
        [now],
    )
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
            pulls=[pulls[k] for k in sorted(keys) if k in pulls],
            ticket_flying=bool(own & flying),
            session=name in named or bool(own & tickets),
        )
    return out


def settle(db: RegistryDB, now: float) -> int:
    """Mark released pull requests, then stamp each item that has shipped. Returns how many.

    Call it after the write that brought a new fact has committed: of two facts
    that arrive at once, the later caller then sees both.
    """
    with db.transaction():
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
    released = {
        row_id: at
        for row_id, found in links(db, items, now).items()
        if (at := rs.released_at(found.facts()))
    }
    stamped = 0
    with db.transaction():
        for row_id, at in sorted(released.items()):
            if db.execute("SELECT 1 FROM roadmap_items WHERE id = ? AND shipped_at = 0", [row_id]):
                db.execute(
                    "UPDATE roadmap_items SET shipped_at = ? WHERE id = ? AND shipped_at = 0",
                    [at, row_id],
                )
                stamped += 1
    return stamped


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
            f"updated_at = ? WHERE {where} AND state <> ?",
            [state, merge_sha.lower(), merged_at, now, repo, number, rs.PULL_MERGED],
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
        [rs.PULL_MERGED]
        if reopened or state == rs.PULL_CLOSED
        else [rs.PULL_MERGED, rs.PULL_CLOSED]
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
) -> None:
    """One pull request as a webhook event shows it. Its branch and body links follow it."""
    repo = repo.lower()
    with db.transaction():
        _store_pull(
            db,
            now,
            repo,
            number,
            state=state,
            url=url,
            merge_sha=merge_sha,
            merged_at=merged_at or 0.0,
            reopened=action == "reopened",
        )
        found = [("branch", "work", work_key(k)) for k in _BRANCH_KEY.findall(branch)]
        replaced = ["branch"]
        if body is not None:
            found += [("body", "item", name) for name in marked_items(body)]
            replaced.append("body")
        marks = ", ".join("?" for _ in replaced)
        db.execute(
            "DELETE FROM roadmap_pr_refs WHERE repo = ? AND pr_number = ? "  # noqa: S608
            f"AND origin IN ({marks})",
            [repo, number, *replaced],
        )
        for origin, kind, ref in found:
            _add_ref(db, repo, number, kind, ref, origin)
    settle(db, now)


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
    with db.transaction():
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
        for ticket, item in _select(
            db,
            "SELECT ticket, roadmap_item FROM registry_agent_sessions WHERE id IN ({marks})",
            session_ids,
        ):
            if work_key(ticket):
                _add_ref(db, repo, number, "work", work_key(ticket), "session")
            if item:
                _add_ref(db, repo, number, "item", item, "session")
    settle(db, now)


def note_session(db: RegistryDB, now: float, *, item: str, ticket: str, repo: str, pr: str) -> None:
    """Keep what a session that names its item says, past the session's end."""
    road, _, key = item.partition("/")
    found = db.execute(
        "SELECT i.id FROM roadmap_items i JOIN roadmap_roadmaps r ON r.id = i.roadmap_id "
        "WHERE r.roadmap_key = ? AND i.item_key = ?",
        [road, key],
    )
    if not found:
        return
    pull = _PR_URL.match(pr.strip())
    number = pr.strip().lstrip("#")
    with db.transaction():
        if work := work_key(ticket):
            db.execute(
                "INSERT INTO roadmap_work_links (id, item_id, work_id, origin) "
                "VALUES (?, ?, ?, 'session') ON CONFLICT (item_id, work_id) DO NOTHING",
                [f"rdw_{found[0][0]}_{work}", found[0][0], work],
            )
        if pull:
            _add_ref(db, pull[1].lower(), int(pull[2]), "item", item, "session")
        elif repo and number.isdecimal() and 0 < int(number) < 2**31:
            _add_ref(db, repo.lower(), int(number), "item", item, "session")
    settle(db, now)


def observe_deploy(
    db: RegistryDB, now: float, repo: str, shas: Iterable[str], deployed_at: float
) -> dict[str, int]:
    """One production release. Counts what was new, so a repeated report answers zeros."""
    repo = repo.lower()
    commits = sorted({s.lower() for s in shas})
    released = "SELECT COUNT(*) FROM roadmap_pull_requests WHERE repo = ? AND deployed_at <> 0"
    with db.transaction():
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
