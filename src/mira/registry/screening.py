"""The steps a possible conflict with a past decision goes through before a person sees it.

A judge answers each step. ``screen`` then settles the conflict at the first step that
ends it. Only what is left is worth a person's time, and only four things stop work:
production data approval, access control, secrets, and an explicit prohibition by the
owner that names the exact action. Everything else is a note. While the decision checks
are on (``decision_checks``), a real, large conflict that nobody settled stops work, and so does
one that nobody screened.
"""

from __future__ import annotations

import hashlib
import json
import logging
from typing import Any, Literal, NamedTuple, cast

from pydantic import BaseModel, ConfigDict, ValidationError

from mira import decision_checks
from mira.registry import wording

logger = logging.getLogger(__name__)

Action = Literal["note", "ask", "stop"]
CONFLICT_PREFIX = "cfl_"
UNREQUESTED = "unrequested"
PROTECTED = ("production_data", "access_control", "secrets")
# The checks that the background recheck does not take up again by itself.
FINISHED = (
    "(n.conflict_check = 'done' "
    "OR (n.conflict_check = 'partial' AND n.conflict_check_reason = 'candidate_limit'))"
)
# The steps at which a conflict turns out to be small or about something else.
SMALL = ("other_subject", "one_time_pick", "both_hold", "small")

STEPS = """Work through these steps for each conflict and give the answers as "screening":
- "same_subject": true only when both statements rule on the same thing. Shared words, a shared
  feature name or a shared topic are not enough.
- "standing_rule": true when the existing statement is a lasting rule. False for a one-time pick,
  such as a card tap that filed one ticket, approved one plan or merged one change.
- "both_hold": true when a person could follow both statements at once, so the new one refines
  the existing one or adds to it.
- "prohibits_exact_action": true only when the existing statement explicitly forbids an action by
  name and the new statement does that same action. A one-time ban counts for what it named.
  Approving or picking something forbids nothing else.
- "protected": "production_data" when the existing statement requires approval before production
  data is changed, "access_control" when it limits who may do or see something, "secrets" when it
  protects credentials or keys, and the new statement breaks it. Otherwise "none".
- "stakes": a list of what a wrong choice would cost: "money", "access", "safety", "data",
  "hard_to_undo". An empty list when it could simply be changed back."""


class Screening(BaseModel):
    """A judge's answer to each step."""

    model_config = ConfigDict(strict=True)

    same_subject: bool
    standing_rule: bool
    both_hold: bool
    prohibits_exact_action: bool
    protected: Literal["none", "production_data", "access_control", "secrets"]
    stakes: list[Literal["money", "access", "safety", "data", "hard_to_undo"]]


class Outcome(NamedTuple):
    action: Action
    step: str  # The step that ended it.


BOTH_HOLD = Outcome("note", "both_hold")


def read(value: Any) -> dict:
    """The validated steps. Raises ``ValueError`` when one is missing or not valid."""
    try:
        return Screening.model_validate(value).model_dump()
    except ValidationError as exc:
        field = ".".join(map(str, exc.errors()[0]["loc"])) or "it"
        raise ValueError(f'"screening": {field} is missing or not valid') from None


def screen(steps: dict | None, *, replaced: bool = False, answer: str = "") -> Outcome:
    """What happens to one conflict, and at which step that was settled.

    ``replaced``: the same person has a newer recorded decision that asks for this. It lifts
    no protected rule and no prohibition.
    ``answer``: what the person whose work this is already answered to these exact words.

    With the decision checks on, a real, large conflict and one that nobody screened stop
    work, and only a ``supersede`` to these exact words settles them. One that the steps find
    small or about something else is a note in both positions.
    """
    if not decision_checks.on():
        return settled(steps, replaced, answer)
    outcome = settled(steps, answer="supersede" if answer == "supersede" else "")
    return Outcome("stop", "checks_on") if held(outcome.action, outcome.step) else outcome


def held(action: str, step: str) -> bool:
    """Whether the decision checks, while on, hold what ``settled`` says stops nothing by itself."""
    return action == "ask" or step == "not_screened"


def settled(steps: dict | None, replaced: bool = False, answer: str = "") -> Outcome:
    """``screen`` with the decision checks off. This is what is stored, so the switch can change."""
    if steps is None:
        return Outcome("note", "not_screened")
    if not steps["same_subject"]:
        return Outcome("note", "other_subject")
    if steps["both_hold"]:
        return Outcome("note", "both_hold")
    # A person can prohibit this exact action once, for one ticket or one change.
    if not steps["standing_rule"] and not steps["prohibits_exact_action"]:
        return Outcome("note", "one_time_pick")
    if steps["protected"] != "none":
        return Outcome("stop", cast(str, steps["protected"]))
    if answer == "supersede":
        return Outcome("note", "answered")
    if steps["prohibits_exact_action"]:
        return Outcome("stop", "prohibition")
    if not steps["stakes"]:
        return Outcome("note", "small")
    if replaced:
        return Outcome("note", "newer_word")
    if answer:
        return Outcome("note", "answered")
    return Outcome("ask", "large")


# --- What was decided about a conflict -------------------------------------------


class Screened(NamedTuple):
    """What is kept of one screening."""

    action: str
    step: str
    words: str
    noted: bool


def digest(*records: dict) -> str:
    """One name for what these records say now."""
    said = [[record["title"], record["summary"], record["body"]] for record in records]
    return hashlib.sha256(json.dumps(said).encode()).hexdigest()


