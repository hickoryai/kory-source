"""Ask before a shared decision changes an area its person did not build.

``put_decision`` holds such a save instead of storing it. The calling agent compares
the held text with the area's decisions, through ``complete_text_decision_check``.
When it changes none of them, the last answer saves it. Otherwise the reply names each
decision, and the person answers through ``resolve_conflict``: ``supersede`` saves the
decision for everybody, ``keep`` drops it. No answer saves nothing.

Two other changes wait the same way: ``supersede_decision``, and a person's switch of their
own Personal decision to shared on the Decisions page. The page has no agent of its own, so
the switch is handed to one of that person's live agent sessions as a message. With no such
session, or no comparison in ``PAGE_COMPARE_SECONDS``, the switch goes through.

No model runs here. The lookup has a short limit inside the save's own time limit, and
when it fails or is too slow the save goes on as if nothing had been found, and so does
a replacement or a switch. The background conflict check still judges that decision.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from contextvars import copy_context
from dataclasses import asdict, dataclass, replace
from types import SimpleNamespace
from typing import Any

from mira.registry import access as _access
from mira.registry import area_authors, busy, decision_notices, text_checks, wording
from mira.registry import tables as _tables
from mira.registry.access import AccessContext, context_for_actor, context_for_dashboard_user
from mira.registry.agent_network import AgentNetwork, claimed_owner, get_network, person_of
from mira.registry.conflicts import judge_statement
from mira.registry.decision_evidence import (
    Event,
    Evidence,
    OwnerApproval,
    canonical_sha256,
)
from mira.registry.model import (
    CLAIM_KINDS,
    LEGACY_CLAIM_KINDS,
    LIVE_STATUSES,
    Actor,
    Forbidden,
    NotFound,
    RegistryError,
)
from mira.registry.pair_comparisons import comparison_revision
from mira.registry.repository_scope import app_db
from mira.registry.save_budget import SaveBudget, SaveTimedOut, SaveUnconfirmed, emit
from mira.registry.service import _TOUCH_LIVE, ConfirmedSave, Registry, _wake_recheck

logger = logging.getLogger(__name__)

PREFIX = "chl_"
CHOICES = ("keep", "supersede", "defer")
# The whole search for an area and its authors, and the write that holds the save.
LOOKUP_SECONDS = 2.0
# How long a held save waits for the agent's comparison, then for the person's answer.
COMPARE_SECONDS = 2 * 60 * 60
ANSWER_SECONDS = 7 * 24 * 60 * 60
# How long a switch on the page waits for each comparison. The person is looking at it.
PAGE_COMPARE_SECONDS = 5 * 60
# A lookup that ran out of time still ends on its own thread, never on a save's.
_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="area-lookup")
_first_look = ThreadPoolExecutor(max_workers=2, thread_name_prefix="area-first-look")
_now = time.time

# ``clear``: compared, and it changes nothing that stands. Only this state, or a question
# whose decisions all ended, is saved without an answer.
_COMPARE, _ASK, _CLEAR = "compare", "ask_person", "clear"
_STRENGTH = {"reverses": 2, "narrows": 1, "widens": 0}
_EFFECTS = {
    "reverses": "The new decision replaces it.",
    "narrows": "It stays in force. The new decision limits it and is linked to it.",
    "widens": "It stays in force. The new decision extends it and is linked to it.",
}
_COMPARE_MESSAGE = (
    "Nothing is saved yet. This area has another author. Answer pending_work with "
    "complete_text_decision_check, with this id as job_id. If no decision is changed, the "
    "last answer saves this one."
)
_ASK_MESSAGE = (
    "Nothing is saved. This decision changes the decisions below, in an area that this person "
    "did not build. Ask the person: name each decision, its author and what changes. If they "
    "confirm, call resolve_conflict with this id and choice supersede: it then applies to "
    "everyone and the earlier authors are told. If they do not want it, choose keep. Without "
    "an answer nothing is saved, so say that. This does not block a push or a pull request."
)
_MORE_MESSAGE = (
    " Not every change is here. First read the rest with complete_text_decision_check: this id "
    "as job_id, and next_result_offset as result_offset."
)
_CLEAR_MESSAGE = (
    "Nothing is saved yet. The comparison is done and changes no decision. Call "
    "complete_text_decision_check with this id as job_id to save it."
)

# What a held change is, beside a save, which has no "change" in its payload.
_REPLACE, _SHARE = "replace", "share"
# The same sentences for them: a save's words, and what stands in their place.
_WORDS = {
    _REPLACE: (
        ("Nothing is saved yet.", "Nothing is replaced yet."),
        ("Nothing is saved.", "Nothing is replaced."),
        ("nothing is saved", "nothing is replaced"),
        ("saves this one", "makes the replacement"),
        ("to save it", "to make the replacement"),
        ("This decision changes", "This replacement changes"),
    ),
    _SHARE: (
        ("Nothing is saved yet.", "The decision is not shared yet."),
        ("Nothing is saved.", "The decision is not shared."),
        ("nothing is saved", "it stays Personal"),
        ("saves this one", "shares this one"),
        ("to save it", "to share it"),
        ("This decision changes", "Sharing this decision changes"),
    ),
}
_HAND_OVER = (
    "Kory Source: on the Decisions page, this person asked to share a decision of theirs in an "
    "area that has another author. Compare it now: call complete_text_decision_check with "
    "job_id {id} and answer its pending_work. If the last reply has challenge ask_person, "
    "tell the person that their answer is needed. They can also give it on that page."
)

_BytesLeft = Callable[[dict], int] | None


class _Changed(RegistryError):
    """What the comparison or the answer was about is no longer what is stored."""

    def __init__(self) -> None:
        super().__init__(
            "a decision that was compared changed meanwhile, so nothing is saved; "
            "send the same change again"
        )


class _AccountWaiting(RegistryError):
    """A separate active account already has a question for this decision."""

    def __init__(self) -> None:
        super().__init__("another account's request to share this decision is still waiting")


def is_challenge(object_id: Any) -> bool:
    return isinstance(object_id, str) and object_id.startswith(PREFIX)


def _people(actor: Actor, evidence: OwnerApproval | None = None) -> frozenset[str]:
    """Every identity of the person a verified call acts for; empty when it names nobody."""
    named = {evidence.subject} if evidence is not None and not actor.owner else set()
    return wording.viewer_for_actor(actor).identities | {wording.identity(n) for n in named}


def _person(actor: Actor, evidence: OwnerApproval | None = None) -> str:
    who = actor.owner or (actor.sub if actor.is_human else "")
    return wording.identity(who or (evidence.subject if evidence is not None else ""))


def _change(row: dict) -> dict:
    """The held replacement or switch, or an empty one for a held save."""
    return row["payload"].get("change") or {"type": ""}


def _worded(row: dict, message: str) -> str:
    for said, instead in _WORDS.get(_change(row)["type"], ()):
        message = message.replace(said, instead)
    return message


# ── holding a change ─────────────────────────────────────────────────────


@dataclass(frozen=True)
class _Asked:
    """A change that may have to wait."""

    # The decision as it would stand, and the anchors and concepts that tie it to an area.
    obj: dict
    fields: dict
    # What the agent compares.
    statement: str
    # Equal for the same change sent again.
    same: dict
    # What carrying it out needs later.
    held: Callable[[], dict]
    key: str = ""
    # Whose question it is, when only the lookup tells.
    person: str = ""
    # The decision it replaces, and those its person already answered about.
    old: dict | None = None
    answered: Callable[[str], bool] = lambda _: False


@dataclass(frozen=True)
class _Caller:
    """Who a held change belongs to: ``principal`` may compare it, ``person`` answers."""

    principal: str
    person: str
    people: frozenset[str]
    access: AccessContext
    # A change on the page is compared by one of this account's agent sessions, sent a message.
    account: dict | None = None
    # A token that may not answer a comparison: its person is asked without one.
    can_compare: bool = True


_Ask = Callable[[Registry], _Asked | None]


async def screen(
    reg: Registry,
    fields: dict,
    actor: Actor,
    evidence: Evidence | None,
    access: AccessContext,
    save: SaveBudget,
    *,
    bytes_left: _BytesLeft = None,
    can_compare: bool = True,
) -> dict | None:
    """The reply for a save that must wait, or None when the save goes on now.

    A confirmed equal save can also be returned as an existing decision.

    ``can_compare`` is false for a caller that may not answer a comparison: a held
    save could then never end, so it goes on as when the check cannot run.
    """
    if (
        not can_compare
        or _access.is_personal(fields)
        or str(fields.get("kind") or "decision") not in ("decision", *LEGACY_CLAIM_KINDS)
        or not _person(actor, evidence)
        or not reg.db.can_write
    ):
        return None
    person = _person(actor, evidence)
    same = {"actor": _stored(actor), "person": person, "fields": fields}

    def ask(reader: Registry) -> _Asked | None:
        obj, key, taken = reader.draft(fields, actor, evidence)
        if taken:
            return None  # a repeat of a stored save
        return _Asked(
            obj,
            fields,
            judge_statement(obj),
            same,
            lambda: {
                "fields": fields,
                "actor": _stored(actor),
                "evidence": _proof(reader, fields, evidence, access),
            },
            key,
        )

    caller = _Caller(actor.sub, person, _people(actor, evidence), access)
    return await _held_in_time(reg, ask, caller, save, bytes_left, same)


async def screen_replacement(
    reg: Registry,
    new_id: str,
    old_id: str,
    actor: Actor,
    owner: OwnerApproval | None,
    access: AccessContext,
    *,
    bytes_left: _BytesLeft = None,
    can_compare: bool = True,
) -> dict | None:
    """The reply for a ``supersede_decision`` that must wait, or None when it goes on now.

    With ``can_compare`` false the question names only the decision to be replaced.
    """
    person = _person(actor, owner)
    if not person or not reg.db.can_write:
        return None
    people = _people(actor, owner)

    def ask(reader: Registry) -> _Asked | None:
        try:
            new, old = (reader.get_visible(i, access) for i in (new_id, old_id))
        except RegistryError:
            return None  # the call itself refuses it, in its own words
        if new["id"] == old["id"] or any(
            row["kind"] not in CLAIM_KINDS
            or row["status"] not in LIVE_STATUSES
            or _access.is_personal(row)
            for row in (new, old)
        ):
            return None
        change = {
            "type": _REPLACE,
            "id": new["id"],
            "old": old["id"],
            "revision": comparison_revision(new),
        }
        return _Asked(
            new,
            _ties(reader, new, access),
            _readable_statement(reader, new, people) if can_compare else "",
            {"actor": _stored(actor), "person": person, "replace": [new["id"], old["id"]]},
            lambda: {"change": change, "actor": _stored(actor)},
            old=old,
            answered=lambda i: i != old["id"] and reader._conflict_answered(new["id"], i),
        )

    caller = _Caller(actor.sub, person, people, access, can_compare=can_compare)
    return await _held_in_time(reg, ask, caller, SaveBudget(), bytes_left)


async def screen_share(
    reg: Registry, object_id: str, scope: str, user: Any, actor: Actor
) -> dict | None:
    """What the page shows for a switch to shared that must wait, or None when it goes on.

    Only a person's switch of their own Personal decision waits. An admin who corrects
    someone else's scope is not asked.
    """
    if scope not in ("repo", "org") or not reg.db.can_write:
        return None
    account = _account(user)
    access = _as_owner(account)

    def ask(reader: Registry) -> _Asked | None:
        now = _own_personal(reader, object_id, access)
        if now is None or (scope == "repo" and not now["repo"]):
            return None
        try:
            reader.require_shareable(now["id"])
        except RegistryError:
            return None
        change = {
            "type": _SHARE,
            "id": now["id"],
            "scope": scope,
            "revision": comparison_revision(now),
        }
        shared = {**now, "scope": scope, "scope_owner": ""}
        return _Asked(
            shared,
            _ties(reader, now, access),
            _readable_statement(reader, shared, access.people),
            _same_share(now),
            lambda: {
                "change": change,
                "actor": _stored(actor),
                "user": account,
            },
            person=now["scope_owner"],
        )

    caller = _Caller("", "", access.people, access, account=account)
    held = await _held_in_time(reg, ask, caller, SaveBudget(), None)
    return held and _on_page(held, scope)


def _own_personal(reg: Registry, object_id: str, access: AccessContext) -> dict | None:
    """The reader's own live Personal decision with this id, if it is one."""
    try:
        obj = reg.get_visible(object_id, access)
    except RegistryError:
        return None
    mine = _access.is_personal(obj) and obj["scope_owner"] in access.people
    return obj if mine and obj["kind"] == "decision" and obj["status"] in LIVE_STATUSES else None


