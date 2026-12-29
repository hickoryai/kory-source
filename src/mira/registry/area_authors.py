"""Whose area a new decision would change, and which live decisions make up that area.

The area is the live shared decisions tied to the same files, symbols or concepts,
and those of people that share words with the new one. A person is an author of it
who made one of those decisions, wrote a fifth or more of the past year's merged
pull requests to its files, or is listed as the owner of its page or monitors.
A Personal decision is never part of an area and never makes an author.
"""

from __future__ import annotations

import json
import time
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from mira.registry import access as _access
from mira.registry import repository_scope, wording
from mira.registry.access import AccessContext
from mira.registry.conflicts import MAX_CANDIDATES
from mira.registry.model import RegistryError
from mira.registry.service import _IN_BATCH, _TOUCH_LIVE, Registry, _candidate_rank, _words

SOURCES = ("page", "monitor")
CHANGE_SHARE = 0.2
YEAR_SECONDS = 365 * 86400
MAX_OWNERS = 5000
# More paths than this add little to whose files they are, and make one query long.
_MAX_PATHS = 20
_AREA_LIVE = f"{_TOUCH_LIVE} AND {_access.SHARED_SQL}"

Path = tuple[str, str]  # (repository, path); a path that ends in "/" is a directory


@dataclass(frozen=True)
class Area:
    """Decisions to compare a new one with, and who made each (empty when unknown)."""

    decisions: list[dict]
    owners: dict[str, frozenset[str]]


def find(
    reg: Registry, obj: dict, fields: dict, people: frozenset[str], access: AccessContext
) -> Area | None:
    """The area ``obj`` would change, or None when ``people`` are not to be asked about it.

    None when they are an author of it, when no source names an author, and when
    there is no decision to compare. ``obj`` is not stored.
    """
    paths = _paths(obj, fields.get("anchors") or [])
    rows = _tied(reg, obj, fields, access)
    if _made_one(reg, rows, people):
        return None
    # Before the word search, which an author of the named files does not need.
    named = listed(reg.db, paths)
    if named & people:
        return None
    history_db, by_repo = _history_paths(paths)
    github_people = _github_people(reg) if history_db is not None else {}
    frequent = None
    # Only a linked saver can qualify from history before there is an area.
    if people.intersection(github_people.values()):
        frequent = _frequent(history_db, by_repo, github_people)
        if frequent & people:
            return None
    near: list[dict] = []
    if (free := MAX_CANDIDATES - len(rows)) > 0:
        # The slow part on a large registry, so only once the tied decisions leave room.
        words = _words(f"{obj['title']} {obj['summary']} {obj['body']}")
        near, _ = reg._human_word_candidates(words, {row["id"] for row in rows}, free, access, obj)
    area = rows or near
    if not area or (not rows and _made_one(reg, near, people)):
        return None
    if not paths:
        paths = _anchor_paths(reg, area[:MAX_CANDIDATES])
        named = listed(reg.db, paths)
        if named & people:
            return None
        history_db, by_repo = _history_paths(paths)
        github_people = _github_people(reg) if history_db is not None else {}
    if frequent is None:
        frequent = _frequent(history_db, by_repo, github_people)
        if frequent & people:
            return None
    named |= frequent
    compared, owners = [], {}
    for row in [*rows[:MAX_CANDIDATES], *near][:MAX_CANDIDATES]:
        made_by = reg.decision_owners(row)
        if not made_by & people:
            compared.append(row)
            owners[row["id"]] = made_by
    if not compared or not (named or any(owners.values()) or _anyone(reg, rows)):
        return None
    return Area(compared, owners)


def _anyone(reg: Registry, rows: list[dict]) -> bool:
    return any(reg.decision_owners(row) for row in rows[MAX_CANDIDATES:])


def _paths(obj: dict, anchors: Iterable[dict]) -> list[Path]:
    found = [
        (str(a.get("repo") or obj["repo"] or "").strip(), str(a.get("path") or "").strip())
        for a in anchors
    ]
    return list(dict.fromkeys((repo, path) for repo, path in found if repo and path))


def _anchor_paths(reg: Registry, rows: list[dict]) -> list[Path]:
    return list(dict.fromkeys(p for row in rows for p in _paths(row, reg.anchors(row["id"]))))


def _tied(reg: Registry, obj: dict, fields: dict, access: AccessContext) -> list[dict]:
    """Live shared decisions on the same files, symbols or concepts, best first."""
    ids: dict[str, None] = {}
    for anchor in fields.get("anchors") or []:
        repo = str(anchor.get("repo") or obj["repo"] or "").strip()
        path = str(anchor.get("path") or "").strip()
        name = str(anchor.get("qualified_name") or "").strip()
        ids |= dict.fromkeys(
            reg.objects_on_paths(repo, [path] if path else [], [name] if name else [])
        )
    for concept in fields.get("concepts") or []:
        ids |= dict.fromkeys(reg.concept_members(str(concept).strip()))
    rows: list[dict] = []
    wanted = list(ids)
    for start in range(0, len(wanted), _IN_BATCH):
        batch = wanted[start : start + _IN_BATCH]
        marks = ", ".join("?" for _ in batch)
        rows += reg._select_visible(access, f"id IN ({marks}) AND {_AREA_LIVE}", batch)
    return sorted(rows, key=_candidate_rank)