def save(
    db: Any,
    object_id: str,
    existing_id: str,
    outcome: Outcome,
    now: float,
    *,
    words: str,
    noted: bool,
) -> None:
    """Keep the outcome of a pair of records. The notes stay here, also when nothing is shown.

    ``words``: the ``digest`` of both records. ``noted``: turning the checks on keeps the note.
    """
    logger.info(
        "decision conflict %s with %s: %s (%s)",
        object_id,
        existing_id,
        outcome.action,
        outcome.step,
    )
    db.execute(
        "INSERT INTO registry_conflict_screens (object_id, existing_id, action, step, words, noted, screened_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT (object_id, existing_id) DO UPDATE SET "
        "action = excluded.action, step = excluded.step, words = excluded.words, "
        "noted = excluded.noted, "
        "screened_at = excluded.screened_at",
        (object_id, existing_id, outcome.action, outcome.step, words, int(noted), now),
    )


def outcomes(db: Any, object_id: str) -> dict[str, Screened]:
    """What is kept of each screened conflict of ``object_id``."""
    rows = db.execute(
        "SELECT existing_id, action, step, words, noted FROM registry_conflict_screens WHERE object_id = ?",
        (object_id,),
    )
    return {row[0]: Screened(row[1], row[2], row[3], bool(row[4])) for row in rows}


def compatible(db: Any, object_id: str, existing_id: str, words: str, now: float) -> None:
    """Keep that the new words of a screened pair do not clash.

    What was asked or noted about the old words is over. A stop and a protected rule stay, and
    only a person ends them. The same words that clashed before stay as they were screened.
    """
    before = outcomes(db, object_id).get(existing_id)
    if before is None or before.words == words:
        return
    stays = before.action == "stop" or before.step in PROTECTED
    outcome = Outcome(cast(Action, before.action), before.step) if stays else BOTH_HOLD
    save(db, object_id, existing_id, outcome, now, words=words, noted=False)


def changed(db: Any) -> list[str]:
    """Records with a finished check and an open conflict whose words changed since its screening."""
    rows = db.execute(
        "SELECT s.object_id, s.words, n.title, n.summary, n.body, o.title, o.summary, o.body "
        "FROM registry_conflict_screens s "
        "JOIN registry_relationships r ON r.source_id = s.object_id "
        "AND r.target_id = s.existing_id AND r.type = 'conflicts_with' AND r.status = 'active' "
        "JOIN registry_decisions n ON n.id = s.object_id AND n.status = 'recorded' "
        "JOIN registry_decisions o ON o.id = s.existing_id AND o.status = 'recorded' "
        f"WHERE {FINISHED} ORDER BY s.object_id"  # noqa: S608
    )
    names = ("title", "summary", "body")
    return list(
        dict.fromkeys(
            row[0]
            for row in rows
            if row[1]
            != digest(
                dict(zip(names, row[2:5], strict=True)), dict(zip(names, row[5:8], strict=True))
            )
        )
    )


def conflict_id(
    existing_id: str, clause: str, person: str, relation: str = "", repo: str = ""
) -> str:
    """One name for the same words of one person's work against the same decision.

    It is the same in each of their texts. Another person's work gets its own question, and
    so does work nobody asked for: accepting it says nothing about a contradiction. Case
    counts, since names can differ only by it. ``repo``: the clash is one of that repository,
    or of a session whose repository is not known, because the decision has an exception that
    holds in one repository. No release before migration 055 stored an id.
    """
    words = " ".join(clause.split())
    named = f"{existing_id}\0{wording.identity(person)}\0{words}"
    if relation == UNREQUESTED:
        named += f"\0{UNREQUESTED}"
    if repo:
        named += f"\0in {repo}"
    return CONFLICT_PREFIX + hashlib.sha256(named.encode()).hexdigest()[:24]


def open_question(
    db: Any,
    existing_id: str,
    clause: str,
    ticket: str,
    person: str,
    now: float,
    relation: str = "",
    repo: str = "",
) -> str:
    """Name a conflict of ``person``'s work that they may answer. An earlier answer stays."""
    key = conflict_id(existing_id, clause, person, relation, repo)
    db.execute(
        "INSERT INTO registry_conflict_settlements "
        "(id, existing_id, ticket, person, relation, choice, answered_by, answered_at, created_at) "
        "VALUES (?, ?, ?, ?, ?, '', '', 0, ?) ON CONFLICT (id) DO NOTHING",
        (key, existing_id, ticket.upper(), wording.identity(person), relation, now),
    )
    return key


def settle(
    db: Any,
    existing_id: str,
    clause: str,
    ticket: str,
    person: str,
    choice: str,
    by: str,
    now: float,
) -> None:
    key = open_question(db, existing_id, clause, ticket, person, now)
    answer(db, key, choice, by, now)


def answer(db: Any, key: str, choice: str, by: str, now: float) -> None:
    db.execute(
        "UPDATE registry_conflict_settlements SET choice = ?, answered_by = ?, answered_at = ? "
        "WHERE id = ?",
        (choice, by, now, key),
    )


def question(db: Any, key: str) -> dict | None:
    rows = db.execute(
        "SELECT existing_id, choice, person, relation FROM registry_conflict_settlements "
        "WHERE id = ?",
        (key,),
    )
    names = ("existing_id", "choice", "person", "relation")
    return dict(zip(names, rows[0], strict=True)) if rows else None


def answered(
    db: Any, existing_id: str, clause: str, person: str, relation: str = "", repo: str = ""
) -> str:
    """What was answered to these exact words of ``person``'s work, or "".

    An answer never covers another person's work, or other words against the same decision.
    With no person nothing was answered: ``person`` is then the record itself
    (``Registry._screened``). ``relation``: an answer about unrequested work and one about a
    contradiction never stand in for each other.
    """
    # Without an exact quote nothing says that the words are the same.
    if not wording.identity(person) or not clause.strip():
        return ""
    found = question(db, conflict_id(existing_id, clause, person, relation, repo))
    return found["choice"] if found else ""