def _same_share(obj: dict) -> dict:
    """One question for each decision: another target scope takes the place of the first."""
    return {"share": obj["id"], "person": obj["scope_owner"]}


def _on_page(reply: dict, scope: str) -> dict:
    """A switch's state for the page, which shows the changes and never the comparison."""
    return {
        "id": reply["id"],
        "challenge": reply["challenge"],
        "scope": scope,
        "changes": reply.get("changes", []),
    }


def _ties(reg: Registry, obj: dict, access: AccessContext) -> dict:
    """What ties a stored decision to an area, as a save's fields name it."""
    concepts = reg.concept_titles([obj["id"]], access)[obj["id"]]
    return {"anchors": reg.anchors(obj["id"]), "concepts": concepts}


def _readable_statement(reg: Registry, obj: dict, people: frozenset[str]) -> str:
    """Its words as this person may read them: another person's typed words stay hidden."""
    rows = [dict(obj)]
    wording.Redactor(reg.db, wording.Viewer(people)).present(rows)
    return judge_statement(rows[0])


def _evidence(proof: dict) -> Evidence:
    events = tuple(Event(**event) for event in proof["events"])
    return Evidence(proof["session"], proof["subject"], events)


async def _held_in_time(
    reg: Registry,
    ask: _Ask,
    caller: _Caller,
    save: SaveBudget,
    bytes_left: _BytesLeft,
    same: dict | None = None,
) -> dict | None:
    """``_hold`` within the time a lookup has. None when it finds nothing, fails or is late.

    With ``same``, an equal save that is confirmed meanwhile is looked for too.
    """
    limit = SaveBudget()
    limit.deadline = min(limit.started + LOOKUP_SECONDS, save.deadline)
    loop = asyncio.get_running_loop()
    digest, before = "", None
    if same is not None:
        seconds = min(LOOKUP_SECONDS / 4, limit.remaining())
        until = time.monotonic() + seconds
        try:
            digest = _digest(same)
            # Read committed state on its own executor before queueing the area lookup.
            first_read = loop.run_in_executor(
                _first_look, copy_context().run, _stored_before, reg, digest, until
            )
            async with asyncio.timeout(seconds):
                before = await first_read
        except Exception as error:
            logger.warning("An equal save is not looked for: %s", type(error).__name__)
    work = loop.run_in_executor(
        _executor, copy_context().run, _hold, *(reg, ask, caller, limit, bytes_left, digest, before)
    )
    work.add_done_callback(lambda done: None if done.cancelled() else done.exception())
    try:
        async with asyncio.timeout(limit.remaining()):
            return await asyncio.shield(work)
    except asyncio.CancelledError:
        limit.abandon()  # nobody would learn of the question
        raise
    except (_Changed, _AccountWaiting):
        raise  # not a failed lookup: the change must not go on unasked
    except Exception as error:
        if limit.abandon():
            # The type only: an error can quote the decision's text.
            logger.warning("A save went on without its area check: %s", type(error).__name__)
            return None
    # Its COMMIT was sent before the time was up, so the question may be stored. The save
    # must not be stored beside it: the same save sent again finds the question.
    try:
        async with asyncio.timeout(limit.commit_remaining()):
            return await asyncio.shield(work)
    except Exception as error:
        logger.warning("A held save was not confirmed: %s", type(error).__name__)
        raise SaveTimedOut() from None


