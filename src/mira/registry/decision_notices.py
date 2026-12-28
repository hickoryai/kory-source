"""Tell the author of an earlier decision that a person confirmed a change to it.

The notice is on the Decisions page until its reader dismisses it, and goes once to
the reader's next agent session as a message. It is never sent to Slack or by email.
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Iterable
from typing import Any

from mira.registry import access as _access
from mira.registry import wording
from mira.registry.access import AccessContext, context_for_actor
from mira.registry.model import LIVE_STATUSES, Actor
from mira.registry.service import _IN_BATCH, Registry

logger = logging.getLogger(__name__)

SENDER = "kory-source"
# One message names this many changes; the page has them all.
MAX_IN_MESSAGE = 10
_EFFECTS = {"reverses": "replaced", "narrows": "narrowed", "widens": "widened"}


def add(reg: Registry, person: str, new_id: str, old_id: str, relation: str, by: str) -> None:
    """Part of the transaction that saves ``new_id``."""
    reg.db.execute(
        "INSERT INTO registry_decision_notices "
        "(id, person, new_id, old_id, relation, changed_by, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT (id) DO NOTHING",
        (_key(person, new_id, old_id), person, new_id, old_id, relation, by, reg.clock()),
    )


def _key(person: str, new_id: str, old_id: str) -> str:
    return hashlib.sha256("\n".join((person, new_id, old_id)).encode()).hexdigest()


def _waiting(
    reg: Registry, people: Iterable[str], access: AccessContext, column: str
) -> list[dict]:
    """Notices to ``people`` with no ``column`` time, oldest first.

    One is left out while its new decision is not live, because the earlier one then
    stands, and while this reader may not read both decisions or one is Personal.
    """
    names = sorted(people)
    if not names:
        return []
    marks = ", ".join("?" for _ in names)
    rows = reg.db.execute(
        "SELECT id, new_id, old_id, relation, changed_by, created_at "
        f"FROM registry_decision_notices WHERE person IN ({marks}) AND {column} = 0 "  # noqa: S608
        "ORDER BY created_at, id",
        names,
    )
    ids = sorted({i for row in rows for i in row[1:3]})
    readable = {}
    for start in range(0, len(ids), _IN_BATCH):
        batch = ids[start : start + _IN_BATCH]
        where = f"id IN ({', '.join('?' for _ in batch)}) AND {_access.SHARED_SQL}"
        for row in reg._select_visible(access, where, batch):
            readable[row["id"]] = row["status"]
    keys = ("notice", "new_id", "old_id", "relation", "by", "created_at")
    return [
        dict(zip(keys, row, strict=True))
        for row in rows
        if readable.get(row[1]) in LIVE_STATUSES and row[2] in readable
    ]


def for_page(reg: Registry, people: Iterable[str], access: AccessContext) -> list[dict]:
    """The notices this reader has not dismissed, with both titles as anyone may read them."""
    found: dict[tuple[str, str], dict] = {}
    for notice in _waiting(reg, people, access, "seen_at"):
        found.setdefault((notice["new_id"], notice["old_id"]), notice)
    titles = wording.public_titles(reg.db, {i for pair in found for i in pair})
    return [
        {
            **{key: value for key, value in notice.items() if key != "notice"},
            "new_title": titles.get(new_id, ""),
            "old_title": titles.get(old_id, ""),
        }
        for (new_id, old_id), notice in found.items()
    ]


def dismiss(reg: Registry, people: Iterable[str], new_id: str, old_id: str) -> None:
    for person in people:
        reg.db.execute(
            "UPDATE registry_decision_notices SET seen_at = ? WHERE id = ? AND seen_at = 0",
            (reg.clock(), _key(person, new_id, old_id)),
        )


def tell_session(network: Any, actor: Actor, address: str) -> None:
    """Send a starting session its person's untold notices. Never fails the session."""
    try:
        _tell(network, actor, address)
    except Exception as exc:
        # The type only: a database error can quote a record's text.
        logger.warning("A session was not told of changed decisions: %s", type(exc).__name__)


def _tell(network: Any, actor: Actor, address: str) -> None:
    from mira.registry import get_registry

    reg, person = get_registry(), wording.identity(network.person(actor))
    if reg is None or not person:
        return
    notices = _waiting(reg, [person], context_for_actor(actor), "told_at")
    if not notices:
        return
    # The claims and the message commit together, under the lock that sending takes: a
    # failure tells nothing and claims nothing, and two sessions do not both tell.
    with network._locked():
        now = reg.clock()
        claimed = [
            notice
            for notice in notices
            if network.db.execute_rowcount(
                "UPDATE registry_decision_notices SET told_at = ? WHERE id = ? AND told_at = 0",
                (now, notice["notice"]),
            )
        ]
        if not claimed:
            return
        sender = Actor("agent", SENDER, owner=person)
        network.send(sender, {"to": address, "body": _message(reg, claimed)})
    network.notifier.notify(address)  # ``send`` did so before the message was committed


def _message(reg: Registry, notices: list[dict]) -> str:
    shown = notices[:MAX_IN_MESSAGE]
    titles = wording.public_titles(reg.db, {n[key] for n in shown for key in ("new_id", "old_id")})
    lines = [
        f"- {n['old_id']} ({titles.get(n['old_id'], '')}) was {_EFFECTS[n['relation']]} by "
        f"{n['new_id']} ({titles.get(n['new_id'], '')}), confirmed by {n['by']}."
        for n in shown
    ]
    if len(notices) > len(shown):
        lines.append(f"- {len(notices) - len(shown)} more are on the Decisions page.")
    return "\n".join(
        [
            "Kory Source: somebody confirmed a change to decisions this person made. "
            "Tell the person. No answer is needed.",
            *lines,
        ]
    )
