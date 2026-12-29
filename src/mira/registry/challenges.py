"""Ask before a shared decision changes an area its writer did not build.

``put_decision`` holds such a save instead of storing it. The calling agent compares
the held text with the area's decisions, through ``complete_text_decision_check``.
When it changes none of them, the last answer saves it. Otherwise the reply names each
decision, and the person answers through ``resolve_conflict``: ``supersede`` saves the
decision for everybody, ``keep`` drops it. No answer saves nothing.

No model runs here. The lookup has a short limit inside the save's own time limit, and
when it fails or is too slow the save goes on as if nothing had been found. The
background conflict check still judges that decision.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from dataclasses import asdict, replace
from typing import Any

from mira.registry import access as _access
from mira.registry import area_authors, decision_notices, text_checks, wording
from mira.registry.access import AccessContext, context_for_actor
from mira.registry.conflicts import judge_statement
from mira.registry.decision_evidence import Event, Evidence, OwnerApproval, canonical_sha256
from mira.registry.model import (
    LEGACY_CLAIM_KINDS,
    Actor,
    Forbidden,
    NotFound,
    RegistryError,
)
from mira.registry.pair_comparisons import comparison_revision
from mira.registry.save_budget import SaveBudget, SaveTimedOut, SaveUnconfirmed, emit
from mira.registry.service import _TOUCH_LIVE, ConfirmedSave, Registry

logger = logging.getLogger(__name__)

PREFIX = "chl_"
CHOICES = ("keep", "supersede", "defer")
# The whole search for an area and its authors, and the write that holds the save.
LOOKUP_SECONDS = 2.0
# How long a held save waits for the agent's comparison, then for the person's answer.
COMPARE_SECONDS = 2 * 60 * 60
ANSWER_SECONDS = 7 * 24 * 60 * 60
# A lookup that ran out of time still ends on its own thread, never on a save's.
_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="area-lookup")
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

_BytesLeft = Callable[[dict], int] | None


class _Changed(RegistryError):
    """What the comparison or the answer was about is no longer what is stored."""

    def __init__(self) -> None:
        super().__init__(
            "an earlier decision of this area changed meanwhile, so nothing is saved; "
            "send put_decision again"
        )


def is_challenge(object_id: Any) -> bool:
    return isinstance(object_id, str) and object_id.startswith(PREFIX)


def _people(actor: Actor, evidence: Evidence | None = None) -> frozenset[str]:
    """Every identity of the person a verified call acts for; empty when it names nobody."""
    named = {evidence.subject} if evidence is not None and not actor.owner else set()
    return wording.viewer_for_actor(actor).identities | {wording.identity(n) for n in named}


def _person(actor: Actor, evidence: Evidence | None = None) -> str:
    who = actor.owner or (actor.sub if actor.is_human else "")
    return wording.identity(who or (evidence.subject if evidence is not None else ""))


# ── holding a save ───────────────────────────────────────────────────────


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
    limit = SaveBudget()
    limit.deadline = min(limit.started + LOOKUP_SECONDS, save.deadline)
    work = asyncio.get_running_loop().run_in_executor(
        _executor,
        copy_context().run,
        _hold,
        *(reg, fields, actor, evidence, access, limit, bytes_left),
    )
    work.add_done_callback(lambda done: None if done.cancelled() else done.exception())
    try:
        async with asyncio.timeout(limit.remaining()):
            return await asyncio.shield(work)
    except asyncio.CancelledError:
        limit.abandon()  # nobody would learn of the question
        raise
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
    fields: dict,
    actor: Actor,
    evidence: Evidence | None,
    access: AccessContext,
    limit: SaveBudget,
    bytes_left: _BytesLeft,
) -> dict | None:
    limit.check()  # its time may have passed while it waited for a thread
    person = _person(actor, evidence)
    with reg.work_reader() as reader:
        obj, key, taken = reader.draft(fields, actor, evidence)
        if taken:
            return None  # a repeat of a stored save
        digest = canonical_sha256({"actor": _stored(actor), "person": person, "fields": fields})
        waiting = _row(reader, "digest = ?", digest)
        if waiting is not None and not (
            _settled(reader, waiting) or _outdated(reader, waiting, access)
        ):
            return _state(reader, waiting, access, bytes_left)
        area = area_authors.find(reader, obj, fields, _people(actor, evidence), access)
        payload = area and _payload(reader, obj, fields, actor, evidence, access, key, area)
    if payload is None:
        if waiting is not None:
            with reg.db.save_limits(limit), reg.db.transaction():
                _delete(reg, waiting["id"])
        return None
    challenge = {
        "id": PREFIX + uuid.uuid4().hex,
        "digest": digest,
        "principal": actor.sub,
        "person": person,
        "state": _COMPARE,
        "deadline_at": _now() + COMPARE_SECONDS,
        "payload": payload,
    }
    reply = _compare_reply(challenge, bytes_left)
    with reg.db.save_limits(limit), reg.db.transaction():
        reg.db.execute(
            "DELETE FROM registry_challenges WHERE digest = ? AND (deadline_at <= ? OR id = ?)",
            (digest, _now(), waiting["id"] if waiting else ""),
        )
        columns = list(challenge)
        stored = reg.db.execute_rowcount(
            f"INSERT INTO registry_challenges ({', '.join(columns)}) "  # noqa: S608
            f"VALUES ({', '.join('?' for _ in columns)}) ON CONFLICT (digest) DO NOTHING",
            tuple({**challenge, "payload": json.dumps(payload)}.values()),
        )
        # A twin that was confirmed during the lookup took the write key as it deleted its
        # question, and this insert waited for that. The save then finds its record.
        saved = bool(stored and key) and reg.write_key_taken(key)
        if saved:
            _delete(reg, challenge["id"])
    if stored:
        return None if saved else reply
    # The same save, sent twice at once: both get the one question.
    with reg.work_reader() as reader:
        first = _row(reader, "digest = ?", digest)
        if first is None or _settled(reader, first) or _outdated(reader, first, access):
            raise _Changed()  # as any unconfirmed question: the save must be sent again
        return _state(reader, first, access, bytes_left)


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


def _payload(
    reg: Registry,
    obj: dict,
    fields: dict,
    actor: Actor,
    evidence: Evidence | None,
    access: AccessContext,
    key: str,
    area: area_authors.Area,
) -> dict:
    # Other people's decisions, so as anyone may read them: no hand-typed words.
    shown = wording.public_records(reg.db, area.decisions)
    statements, same = text_checks._distinct(shown)
    parts = text_checks._parts(
        judge_statement(obj), text_checks._TEXT_PART_BYTES, text_checks._PART_OVERLAP_BYTES
    )
    return {
        "kind": "decision",
        "parts": parts,
        "batches": text_checks._batches(statements, text_checks._batch_bytes(parts)),
        "same": same,
        "decisions": {
            row["id"]: [_author(row, area.owners[row["id"]]), ""] for row in area.decisions
        },
        "owners": {i: sorted(owners) for i, owners in area.owners.items()},
        "revisions": {row["id"]: comparison_revision(row) for row in area.decisions},
        "answers": {},
        "fields": fields,
        "actor": _stored(actor),
        "evidence": _proof(reg, fields, evidence, access),
        "key": key,
    }


def _author(row: dict, owners: frozenset[str]) -> str:
    """The name to show: an email address before an account id."""
    return min(owners, key=lambda who: ("@" not in who, who), default=row["author"])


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


def _row(reg: Registry, where: str, value: str, *, lock: bool = False) -> dict | None:
    rows = reg.db.execute(
        f"SELECT {', '.join(_COLUMNS)} FROM registry_challenges "  # noqa: S608
        f"WHERE {where} AND deadline_at > ? ORDER BY deadline_at DESC LIMIT 1"
        + (" FOR UPDATE" if lock and reg.db.server else ""),
        (value, _now()),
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
    more = {"saved": False, "challenge": _COMPARE, "message": message}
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
            "message": _ASK_MESSAGE,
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


def _outdated(reg: Registry, row: dict, access: AccessContext) -> bool:
    """Whether a comparison shows a text that changed or that ``access`` may not read now.

    One that ended is still what was compared, and no longer counts.
    """
    if row["state"] == _ASK:
        return False
    ids = list(row["payload"]["decisions"])
    return len(_shared(reg, ids, access)) < len(ids) or _moved(row, _live(reg, ids, access))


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
        if row is None or row["principal"] != actor.sub or row["person"] not in people:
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


def _compared(reg: Registry, row: dict, messages: list) -> None:
    """Store the agent's answers. The last one ends the comparison, for good."""
    payload = row["payload"]
    before = dict(payload["answers"])
    for message in messages:
        work_id, answer = text_checks._prepare_answer(payload, message, payload["answers"], {})
        payload["answers"][work_id] = answer
    if payload["answers"] == before:
        return  # nothing new, so the text is not kept longer either
    row["deadline_at"] = _now() + COMPARE_SECONDS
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
    """One finding for each changed decision: the strongest, then the surest."""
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
    return [found[i] for i in payload["decisions"] if i in found]