def _hold(
    reg: Registry,
    ask: _Ask,
    caller: _Caller,
    limit: SaveBudget,
    bytes_left: _BytesLeft,
    digest: str,
    before: str | None,
) -> dict | None:
    limit.check()  # its time may have passed while it waited for a thread
    access = caller.access
    with reg.work_reader() as reader:
        asked = ask(reader)
        if asked is None:
            return _twin_reply(reader, digest, before, access)
        digest = digest or _digest(asked.same)
        key, scope = asked.key, asked.obj["scope"]
        waiting = _row(reader, "digest = ?", digest)
        _check_waiting_account(waiting, caller.account)
        reply = None
        if waiting is not None and _usable(reader, waiting, caller, scope):
            reply = _state(reader, waiting, access, bytes_left)
        # The question may have been confirmed while we read it.
        if twin := _twin_reply(reader, digest, before, access):
            return twin
        if reply is not None:
            return reply
        area = area_authors.find(reader, asked.obj, asked.fields, caller.people, access, asked.old)
        payload = _payload(reader, asked, area, caller.can_compare) if area else None
        if payload is None and waiting is None:
            return _twin_reply(reader, digest, before, access)
    if payload is None:
        if waiting is not None:
            with reg.db.save_limits(limit), reg.db.transaction():
                _delete(reg, waiting["id"])
                return _twin_reply(reg, digest, before, access)
        return None
    challenge: dict[str, Any] = {
        "id": PREFIX + uuid.uuid4().hex,
        "digest": digest,
        "principal": caller.principal,
        "person": asked.person or caller.person,
        "state": _COMPARE,
        "deadline_at": 0.0,
        "payload": payload,
    }
    challenge["deadline_at"] = _compare_until(challenge)
    if not caller.can_compare:
        payload["changes"] = _changes(payload)
        challenge.update(state=_ASK, deadline_at=_now() + ANSWER_SECONDS)
    reply = _state(reg, challenge, access, bytes_left)
    network = get_network() if caller.account is not None else None
    # A message is sent under the agent network's own lock, which has to be the first one.
    alone = network._locked() if network else reg.db.transaction()
    with reg.db.save_limits(limit), alone:
        session = (
            _own_session(network, caller.account["username"])
            if network and caller.account
            else None
        )
        if network and session is None:
            return None  # nobody can compare it, so the check does not hold the change
        columns = list(challenge)
        stored = 0
        for _ in range(3):
            # Judged as it is now, under its lock: the one of the lookup may have been
            # answered since, and another call may have stored one.
            now = _row(reg, "digest = ?", digest, lock=True)
            _check_waiting_account(now, caller.account)
            if twin := _twin_reply(reg, digest, before, access):
                return twin
            if now is not None and _usable(reg, now, caller, scope):
                break
            # So is the new one: what it was built from may have changed since the lookup.
            if _sources_changed(reg, challenge, access):
                raise _Changed()
            if now is not None:
                _delete(reg, now["id"])
            reg.db.execute(
                "DELETE FROM registry_challenges WHERE digest = ? AND deadline_at <= ?",
                (digest, _now()),
            )
            stored = reg.db.execute_rowcount(
                f"INSERT INTO registry_challenges ({', '.join(columns)}) "  # noqa: S608
                f"VALUES ({', '.join('?' for _ in columns)}) ON CONFLICT (digest) DO NOTHING",
                tuple({**challenge, "payload": json.dumps(payload)}.values()),
            )
            if stored:
                break  # else another call stored one just now: look at that one
        # The insert can wait for a confirmation that deletes the existing question.
        saved = bool(stored) and _twin_saved(reg, digest, before, key)
        if saved:
            _delete(reg, challenge["id"])
        if stored and network and session:
            sender = Actor("agent", decision_notices.SENDER, owner=session["owner"])
            body = _HAND_OVER.format(id=challenge["id"])
            network.send(sender, {"to": session["id"], "body": body})
    if stored and network and session:
        network.notifier.notify(session["id"])  # ``send`` did so before the commit
    if stored and not saved:
        return reply
    # The same save, sent twice at once: both get the one question.
    with reg.work_reader() as reader:
        if saved:
            return _twin_reply(reader, digest, before, access)
        first = _row(reader, "digest = ?", digest)
        reply = (
            _state(reader, first, access, bytes_left)
            if first is not None and _usable(reader, first, caller, scope)
            else None
        )
        if twin := _twin_reply(reader, digest, before, access):
            return twin
        if reply is None:
            raise _Changed()  # as any unconfirmed question: the save must be sent again
        return reply


