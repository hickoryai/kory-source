"""The owner's switch that lets their work past the decision checks.

It works like turning off merge protection: one action, in force at once, until the
owner turns it back on. It covers the work of the person who set it. Production data
approval, access control and secrets stay enforced (``screening.screen``).

Only a person can set it: from a signed-in dashboard session, or in a chat, where the
gateway must have verified a message the owner typed that asks for exactly this. A
quote that a signed-in agent passes on (``SignedInSessionQuote``) is not enough,
because nothing verified who typed it. Each use is recorded.
"""

from __future__ import annotations

import re
import time
import uuid
from typing import Any

from mira.registry import wording
from mira.registry.decision_evidence import Evidence, OwnerApproval
from mira.registry.model import Actor, Forbidden, RegistryError

MAX_MINUTES = 365 * 24 * 60
RECENT_USES = 50
_ORDER = re.compile(
    r"\W*(?:(?:please|ok|okay|yes|now|just|then|and|go ahead and|i want (?:you )?to|let me)\W+)*"
    r"(?:overrid\w*|bypass\w*|disabl\w*|push past|get past|skip\w*|"
    r"(?:turn|switch|shut)\w*(?: \w+){0,6}? off|(?:turn|switch|shut)\w* off)\b",
    re.I,
)
_CHECKS = re.compile(
    r"\b(?:checks?|gates?|guards?|kory source|rules?|decisions?|protection)\b", re.I
)
_DENIES = re.compile(r"\b(?:not|never|no)\b|n['’]t\b", re.I)


def asks_for_it(text: str) -> bool:
    """Whether a sentence of the owner's message tells us to switch the decision checks off.

    It must open with the order. A question, a condition or a remark about it is no order.
    """
    return any(
        _ORDER.match(part) and _CHECKS.search(part) and not _DENIES.search(part)
        for part in re.findall(r"[^.!?\n]+\??", text)
        if not part.endswith("?")
    )


def person_of(actor: Actor) -> str:
    return wording.identity(actor.owner or actor.sub)


def set_in_chat(
    db: Any, on: bool, actor: Actor, evidence: OwnerApproval | None, *, minutes: Any = None
) -> dict:
    """Set the switch from a chat, on the owner's own verified message."""
    if not isinstance(evidence, Evidence) or not actor.is_human:
        raise Forbidden(
            "only the owner can set this: it needs a message they typed in this session, or their "
            "signed-in dashboard"
        )
    # The gateway forwards the one message that gives the order. In a whole chain, an older
    # order could be for another time.
    if on and not (len(evidence.events) == 1 and asks_for_it(evidence.events[0].text)):
        raise Forbidden("the owner's message does not ask to switch the decision checks off")
    return set_switch(db, on, evidence.subject, "chat", minutes=minutes)


def set_switch(db: Any, on: bool, person: str, source: str, *, minutes: Any = None) -> dict:
    """Set ``person``'s switch. ``minutes`` turns the checks back on by itself."""
    if type(on) is not bool:
        raise RegistryError("on must be true or false")
    if minutes is not None and (type(minutes) is not int or not 0 < minutes <= MAX_MINUTES):
        raise RegistryError(f"minutes must be a whole number from 1 to {MAX_MINUTES}")
    person = wording.identity(person)
    if not person:
        raise Forbidden("no person is named")
    now = time.time()
    until = now + minutes * 60 if on and minutes else 0
    with db.transaction():
        db.execute(
            "INSERT INTO registry_check_overrides (person, active, source, set_at, expires_at) "
            "VALUES (?, ?, ?, ?, ?) ON CONFLICT (person) DO UPDATE SET active = excluded.active, "
            "source = excluded.source, set_at = excluded.set_at, expires_at = excluded.expires_at",
            (person, int(on), source, now, until),
        )
        record(db, person, "switched_on" if on else "switched_off", source)
    return state(db, person)


def active(db: Any, person: str) -> bool:
    """Whether ``person``'s switch is on now. A failed read is no."""
    person = wording.identity(person)
    rows = db.execute(
        "SELECT expires_at FROM registry_check_overrides WHERE person = ? AND active = 1", (person,)
    )
    return bool(person and rows and (not rows[0][0] or rows[0][0] > time.time()))


def record(db: Any, person: str, gate: str, subject: str) -> None:
    """Keep one use: which check it passed, and on what."""
    db.execute(
        "INSERT INTO registry_check_override_uses (id, person, gate, subject, used_at) "
        "VALUES (?, ?, ?, ?, ?)",
        ("ovr_" + uuid.uuid4().hex, wording.identity(person), gate, subject[:300], time.time()),
    )


def state(db: Any, person: str) -> dict:
    """The switch and its newest uses, for its owner."""
    person = wording.identity(person)
    rows = db.execute(
        "SELECT set_at, expires_at FROM registry_check_overrides WHERE person = ?", (person,)
    )
    uses = db.execute(
        "SELECT gate, subject, used_at FROM registry_check_override_uses WHERE person = ? "
        "ORDER BY used_at DESC, id LIMIT ?",
        (person, RECENT_USES),
    )
    on = active(db, person)
    return {
        "on": on,
        "set_at": rows[0][0] if rows else None,
        "expires_at": (rows[0][1] or None) if rows and on else None,
        "still_enforced": ["production_data", "access_control", "secrets"],
        "uses": [{"gate": gate, "subject": subject, "at": at} for gate, subject, at in uses],
    }


def person_of_login(db: Any, login: str) -> str:
    """The dashboard account of a pull request's author, or ''."""
    if not login:
        return ""
    rows = db.execute(
        "SELECT person FROM registry_github_logins WHERE LOWER(github_login) = ?", (login.lower(),)
    )
    return rows[0][0] if len(rows) == 1 else ""