def _made_one(reg: Registry, rows: list[dict], people: frozenset[str]) -> bool:
    """Whether one of ``rows`` is a decision of ``people``.

    A popular area holds many decisions, so one query per few hundred of them picks
    those that name these people, and only they are read in full.
    """
    sessions = wording._session_systems()
    likely = [
        row
        for row in rows
        if row["source_system"] in sessions or wording.identity(row["author"]) in people
    ]
    left = {row["id"]: row for row in rows}
    ids = list(left)
    for start in range(0, len(ids), _IN_BATCH):
        batch = ids[start : start + _IN_BATCH]
        marks = ", ".join("?" for _ in batch)
        for object_id, raw in reg.db.execute(
            "SELECT source_id, source_labels FROM registry_source_revisions "
            "WHERE source_system = 'registry' AND source_type = 'registry_write' "
            f"AND source_id IN ({marks})",
            batch,
        ):
            labels = json.loads(raw) if isinstance(raw, str) else raw
            if isinstance(labels, dict) and wording.identity(labels.get("owner")) in people:
                likely.append(left[object_id])
    return any(reg.decision_owners(row) & people for row in likely)


# ── the past year's changes ──────────────────────────────────────────────


def _history() -> Any:
    """The dashboard's database, which holds the pull requests; None without a dashboard."""
    return repository_scope.app_db()


def _history_paths(paths: list[Path]) -> tuple[Any, dict[str, list[str]]]:
    """The dashboard and the repository paths it can match against PR history."""
    by_repo: dict[str, list[str]] = {}
    for repo, path in paths[:_MAX_PATHS]:
        if "/" in repo:
            by_repo.setdefault(repo.lower(), []).append(path)
    return (_history() if by_repo else None), by_repo


def _github_people(reg: Registry) -> dict[str, str]:
    return {
        str(login).lower(): wording.identity(person)
        for person, login in reg.db.execute(
            "SELECT person, github_login FROM registry_github_logins"
        )
    }


def _frequent(db: Any, by_repo: dict[str, list[str]], people: dict[str, str]) -> frozenset[str]:
    """People with a fifth or more of the past year's merged PRs to the grouped paths.

    Only a pull request that was reviewed has its files stored. A GitHub login that
    nobody linked to a person names nobody, but its pull requests still count.
    """
    if db is None or not people:
        return frozenset()
    merged: dict[str, int] = {}
    for full_name, files in by_repo.items():
        owner, name = full_name.split("/", 1)
        touches = " OR ".join("r.total_paths LIKE ? ESCAPE '!'" for _ in files)
        rows = db._rows(
            "SELECT LOWER(p.author), r.total_paths FROM pull_requests p "
            "JOIN pr_review_progress r ON r.platform = 'github' AND r.owner = p.owner "
            "AND r.repo = p.repo AND r.pr_number = p.number "
            "WHERE LOWER(p.owner) = ? AND LOWER(p.repo) = ? AND p.merged_at >= ? "
            f"AND ({touches})",  # noqa: S608 - placeholders only
            (owner, name, time.time() - YEAR_SECONDS, *map(_in_json_list, files)),
        )
        for author, changed in rows:
            # LIKE ignores case on SQLite, and a file name does not.
            if any(_covers(file, path) for path in json.loads(changed) for file in files):
                merged[author] = merged.get(author, 0) + 1
    total = sum(merged.values())
    return frozenset(
        people[author]
        for author, count in merged.items()
        if author in people and count >= CHANGE_SHARE * total
    )


def _in_json_list(path: str) -> str:
    """A LIKE pattern for a stored JSON list that names ``path``, or a file under it."""
    text = json.dumps(path)
    if path.endswith("/"):
        text = text[:-1]
    for special in "!%_":
        text = text.replace(special, f"!{special}")
    return f"%{text}%"


# ── page and monitor owners ──────────────────────────────────────────────


def listed(db: Any, paths: Iterable[Path]) -> frozenset[str]:
    """The owners the last page and monitor lists name for ``paths``."""
    found: set[str] = set()
    wanted: dict[str, list[str]] = {}
    for repo, path in paths:
        wanted.setdefault(repo.lower(), []).append(path)
    for repo, files in wanted.items():
        for (raw,) in db.execute("SELECT owners FROM registry_area_owners WHERE repo = ?", (repo,)):
            found.update(
                entry["person"]
                for entry in json.loads(raw)
                if any(_covers(entry["path"], file) for file in files)
            )
    return frozenset(found)


def _covers(owned: str, path: str) -> bool:
    return owned == path or (owned.endswith("/") and path.startswith(owned))


def set_owners(
    reg: Registry, operator: AccessContext, source: str, repo: str, owners: Any, set_by: str
) -> dict:
    """Replace one source's list for one repository. Import operators only.

    A list that is empty or wrong is refused whole, so the last good one stays.
    """
    _access.require_import(operator)
    if source not in SOURCES:
        raise RegistryError(f"source must be one of {', '.join(SOURCES)}")
    repo = str(repo or "").strip().lower()
    if repo.count("/") != 1 or repo.startswith("/") or repo.endswith("/"):
        raise RegistryError("repo must be owner/name")
    if not isinstance(owners, list) or not 0 < len(owners) <= MAX_OWNERS:
        raise RegistryError(f"owners must be a list of 1 to {MAX_OWNERS} entries")
    entries = set()
    for entry in owners:
        path = entry.get("path") if isinstance(entry, dict) else None
        person = wording.identity(entry.get("person")) if isinstance(entry, dict) else ""
        if not isinstance(path, str) or not path.strip() or not person:
            raise RegistryError("each owner needs a path and a person")
        entries.add((path.strip(), person))
    reg.db.execute(
        "INSERT INTO registry_area_owners (source, repo, owners, set_by, set_at) "
        "VALUES (?, ?, ?, ?, ?) ON CONFLICT (source, repo) DO UPDATE SET "
        "owners = excluded.owners, set_by = excluded.set_by, set_at = excluded.set_at",
        (
            source,
            repo,
            json.dumps([{"path": path, "person": person} for path, person in sorted(entries)]),
            set_by,
            reg.clock(),
        ),
    )
    return {"source": source, "repo": repo, "owners": len(entries)}