def _stored_before(reg: Registry, digest: str, until: float) -> str:
    """The last equal confirmation visible to the first read.

    ``until`` also limits the read in the database, so a stalled one frees its thread.
    """
    with reg.work_reader(deadline=until) as reader:
        return _saved_as(reader, digest)


def _digest(same: dict) -> str:
    """Equal for equal changes, also with half a surrogate pair, which UTF-8 cannot hold.

    Such text in a field that is not stored must not let a save skip its question.
    """
    try:
        return canonical_sha256(same)
    except UnicodeEncodeError:
        return canonical_sha256(json.dumps(same, sort_keys=True))  # escapes it


def _saved_key(digest: str, after: str | None = None) -> str:
    return canonical_sha256(
        {"held_save": digest} if after is None else {"held_save": digest, "after": after}
    )


def _saved_as(reg: Registry, digest: str, after: str | None = None) -> str:
    rows = reg.db.execute(
        "SELECT object_id FROM registry_write_keys WHERE key_sha256 = ?",
        (_saved_key(digest, after),),
    )
    return rows[0][0] if rows else ""


def _keep_saved(reg: Registry, digest: str, object_id: str) -> None:
    """Record the latest confirmation and link its predecessor to it."""
    previous = _saved_as(reg, digest)
    for key in (_saved_key(digest), _saved_key(digest, previous)):
        reg.db.execute(
            "INSERT INTO registry_write_keys (key_sha256, object_id, created_at) "
            "VALUES (?, ?, ?) ON CONFLICT (key_sha256) DO UPDATE SET "
            "object_id = excluded.object_id, created_at = excluded.created_at",
            (key, object_id, _now()),
        )


def _twin(reg: Registry, digest: str, before: str | None) -> str:
    return "" if before is None else _saved_as(reg, digest, before)


def _twin_saved(reg: Registry, digest: str, before: str | None, key: str) -> bool:
    return bool(_twin(reg, digest, before)) or bool(key) and reg.write_key_taken(key)


def _twin_reply(
    reg: Registry, digest: str, before: str | None, access: AccessContext
) -> dict | None:
    twin = _twin(reg, digest, before)
    if not twin:
        return None
    obj = reg.get_visible(twin, access)
    return {
        "object": obj,
        "conflict_check": obj["conflict_check"],
        "conflicts": [],
        "judgments": [],
        "existing": True,
    }


def _usable(reg: Registry, row: dict, caller: _Caller, scope: str) -> bool:
    """Whether this held change is still the one asked for, and ``caller`` can go on with it."""
    return not (
        (caller.account is not None and not _account_holds(row, caller.account["id"]))
        or _settled(reg, row)
        or _outdated(reg, row, caller.access)
        or _change(row).get("scope", scope) != scope
        or (
            not caller.can_compare
            and (row["state"] != _ASK or not row["payload"].get("replacement_only"))
        )
    )


def _own_session(network: AgentNetwork, account: str | None) -> dict | None:
    """The newest live session of this dashboard account that can receive a message.

    ``claimed_owner`` tells accounts apart that differ only by case, so its answer is
    compared as it is.
    """
    if not account:
        return None
    members = network.members()
    for row in network.live_sessions():
        owner = claimed_owner(row, members)
        if owner == account and not int(row["listed_only"]):
            return {**row, "owner": owner}
    return None


def _compare_until(row: dict) -> float:
    share = _change(row)["type"] == _SHARE
    return _now() + (PAGE_COMPARE_SECONDS if share else COMPARE_SECONDS)


def _stored(actor: Actor) -> dict:
    """The writer to save as. GitHub access decides who may call now, not who wrote."""
    kept = asdict(actor)
    del kept["github"]
    return kept


def _writer(row: dict, caller: Actor) -> Actor:
    """The held save's writer, with the GitHub access that ``caller`` has now.

    ``caller`` is that writer, or the person the writer acts for.
    """
    return replace(Actor(**row["payload"]["actor"]), github=caller.github)


def _reads(row: dict, caller: Actor) -> AccessContext:
    """What the call that sent the change may read, by today's policy."""
    if _change(row)["type"] != _SHARE:
        return context_for_actor(_writer(row, caller))
    user = _current_account(row)
    return _as_owner(_account(user)) if user is not None else _access.DENIED


def _current_account(row: dict) -> Any:
    """Look up the original dashboard account by its stable id."""
    stored = row["payload"].get("user")
    accounts = app_db()
    return accounts.get_user(stored["id"]) if accounts is not None and stored else None


def _account_holds(row: dict, user_id: int) -> bool:
    stored = row["payload"].get("user")
    return stored is not None and stored["id"] == user_id


def _check_waiting_account(row: dict | None, account: dict | None) -> None:
    if (
        row is not None
        and account is not None
        and not _account_holds(row, account["id"])
        and _current_account(row) is not None
    ):
        raise _AccountWaiting()


def _acts_for_account(row: dict, actor: Actor, user_id: int | None = None) -> bool:
    """Page calls carry an account id. Tokens follow the network's signed-owner rules."""
    if _change(row)["type"] != _SHARE:
        return True
    if user_id is not None:
        return _account_holds(row, user_id)
    user = _current_account(row)
    return user is not None and person_of(actor, get_network().members()) == user.username


def _account(user: Any) -> dict:
    return {key: getattr(user, key, None) for key in ("id", "username", "email")}


def _as_owner(account: dict) -> AccessContext:
    """What a page's account reads for its own decision: an admin's wider sight plays no part."""
    return context_for_dashboard_user(SimpleNamespace(**account, is_admin=False))


