"""Which child tickets count on a Roadmap item.

A ticket filed under an item's ticket counts on that item, at every depth. A
ticket with its own link to an item counts only where it is linked, and its own
children follow it. ``_linked`` is the one place that says what "its own link"
means: add a new way of linking work to it.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterable

from mira.registry.db import RegistryDB
from mira.registry.service import _OPERATIVE_REL

_IN_BATCH = 500
_NAME = r"[A-Za-z0-9._:-]+/[A-Za-z0-9._:-]+"
# A line of a ticket or pull request body that names a roadmap item.
_MARKER = re.compile(rf"(?im)^[ \t]*Roadmap-Item:[ \t]*`?({_NAME})`?[ \t]*\r?$")


def signals_enabled() -> bool:
    return os.environ.get("KORY_SOURCE_ROADMAP_SIGNALS", "").strip().lower() not in ("0", "off")


def marked_items(text: str) -> set[str]:
    return set(_MARKER.findall(text or ""))


def marked_work(db: RegistryDB) -> dict[str, set[str]]:
    """Ticket work id -> the items its body names."""
    if not signals_enabled():
        return {}
    found = db.execute(
        "SELECT id, body FROM registry_work WHERE LOWER(body) LIKE ? AND status <> 'retired'",
        ["%roadmap-item:%"],
    )
    return {work: names for work, body in found if (names := marked_items(body))}


def _select(db: RegistryDB, sql: str, values: Iterable[str], before: tuple = ()) -> list[tuple]:
    """``sql`` holds ``{marks}`` for an IN list; ``before`` are the parameters ahead of it."""
    ordered = sorted(set(values))
    out: list[tuple] = []
    for start in range(0, len(ordered), _IN_BATCH):
        batch = ordered[start : start + _IN_BATCH]
        out += db.execute(sql.format(marks=", ".join("?" for _ in batch)), [*before, *batch])
    return out


def _item_names(db: RegistryDB) -> set[str]:
    return {
        f"{road}/{key}"
        for road, key in db.execute(
            "SELECT r.roadmap_key, i.item_key FROM roadmap_items i "
            "JOIN roadmap_roadmaps r ON r.id = i.roadmap_id WHERE i.dropped = 0"
        )
    }


def _linked(
    db: RegistryDB, works: Iterable[str], marked: dict[str, set[str]], named: set[str]
) -> set[str]:
    """Those of ``works`` with their own link to an item, on any roadmap."""
    works = set(works)
    by_body = {work for work in works if marked.get(work, set()) & named}
    return by_body | {
        r[0]
        for r in _select(
            db,
            "SELECT l.work_id FROM roadmap_work_links l "
            "JOIN roadmap_items i ON i.id = l.item_id "
            "WHERE i.dropped = 0 AND l.origin <> ? AND l.work_id IN ({marks})",
            works,
            ("" if signals_enabled() else "session",),
        )
    }


def inherited(
    db: RegistryDB, own: dict[str, set[str]], marked: dict[str, set[str]] | None = None
) -> dict[str, dict[str, tuple[str, str]]]:
    """For each item's own work ids: child id -> (its parent, the linked work above it).

    ``marked`` is ``marked_work``'s answer, when the caller has read it.
    """
    out: dict[str, dict[str, tuple[str, str]]] = {item: {} for item in own}
    children: dict[str, list[str]] = {}
    linked: set[str] = set()
    pending = set().union(*own.values()) if own else set()
    seen: set[str] = set()
    named: set[str] | None = None  # the items that exist, read once when needed
    while pending:
        seen |= pending
        found = _select(
            db,
            "SELECT r.source_id, r.target_id FROM registry_relationships r "  # noqa: S608
            f"WHERE r.type = 'parent_of' AND {_OPERATIVE_REL} AND r.source_id IN ({{marks}})",
            pending,
        )
        for parent, child in found:
            children.setdefault(parent, []).append(child)
        below = {child for _, child in found}
        if below:
            if named is None:
                marked = marked_work(db) if marked is None else marked
                named = _item_names(db) if marked else set()
            linked |= _linked(db, below, marked, named)
        # A linked child is walked only from its own link.
        pending = below - linked - seen
    for item, works in own.items():
        stack = [(work, work) for work in sorted(works)]
        while stack:
            parent, root = stack.pop()
            for child in children.get(parent, ()):
                if child in works or child in linked or child in out[item]:
                    continue
                out[item][child] = (parent, root)
                stack.append((child, root))
    return out