# ── the person's answer ──────────────────────────────────────────────────


async def answer(
    reg: Registry,
    challenge_id: str,
    choice: str,
    actor: Actor,
    owner: OwnerApproval | None,
) -> dict:
    """The person whose agent sent the decision confirms it, drops it or decides later."""
    if not actor.is_human:
        raise Forbidden("resolve_conflict needs a person; an agent token cannot answer")
    if choice not in CHOICES:
        raise RegistryError("choice must be keep, supersede, or defer")
    row, changes = await asyncio.to_thread(_answerable, reg, challenge_id, choice, actor)
    if choice == "supersede":
        return await _save(reg, row, changes, actor, owner)
    dropped = choice == "keep"
    return {
        "id": challenge_id,
        "saved": False,
        "challenge": "dropped" if dropped else _ASK,
        "message": "Nothing is saved. The earlier decisions stand."
        if dropped
        else "Nothing is saved. The question stays open until its time is up.",
    }


def _answerable(
    reg: Registry, challenge_id: str, choice: str, actor: Actor
) -> tuple[dict, list[dict]]:
    with reg.db.transaction():
        row = _row(reg, "id = ?", challenge_id, lock=True)
        if row is None or row["person"] not in _people(actor):
            raise _missing()
        if choice == "keep":
            _delete(reg, challenge_id)
            return row, []
        if row["state"] != _ASK:
            raise RegistryError("the agent has not compared this decision yet; nothing is saved")
        # Read as the call that was shown them, so that none is left out unsaid.
        found = row["payload"]["changes"]
        live = _live(reg, [c["decision_id"] for c in found], context_for_actor(_writer(row, actor)))
        if choice == "supersede" and _standing(reg, row) - live.keys():
            raise Forbidden(
                "this person's access no longer covers a decision that the question names; "
                "nothing is saved"
            )
        # Also one that it did not change before: its new text was never compared.
        compared = _live(reg, row["payload"]["decisions"], None)
        moved = choice == "supersede" and _moved(row, compared)
        if moved:
            _delete(reg, challenge_id)
    if moved:
        raise _Changed()
    return row, [c for c in found if c["decision_id"] in live]