def _payload(reg: Registry, asked: _Asked, area: area_authors.Area, can_compare: bool) -> dict:
    parts: list = []
    batches: list = []
    same: dict = {}
    if can_compare:
        decisions = [row for row in area.decisions if not asked.answered(row["id"])]
        # Other people's decisions, so as anyone may read them: no hand-typed words.
        shown = wording.public_records(reg.db, decisions)
        statements, same = text_checks._distinct(shown)
        parts = text_checks._parts(
            asked.statement, text_checks._TEXT_PART_BYTES, text_checks._PART_OVERLAP_BYTES
        )
        batches = text_checks._batches(statements, text_checks._batch_bytes(parts))
    else:  # the question then names only the decision to be replaced
        decisions = [row for row in area.decisions if asked.old and row["id"] == asked.old["id"]]
    return {
        "kind": "decision",
        "parts": parts,
        "batches": batches,
        "same": same,
        "decisions": {
            row["id"]: [area_authors.shown_author(row, area.owners[row["id"]]), ""]
            for row in decisions
        },
        "owners": {row["id"]: sorted(area.owners[row["id"]]) for row in decisions},
        "revisions": {row["id"]: comparison_revision(row) for row in decisions},
        "answers": {},
        "key": asked.key,
        "replacement_only": not can_compare,
        **asked.held(),
    }


def _proof(
    reg: Registry, fields: dict, evidence: Evidence | None, access: AccessContext
) -> dict | None:
    """The part of a session's messages that the save uses: those that hold its quote."""
    from mira.registry.decision_evidence import attribute

    if evidence is None:
        return None
    used = [
        event
        for event in evidence.events
        if attribute(reg, fields, Evidence(evidence.session, evidence.subject, (event,)), access)
    ]
    return asdict(Evidence(evidence.session, evidence.subject, tuple(used)))


# ── reading a held save ──────────────────────────────────────────────────

_COLUMNS = ("id", "digest", "principal", "person", "state", "deadline_at", "payload")


def _row(
    reg: Registry, where: str, value: str, *, lock: bool = False, late: bool = False
) -> dict | None:
    """One held change. ``late`` also finds one whose time is up."""
    rows = reg.db.execute(
        f"SELECT {', '.join(_COLUMNS)} FROM registry_challenges "  # noqa: S608
        f"WHERE {where} AND deadline_at > ? ORDER BY deadline_at DESC LIMIT 1"
        + (" FOR UPDATE" if lock and reg.db.server else ""),
        (value, 0.0 if late else _now()),
    )
    if not rows:
        return None
    row = dict(zip(_COLUMNS, rows[0], strict=True))
    row["payload"] = json.loads(row["payload"])
    return row


def _missing() -> NotFound:
    return NotFound("no such challenge: it was answered, or its time is up and nothing was saved")


def _state(
    reg: Registry,
    row: dict,
    access: AccessContext,
    bytes_left: _BytesLeft,
    offset: int = 0,
    fragment: int = 0,
) -> dict:
    if row["state"] == _ASK:
        return _ask_reply(reg, row, access, bytes_left, offset, fragment)
    return _compare_reply(row, bytes_left, fragment)


def _compare_reply(row: dict, bytes_left: _BytesLeft, fragment: int = 0) -> dict:
    message = _CLEAR_MESSAGE if row["state"] == _CLEAR else _COMPARE_MESSAGE
    more = {"saved": False, "challenge": _COMPARE, "message": _worded(row, message)}
    room = None if bytes_left is None else lambda page: bytes_left({**more, **page})
    payload = row["payload"]
    page = text_checks._work_page(row["id"], payload, payload["answers"], room, fragment)
    del page["decision_check"]
    return {**more, **page}


def _ask_reply(
    reg: Registry,
    row: dict,
    access: AccessContext,
    bytes_left: _BytesLeft,
    offset: int,
    fragment: int,
) -> dict:
    """The question, as many changes as one reply holds. An offset counts every found change,
    so a decision that ends between two pages hides no other."""
    found = row["payload"]["changes"]
    live = _live(reg, [c["decision_id"] for c in found], access)
    left = [n for n, c in enumerate(found) if n >= offset and c["decision_id"] in live]
    if offset and not left:
        raise RegistryError("invalid result_offset")
    if fragment and left and left[0] != offset:
        raise RegistryError(
            "the decision that this fragment is about has ended; read on without "
            f"fragment_offset, with result_offset {left[0]}"
        )
    titles = wording.public_titles(reg.db, [found[n]["decision_id"] for n in left])
    rows = [
        {
            **found[n],
            "title": titles.get(found[n]["decision_id"], ""),
            "effect": _EFFECTS[found[n]["relation"]],
        }
        for n in left
    ]

    def render(shown: list[dict], omitted: int) -> dict:
        page = {
            "id": row["id"],
            "saved": False,
            "challenge": _ASK,
            "message": _worded(row, _ASK_MESSAGE),
            "changes": shown,
        }
        if omitted:
            page["message"] += _MORE_MESSAGE
            page["changes_remaining"] = omitted
            page["next_result_offset"] = left[len(left) - omitted]
        return page

    room = text_checks._reply_room(bytes_left)
    return text_checks._fit_page(rows, len(rows), render, room, fragment)


def _live(reg: Registry, ids: Iterable[str], access: AccessContext | None) -> dict[str, dict]:
    """The live shared decisions among ``ids`` that ``access`` reads; None reads them all."""
    return _shared(reg, ids, access, f" AND {_TOUCH_LIVE}")


def _shared(
    reg: Registry, ids: Iterable[str], access: AccessContext | None, more: str = ""
) -> dict[str, dict]:
    names = list(ids)
    if not names:
        return {}
    where = f"id IN ({', '.join('?' for _ in names)}) AND {_access.SHARED_SQL}{more}"
    if access is None:
        rows = reg._select(where, names)
    else:
        rows = reg._select_visible(access, where, names)
    return {row["id"]: row for row in rows}


def _standing(reg: Registry, row: dict) -> set[str]:
    """The decisions it changes that are still in force, whoever may read them."""
    return set(_live(reg, [c["decision_id"] for c in row["payload"].get("changes", [])], None))


def _settled(reg: Registry, row: dict) -> bool:
    """Whether every decision that a question names has ended, so nothing is left to ask."""
    return row["state"] == _ASK and not _standing(reg, row)


def _moved(row: dict, live: dict[str, dict]) -> bool:
    """Whether one of these decisions is no longer the text that was compared."""
    revisions = row["payload"]["revisions"]
    return any(comparison_revision(old) != revisions[i] for i, old in live.items())


