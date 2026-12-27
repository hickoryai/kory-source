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
_LEAD = (
    r"[\s*•-]*(?:(?:please|ok|okay|yes|now|just|then|and|go ahead and|i want (?:you )?to|let me)"
    r"[\s,.:!-]+)*"
)
_TARGET = (
    r"(?:(?:all|the|my|our|your|these|those|this|that|any|every|of|past|earlier|owner)\s+)*"
    r"(?:(?:kory source|decision|registry)(?:['’]s)?\s+)*"
    r"(?:checks?|gates?|guards?|checking|kory source)"
)
_MINUTES = {"minute": 1, "hour": 60, "day": 24 * 60, "week": 7 * 24 * 60}
_FOR_TIME = r"for\s+(?:the\s+next\s+)?(?P<count>an?|\d{1,6})\s+(?P<unit>minute|hour|day|week)s?"
# The order may say for whom and for how long, or go on with another one. Any other word right
# after the checks makes them part of a different object, such as "the checks page".
_REST = (
    r"(?:\s+(?:off|please|now|again|completely|entirely|for\s+me|for\s+my\s+work|for\s+now"
    rf"|{_FOR_TIME}))*"
    r"(?:\s*$|\s*[,;:(–—-]\s*(?P<more>.*)|\s+(?:and|so)\b(?P<next>.*))"
)
_ORDER = re.compile(
    _LEAD
    + rf"(?:(?:override|bypass|disable|skip|push past|get past)\s+{_TARGET}"
    + rf"|(?:turn|switch|shut)\s+(?:off\s+{_TARGET}|{_TARGET}\s+off))"
    + _REST,
    re.I | re.S,
)
_DENIES = re.compile(r"\b(?:not|never|no)\b|n['’]t\b", re.I)
_CONDITION = re.compile(
    r"\b(?:if|when|whenever|once|unless|after|before|while|as soon as|as long as|in case|"
    r"provided|providing|assuming|should|would|could|might|may|only)\b",
    re.I,
)
# An end or a limit that the server cannot keep. The switch would stay on past it, or cover more.
_LIMIT = re.compile(
    r"\b(?:until|till|during|except|excluding|apart from|for|on|in|by|today|tonight|tomorrow|"
    r"this|just|minutes?|hours?|days?|weeks?)\b",
    re.I,
)
# A short sentence that only sets a limit for the one after it, such as "For this ticket only."
_LIMITS_THE_NEXT = re.compile(
    r"[\s*•-]*(?:for|during|only|unless|except|until|till|if|when|whenever|once|after|"
    r"before|while|as|on|in|by|at|from|starting|just|today|tonight|tomorrow|later|next|this\s+"
    r"(?:ticket|time|week|morning|afternoon|evening|session|release|pr))\b\W*(?:\s+\S+){0,7}\s*",
    re.I,
)
_COURTESY = re.compile(
    r"\W*(?:thanks|thank you|thx|please|cheers)(?:\s+(?:a lot|so much))?\W*", re.I
)


def _sentences(text: str) -> list[str]:
    """The sentences of a message. A line break ends none, so a condition stays with its order.

    Quoted lines and code blocks are someone else's words or an example.
    """
    text = re.sub(r"^[ \t]*(```|~~~).*?(?:^[ \t]*\1[^\n]*$|\Z)", "\n\n", text, flags=re.M | re.S)
    text = re.sub(r"^[ \t]*>.*$", "\n", text, flags=re.M)
    # The period of a list number ends no sentence either.
    text = re.sub(r"^([ \t]*)\d+[.)][ \t]+", r"\1- ", text, flags=re.M)
    # A blank line ends a sentence, unless the line before it introduces what follows.
    parts = re.split(r"(?<![:,;\s])\s*\n\s*\n\s*", text)
    return [
        found for part in parts for found in re.findall(r"[^.!?]+[.!?]*", part) if found.strip()
    ]


def order(text: str) -> tuple[bool, int]:
    """Whether the owner's message orders the decision checks off, and for how many minutes.

    Zero minutes is until they turn them on again. A sentence must open with the order, and
    the checks must be what is switched off. A question, a condition, a quote or a remark
    about it is no order, and neither is one with a limit the server cannot keep. The order
    must also end the message: what follows could limit it or take it back.
    """
    sentences = _sentences(text)
    while sentences and _COURTESY.fullmatch(sentences[-1]):
        sentences.pop()
    if not sentences or (len(sentences) > 1 and _LIMITS_THE_NEXT.fullmatch(sentences[-2])):
        return False, 0
    said = sentences[-1].rstrip(".! \n\t")
    if "?" in said or _DENIES.search(said) or _CONDITION.search(said):
        return False, 0
    found = _ORDER.fullmatch(said)
    if not found or _LIMIT.search(found["more"] or found["next"] or ""):
        return False, 0
    if not found["unit"]:
        return True, 0
    count = 1 if found["count"].lower() in ("a", "an") else int(found["count"])
    # Of two times, nothing says which one the owner means.
    if not count or len(re.findall(_FOR_TIME, said, re.I)) > 1:
        return False, 0
    return True, count * _MINUTES[found["unit"].lower()]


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
    if on:
        # The gateway forwards the one message that gives the order. In a whole chain, an older
        # order could be for another time.
        asked, limit = order(evidence.events[0].text) if len(evidence.events) == 1 else (False, 0)
        if not asked:
            raise Forbidden(
                "the owner's message does not end with a plain order to switch the decision checks "
                "off, or it sets a limit that cannot be kept. A time such as `for 2 hours` can. "
                "The Decisions page has the switch too"
            )
        if limit:
            # What the agent passes may shorten the owner's time, never stretch it.
            _check_minutes(minutes)
            minutes = limit if minutes is None else min(minutes, limit)
    return set_switch(db, on, evidence.subject, "chat", minutes=minutes)


def _check_minutes(minutes: Any) -> None:
    if minutes is not None and (type(minutes) is not int or not 0 < minutes <= MAX_MINUTES):
        raise RegistryError(f"minutes must be a whole number from 1 to {MAX_MINUTES}")


def set_switch(db: Any, on: bool, person: str, source: str, *, minutes: Any = None) -> dict:
    """Set ``person``'s switch. ``minutes`` turns the checks back on by itself."""
    if type(on) is not bool:
        raise RegistryError("on must be true or false")
    _check_minutes(minutes)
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