def delete_expired(reg: Registry) -> int:
    """Delete every held save whose time is up. A background job of each server calls it."""
    return reg.db.execute_rowcount(
        "DELETE FROM registry_challenges WHERE deadline_at <= ?", (_now(),)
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
    payload = row["payload"]
    writer = _writer(row, person)
    access = context_for_actor(writer)
    proof = payload["evidence"]
    evidence = proof and Evidence(
        proof["session"], proof["subject"], tuple(Event(**e) for e in proof["events"])
    )

    def finish(new: dict) -> dict:
        now = _row(reg, "id = ?", row["id"], lock=True)
        if now is None:
            raise _missing()  # answered on another connection meanwhile
        agreed = {change["decision_id"] for change in changes}
        with reg._object_locks({new["id"], *now["payload"]["decisions"]}):
            # Under the locks: nobody edits these between this check and the commit.
            if (
                now["state"] == _COMPARE
                or not _standing(reg, now) <= agreed
                or _moved(now, _live(reg, now["payload"]["decisions"], None))
                or _outdated(reg, now, access)
            ):
                raise _Changed()
            _delete(reg, row["id"])
            if changes:
                _apply(reg, new, row, changes, person, access, owner)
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
        new.update(decided_by=person.sub, decided_at=reg.clock())
        reg._write(new)
        reg._lifecycle(new, "challenge_confirmed", person, owner)
        words = reg._current_words(new["id"]) if owner else ""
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