def _locked_sources(reg: Registry, row: dict) -> tuple[dict[str, dict], set[str]]:
    """The current source rows and their live shared subset, locked until commit."""
    change = _change(row)
    compared = set(row["payload"]["decisions"])
    ids = compared.copy()
    if change["type"]:
        ids.add(change["id"])
    if change["type"] == _REPLACE:
        ids.add(change["old"])
    if not ids:
        return {}, set()
    marks = ", ".join("?" for _ in ids)
    lock = " FOR UPDATE" if reg.db.server else ""  # SQLite already excludes other writers
    # Under MySQL repeatable read an ordinary SELECT could still see a snapshot
    # from before these locks. Validate the rows from the locking statement itself.
    sources, live = {}, set()
    for *values, standing in reg.db.execute(
        f"SELECT {_tables.select_list('decision')}, ({_TOUCH_LIVE}) "  # noqa: S608
        f"FROM registry_decisions WHERE id IN ({marks}) ORDER BY id{lock}",
        sorted(ids),
    ):
        source = reg._row("decision", tuple(values))
        sources[source["id"]] = source
        if standing and not _access.is_personal(source):
            live.add(source["id"])
    return sources, live


def _target_changed(
    row: dict, access: AccessContext, sources: dict[str, dict], live: set[str]
) -> bool:
    change = _change(row)
    if not change["type"]:
        return False
    target = sources.get(change["id"])
    return (
        target is None
        or not _same_target(row, change, target, access)
        or (change["type"] == _REPLACE and change["old"] not in live)
    )


def _sources_changed(reg: Registry, row: dict, access: AccessContext) -> bool:
    """Check the locked source rows before inserting the proposed challenge."""
    sources, live = _locked_sources(reg, row)
    if _target_changed(row, access, sources, live):
        return True
    compared = row["payload"]["decisions"]
    shared = {
        i: source
        for i, source in sources.items()
        if i in compared and not _access.is_personal(source) and _access.visible(source, access)
    }
    return len(shared) < len(compared) or _moved(row, {i: shared[i] for i in live & shared.keys()})


def _outdated(reg: Registry, row: dict, access: AccessContext) -> bool:
    """Whether a comparison shows a text that changed or that ``access`` may not read now.

    One that ended is still what was compared, and no longer counts. A replacement or
    switch is also outdated when it is no longer the one that was asked for.
    """
    return _void(reg, row, access) or (row["state"] != _ASK and _reworded(reg, row, access))


def _reworded(reg: Registry, row: dict, access: AccessContext) -> bool:
    """Whether a decision to compare with changed its text, or ``access`` may not read it now."""
    ids = list(row["payload"]["decisions"])
    return len(_shared(reg, ids, access)) < len(ids) or _moved(row, _live(reg, ids, access))


def _void(reg: Registry, row: dict, access: AccessContext) -> bool:
    """Whether the stored decisions a replacement or switch is about changed meanwhile, or
    ``access`` may no longer read the one whose text is compared."""
    change = _change(row)
    if not change["type"]:
        return False
    try:
        now = reg.get(change["id"])
    except NotFound:
        return True
    return not _same_target(row, change, now, access) or (
        change["type"] == _REPLACE and not _live(reg, [change["old"]], None)
    )


def _same_target(row: dict, change: dict, now: dict, access: AccessContext) -> bool:
    """The replacement or scope switch still names the same visible decision."""
    if not _access.visible(now, access) or comparison_revision(now) != change["revision"]:
        return False
    if change["type"] == _SHARE:
        return _access.is_personal(now) and now["scope_owner"] == row["person"]
    return not _access.is_personal(now)


# ── comparing ────────────────────────────────────────────────────────────


async def compare(
    reg: Registry,
    args: dict,
    actor: Actor,
    evidence: Evidence | None,
    access: AccessContext,
    *,
    bytes_left: _BytesLeft = None,
) -> dict:
    """Take the agent's verdicts. The last one saves the decision or names what it changes."""
    reply = await asyncio.to_thread(
        _take_answers, reg, args, _people(actor, evidence), actor, access, bytes_left
    )
    if reply is not None:
        return reply
    # The save runs with what the first call proved, so only that caller gets here.
    row = await asyncio.to_thread(_row, reg, "id = ?", args["job_id"])
    if row is None:
        raise _missing()
    return await _save(reg, row, [], actor, None)


def _take_answers(
    reg: Registry,
    args: dict,
    people: frozenset[str],
    actor: Actor,
    access: AccessContext,
    bytes_left: _BytesLeft,
) -> dict | None:
    """The next reply, or None when every comparison is done and nothing is changed."""
    messages = text_checks.answers_of(args)
    offset = text_checks.offset_of(args, "result_offset")
    fragment = text_checks.offset_of(args, "fragment_offset")
    with reg.db.transaction():
        row = _row(reg, "id = ?", args["job_id"], lock=True)
        # A switch on the page names no principal: any agent of its person compares it.
        if (
            row is None
            or row["principal"] not in ("", actor.sub)
            or row["person"] not in people
            or not _acts_for_account(row, actor)
            or not _comparable(reg, row, access)
        ):
            raise _missing()
        outdated = _outdated(reg, row, access)
        if outdated:
            _delete(reg, row["id"])
        else:
            if row["state"] == _COMPARE and messages:
                _compared(reg, row, messages)
            if row["state"] == _CLEAR or _settled(reg, row):
                return None
            return _state(reg, row, access, bytes_left, offset, fragment)
    raise _Changed()


def _comparable(reg: Registry, row: dict, access: AccessContext) -> bool:
    """Whether this agent may read its person's decision and all it is compared with.

    The page may read more than an agent's token. The switch then waits for another agent.
    """
    if _change(row)["type"] != _SHARE:
        return True
    try:
        reg.get_visible(_change(row)["id"], access)
    except NotFound:
        return False
    if row["state"] == _ASK:
        return True
    ids = list(row["payload"]["decisions"])
    return _shared(reg, ids, access).keys() == _shared(reg, ids, None).keys()


def _compared(reg: Registry, row: dict, messages: list) -> None:
    """Store the agent's answers. The last one ends the comparison, for good."""
    payload = row["payload"]
    before = dict(payload["answers"])
    for message in messages:
        work_id, answer = text_checks._prepare_answer(payload, message, payload["answers"], {})
        payload["answers"][work_id] = answer
    if payload["answers"] == before:
        return  # nothing new, so the text is not kept longer either
    if _change(row)["type"] != _SHARE:
        row["deadline_at"] = _compare_until(row)
    if not text_checks._open_count(payload, payload["answers"], {}):
        payload["changes"] = _changes(payload)
        row["state"] = _CLEAR
        if _standing(reg, row):
            row.update(state=_ASK, deadline_at=_now() + ANSWER_SECONDS)
    reg.db.execute(
        "UPDATE registry_challenges SET state = ?, deadline_at = ?, payload = ? WHERE id = ?",
        (row["state"], row["deadline_at"], json.dumps(payload), row["id"]),
    )


