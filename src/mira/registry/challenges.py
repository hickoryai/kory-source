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
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from dataclasses import asdict
from typing import Any

from mira.registry import access as _access
from mira.registry import area_authors, decision_notices, text_checks, wording
from mira.registry.access import AccessContext, context_for_actor
from mira.registry.conflicts import judge_statement
from mira.registry.decision_evidence import Event, Evidence, OwnerApproval, canonical_sha256
from mira.registry.model import Actor, Forbidden, NotFound, RegistryError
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

_COMPARE, _ASK = "compare", "ask_person"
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

_BytesLeft = Callable[[dict], int] | None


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
) -> dict | None:
    """The reply for a save that must wait, or None when the save goes on now."""
    if (
        _access.is_personal(fields)
        or str(fields.get("kind") or "decision") != "decision"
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
    try:
        async with asyncio.timeout(limit.remaining()):
            return await asyncio.shield(work)
    except Exception as error:
        failure = error
        if not limit.abandon():
            # Its COMMIT was sent before the time was up. Without this wait the save
            # would be stored and its question would stay.
            try:
                async with asyncio.timeout(limit.commit_remaining()):
                    return await work
            except Exception as late:
                failure = late
        work.add_done_callback(lambda done: None if done.cancelled() else done.exception())
        # The type only: an error can quote the decision's text.
        logger.warning("A save went on without its area check: %s", type(failure).__name__)
        return None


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
        digest = canonical_sha256({"actor": asdict(actor), "person": person, "fields": fields})
        waiting = _row(reader, "digest = ?", digest)
        if waiting is not None and not _settled(reader, waiting, access):
            return _state(reader, waiting, access, bytes_left)
        area = area_authors.find(reader, obj, fields, _people(actor, evidence), access)
        if area is None:
            return None
        payload = _payload(reader, obj, fields, actor, evidence, access, key, area)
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
        columns = list(challenge)
        reg.db.execute(
            f"INSERT INTO registry_challenges ({', '.join(columns)}) "  # noqa: S608
            f"VALUES ({', '.join('?' for _ in columns)})",
            tuple({**challenge, "payload": json.dumps(payload)}.values()),
        )
    return reply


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
        "actor": asdict(actor),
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
    reg: Registry, row: dict, access: AccessContext, bytes_left: _BytesLeft, fragment: int = 0
) -> dict:
    if row["state"] == _ASK:
        return _ask_reply(reg, row, access)
    return _compare_reply(row, bytes_left, fragment)


def _compare_reply(row: dict, bytes_left: _BytesLeft, fragment: int = 0) -> dict:
    more = {"saved": False, "challenge": _COMPARE, "message": _COMPARE_MESSAGE}
    room = None if bytes_left is None else lambda page: bytes_left({**more, **page})
    payload = row["payload"]
    page = text_checks._work_page(row["id"], payload, payload["answers"], room, fragment)
    del page["decision_check"]
    return {**more, **page}


def _ask_reply(reg: Registry, row: dict, access: AccessContext) -> dict:
    changes = _standing(reg, row, access)
    titles = wording.public_titles(reg.db, [c["decision_id"] for c in changes])
    return {
        "id": row["id"],
        "saved": False,
        "challenge": _ASK,
        "message": _ASK_MESSAGE,
        "changes": [
            {
                **change,
                "title": titles.get(change["decision_id"], ""),
                "effect": _EFFECTS[change["relation"]],
            }
            for change in changes
        ],
    }


def _live(reg: Registry, ids: list[str], access: AccessContext) -> dict[str, dict]:
    if not ids:
        return {}
    marks = ", ".join("?" for _ in ids)
    where = f"id IN ({marks}) AND {_TOUCH_LIVE} AND {_access.SHARED_SQL}"
    return {row["id"]: row for row in reg._select_visible(access, where, ids)}


def _standing(reg: Registry, row: dict, access: AccessContext) -> list[dict]:
    """The found changes whose earlier decision is still in force and readable."""
    changes = row["payload"].get("changes", [])
    live = _live(reg, [c["decision_id"] for c in changes], access)
    return [c for c in changes if c["decision_id"] in live]


def _settled(reg: Registry, row: dict, access: AccessContext) -> bool:
    """Whether every decision that a question names has ended, so nothing is left to ask."""
    return row["state"] == _ASK and not _standing(reg, row, access)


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
    fragment = text_checks.offset_of(args, "fragment_offset")
    with reg.db.transaction():
        row = _row(reg, "id = ?", args["job_id"], lock=True)
        if row is None or row["principal"] != actor.sub or row["person"] not in people:
            raise _missing()
        payload = row["payload"]
        if row["state"] == _COMPARE:
            for message in messages:
                work_id, answer = text_checks._prepare_answer(
                    payload, message, payload["answers"], {}
                )
                payload["answers"][work_id] = answer
            row["deadline_at"] = _now() + COMPARE_SECONDS
            done = not text_checks._open_count(payload, payload["answers"], {})
            if done:
                payload["changes"] = _changes(payload)
                if _standing(reg, row, access):
                    row.update(state=_ASK, deadline_at=_now() + ANSWER_SECONDS)
            reg.db.execute(
                "UPDATE registry_challenges SET state = ?, deadline_at = ?, payload = ? "
                "WHERE id = ?",
                (row["state"], row["deadline_at"], json.dumps(payload), row["id"]),
            )
            if done and row["state"] == _COMPARE:
                return None
        elif _settled(reg, row, access):
            return None
        return _state(reg, row, access, bytes_left, fragment)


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
        access = context_for_actor(Actor(**row["payload"]["actor"]))
        changes = _standing(reg, row, access)
        live = _live(reg, [c["decision_id"] for c in changes], access)
        moved = any(
            comparison_revision(live[c["decision_id"]])
            != row["payload"]["revisions"][c["decision_id"]]
            for c in changes
        )
        if choice == "supersede" and moved:
            _delete(reg, challenge_id)
    if choice == "supersede" and moved:
        raise RegistryError(
            "an earlier decision changed after the question was asked, so nothing is saved; "
            "send put_decision again"
        )
    return row, changes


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
    writer = Actor(**payload["actor"])
    access = context_for_actor(writer)
    proof = payload["evidence"]
    evidence = proof and Evidence(
        proof["session"], proof["subject"], tuple(Event(**e) for e in proof["events"])
    )

    def finish(new: dict) -> dict:
        if not _delete(reg, row["id"]):
            raise _missing()  # answered on another connection meanwhile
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