def _changes(payload: dict) -> list[dict]:
    """One finding for each changed decision: the strongest, then the surest.

    The decision to be replaced is always one of them, also when the agent could not
    compare it: the call itself replaces it. As for the others, a failure asks nothing.
    """
    hits, _, _ = text_checks._comparison_findings(payload, payload["answers"])
    hits.sort(key=lambda hit: (_STRENGTH[hit["relation"]], hit["confidence"]), reverse=True)
    found: dict[str, dict] = {}
    for hit in hits:
        found.setdefault(
            hit["existing_id"],
            {
                "decision_id": hit["existing_id"],
                "author": hit["author"],
                "relation": hit["relation"],
                "text_clause": hit["text_clause"],
                "decision_clause": hit["existing_clause"],
            },
        )
    old = (payload.get("change") or {}).get("old", "")
    if old in found:
        found[old]["relation"] = "reverses"
    elif old:
        found[old] = {
            "decision_id": old,
            "author": payload["decisions"][old][0],
            "relation": "reverses",
            "text_clause": "",
            "decision_clause": "",
        }
    return [found[i] for i in payload["decisions"] if i in found]


# ── the person's answer ──────────────────────────────────────────────────


async def answer(
    reg: Registry,
    challenge_id: str,
    choice: str,
    actor: Actor,
    owner: OwnerApproval | None,
    people: frozenset[str] | None = None,
    *,
    user_id: int | None = None,
) -> dict:
    """The person whose agent sent the decision confirms it, drops it or decides later.

    ``people`` are the identities of a page's account, which its actor does not all name.
    """
    if not actor.is_human:
        raise Forbidden("resolve_conflict needs a person; an agent token cannot answer")
    if choice not in CHOICES:
        raise RegistryError("choice must be keep, supersede, or defer")
    row, changes = await asyncio.to_thread(
        _answerable, reg, challenge_id, choice, actor, people or _people(actor), user_id
    )
    if choice == "supersede":
        return await _save(reg, row, changes, actor, owner)
    dropped = choice == "keep"
    return {
        "id": challenge_id,
        "saved": False,
        "challenge": "dropped" if dropped else _ASK,
        "message": _worded(
            row,
            "Nothing is saved. The earlier decisions stand."
            if dropped
            else "Nothing is saved. The question stays open until its time is up.",
        ),
    }


def _answerable(
    reg: Registry,
    challenge_id: str,
    choice: str,
    actor: Actor,
    people: frozenset[str],
    user_id: int | None,
) -> tuple[dict, list[dict]]:
    with reg.db.transaction():
        row = _row(reg, "id = ?", challenge_id, lock=True, late=choice == "keep")
        if row is None or row["person"] not in people or not _acts_for_account(row, actor, user_id):
            raise _missing()
        # The page shows a late comparison until the background job shares the decision.
        shown = _change(row)["type"] == _SHARE and row["state"] != _ASK
        if row["deadline_at"] <= _now() and not shown:
            raise _missing()
        if choice == "keep":
            _delete(reg, challenge_id)
            return row, []
        if row["state"] != _ASK:
            raise RegistryError("the agent has not compared this decision yet; nothing is saved")
        # Read as the call that was shown them, so that none is left out unsaid.
        found = row["payload"]["changes"]
        live = _live(reg, [c["decision_id"] for c in found], _reads(row, actor))
        if user_id is None and _change(row)["type"] == _SHARE:
            # An agent's token may read less than the page, and then showed less.
            live = _live(reg, live, context_for_actor(actor))
        if choice == "supersede" and _standing(reg, row) - live.keys():
            raise Forbidden(
                "this person's access no longer covers a decision that the question names; "
                "nothing is saved"
            )
        # Also one that it did not change before: its new text was never compared.
        compared = _live(reg, row["payload"]["decisions"], None)
        moved = choice == "supersede" and (
            _moved(row, compared) or _void(reg, row, _reads(row, actor))
        )
        if moved:
            _delete(reg, challenge_id)
    if moved:
        raise _Changed()
    return row, [c for c in found if c["decision_id"] in live]


def _share_row(reg: Registry, object_id: str, access: AccessContext, user_id: int) -> dict | None:
    obj = _own_personal(reg, object_id, access)
    if obj is None:
        return None
    digest = canonical_sha256(_same_share(obj))
    # One whose comparison is late still waits, for the background job that ends it.
    row = _row(reg, "digest = ?", digest, late=True)
    if row is None or not _account_holds(row, user_id):
        return None
    return None if row["state"] == _ASK and row["deadline_at"] <= _now() else row


def share_question(
    reg: Registry, object_id: str, access: AccessContext, user_id: int
) -> dict | None:
    """The state of the reader's own switch of this decision, while it waits."""
    row = _share_row(reg, object_id, access, user_id)
    if row is None or _void(reg, row, access):
        return None
    scope = _change(row)["scope"]
    if row["state"] != _ASK:
        return _on_page({"id": row["id"], "challenge": _COMPARE}, scope)
    return _on_page(_ask_reply(reg, row, access, None, 0, 0), scope)


async def answer_share(
    reg: Registry,
    object_id: str,
    challenge_id: str,
    choice: str,
    actor: Actor,
    access: AccessContext,
    user_id: int,
) -> dict:
    """``answer``, given on the page of the decision that the question is about."""
    row = await asyncio.to_thread(_share_row, reg, object_id, access, user_id)
    if row is None or row["id"] != challenge_id:
        raise _missing()
    return await answer(reg, challenge_id, choice, actor, None, access.people, user_id=user_id)


def end_expired(reg: Registry) -> None:
    """End every held change whose time is up. A background job of each server calls it.

    Unanswered, it is deleted. A switch on the page that no agent compared in time is
    made: a check that did not run holds nothing.
    """
    late = f"principal = '' AND state <> '{_ASK}' AND deadline_at <= ?"
    for (challenge_id,) in reg.db.execute(
        f"SELECT id FROM registry_challenges WHERE {late}",  # noqa: S608
        (_now(),),
    ):
        row = _row(reg, "id = ?", challenge_id, late=True)
        if row is None:
            continue
        try:
            _carry_out(reg, row, [], Actor(**row["payload"]["actor"]), None, unchecked=True)
        except Exception as error:
            # Refused, it is gone. After any other failure the next pass tries again.
            logger.warning("A switch was not made without its check: %s", type(error).__name__)
    reg.db.execute(
        f"DELETE FROM registry_challenges WHERE deadline_at <= ? AND NOT ({late})",  # noqa: S608
        (_now(), _now()),
    )


def _delete(reg: Registry, challenge_id: str) -> bool:
    return bool(
        reg.db.execute_rowcount("DELETE FROM registry_challenges WHERE id = ?", (challenge_id,))
    )


# ── saving ───────────────────────────────────────────────────────────────


async def _save(
    reg: Registry, row: dict, changes: list[dict], person: Actor, owner: OwnerApproval | None
) -> dict:
    """Save the held decision as the call that sent it, with its links, or nothing at all."""
    if _change(row)["type"]:
        return await asyncio.to_thread(_carry_out, reg, row, changes, person, owner)
    payload = row["payload"]
    writer = _writer(row, person)
    access = context_for_actor(writer)
    proof = payload["evidence"]
    evidence = proof and _evidence(proof)

    def finish(new: dict) -> dict:
        now = _row(reg, "id = ?", row["id"], lock=True)
        if now is None:
            raise _missing()  # answered on another connection meanwhile
        with reg._object_locks({new["id"], *now["payload"]["decisions"]}):
            current = _require_unchanged(reg, now, changes, access)
            _delete(reg, row["id"])
            _keep_saved(reg, row["digest"], new["id"])
            if current:
                _apply(reg, new, row, current, person, access, owner)
        return reg.get(new["id"])

    save = SaveBudget()
    try:
        result = await reg.put_object(
            payload["fields"],
            writer,
            evidence=evidence or None,
            access=access,
            save=save,
            confirmed=ConfirmedSave(payload["key"], finish),
        )
    except RegistryError as exc:
        if isinstance(exc, _Changed):
            await asyncio.to_thread(_delete, reg, row["id"])
        save.outcome = (
            "timed_out"
            if isinstance(exc, SaveTimedOut)
            else "unconfirmed"
            if isinstance(exc, SaveUnconfirmed)
            else "refused"
        )
        raise
    finally:
        emit(save)
    if result.get("existing"):  # the same call was stored while this one waited
        await asyncio.to_thread(_delete, reg, row["id"])
    return {"saved": True, "challenge": "confirmed" if changes else "no_change", **result}


def _require_unchanged(
    reg: Registry, now: dict, changes: list[dict], access: AccessContext
) -> list[dict]:
    """Under the locks: nobody edits these between this check and the commit."""
    sources, live = _locked_sources(reg, now)
    named = live.intersection(change["decision_id"] for change in now["payload"].get("changes", []))
    current = [change for change in changes if change["decision_id"] in live]
    compared = live.intersection(now["payload"]["decisions"])
    if (
        now["state"] == _COMPARE
        or not named <= {change["decision_id"] for change in current}
        or any(not _access.visible(sources[i], access) for i in named)
        or _moved(now, {i: sources[i] for i in compared})
        or _target_changed(now, access, sources, live)
    ):
        raise _Changed()
    if now["state"] != _ASK and any(
        i not in sources
        or _access.is_personal(sources[i])
        or not _access.visible(sources[i], access)
        for i in now["payload"]["decisions"]
    ):
        raise _Changed()
    return current


def _carry_out(
    reg: Registry,
    row: dict,
    changes: list[dict],
    person: Actor,
    owner: OwnerApproval | None,
    *,
    unchecked: bool = False,
) -> dict:
    """Make the held replacement or switch, with its links and notices, or nothing at all.

    ``unchecked``: its comparison did not come in time.
    """
    change, writer = _change(row), _writer(row, person)
    new_id, share = change["id"], change["type"] == _SHARE

    def commit() -> dict:
        stored = row["payload"].get("user")
        accounts = app_db() if share else None
        account = accounts.user_for_scope(stored["id"]) if accounts and stored else nullcontext()
        with account as user, reg.db.transaction():
            now = _row(reg, "id = ?", row["id"], lock=True, late=unchecked)
            if now is None or (unchecked and now["deadline_at"] > _now()):
                raise _missing()  # answered on another connection meanwhile
            if share and (user is None or not _account_holds(now, user.id)):
                raise _Changed()
            access = _as_owner(_account(user)) if share else _reads(now, person)
            ends = reg._replacement_ends(new_id)
            with reg._object_locks(
                {
                    new_id,
                    *ends,
                    *now["payload"]["decisions"],
                    *([change["old"]] if not share else []),
                }
            ):
                if not unchecked:
                    current = _require_unchanged(reg, now, changes, access)
                else:
                    sources, live = _locked_sources(reg, now)
                    if _target_changed(now, access, sources, live):
                        raise _Changed()
                    current = []
                _delete(reg, row["id"])
                if share:
                    reg.set_scope(new_id, change["scope"], writer, access)
                if current:
                    _apply(reg, reg.get(new_id), now, current, person, access, owner)
            new = reg.get(new_id)
            if share:
                return {"saved": True, "object": new, "conflict_check": new["conflict_check"]}
            old = reg.get(change["old"])
            applied = old["status"] == "superseded"
            return {"saved": applied, "new": new, "old": old, "applied": applied}

    try:
        done = busy.call(reg.db, commit)
    except RegistryError:
        # Not one that an agent's answer kept waiting after its time was up.
        reg.db.execute(
            "DELETE FROM registry_challenges WHERE id = ? AND deadline_at <= ?",
            (row["id"], _now() if unchecked else row["deadline_at"] + ANSWER_SECONDS),
        )
        raise
    if share:
        _wake_recheck()  # again, now that its transaction is committed
    return {"challenge": "confirmed" if changes else "no_change", **done}


def _apply(
    reg: Registry,
    new: dict,
    row: dict,
    changes: list[dict],
    person: Actor,
    access: AccessContext,
    owner: OwnerApproval | None,
) -> None:
    """Link the new decision to each one it changes and replace only what it reverses."""
    ids = [change["decision_id"] for change in changes]
    with reg._object_locks({new["id"], *ids}):
        new = reg.get(new["id"])
        event, quoted = "challenge_confirmed", list[str]()
        if _change(row)["type"]:
            # Stored before, it keeps who decided it and when. Its person confirmed what it
            # does to others, which does not make an agent's record their own.
            event = "change_confirmed"
        else:
            new.update(decided_by=person.sub, decided_at=reg.clock())
            reg._write(new)
        reg._lifecycle(new, event, person, owner, quoted)
        words = quoted[0] if quoted else ""
        live = _live(reg, ids, access)
        for change in changes:
            old_id, relation = change["decision_id"], change["relation"]
            if old_id not in live:
                continue  # it ended while the person was answering
            if relation == "reverses":
                reg.supersede(new["id"], old_id, person, access, owner=owner)
            else:
                reg._add_rel(
                    new["id"],
                    old_id,
                    "conflicts_with",
                    person,
                    status="kept_both",
                    relation=relation,
                    new_clause=change["text_clause"],
                    existing_clause=change["decision_clause"],
                )
                reg._rel_receipt(
                    new["id"], old_id, "conflicts_with", person, "a person kept both", words
                )
            for earlier in row["payload"]["owners"][old_id]:
                decision_notices.add(reg, earlier, new["id"], old_id, relation, row["person"])
