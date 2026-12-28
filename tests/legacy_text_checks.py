"""Text-check jobs as the release before the one-prompt check stored them.

A server upgrade can find such jobs in the database, half answered. Production still finishes
them, but no longer creates them. ``seed_legacy_job`` is ``text_checks.submit`` of revision
db045c74, unchanged except that it reaches the module's helpers through ``text_checks``. Tests
call it by name to store an old job, then go on with the production ``work``.

It is not the public entry point. A test of what a new check does calls ``text_checks.submit``.
"""

from __future__ import annotations

import json
import uuid
from hashlib import sha256

from mira.registry import agent_requirements, text_checks
from mira.registry.access import AccessContext
from mira.registry.decision_evidence import Evidence
from mira.registry.model import Actor, RegistryError
from mira.registry.service import Registry


def seed_legacy_job(
    reg: Registry,
    args: dict,
    actor: Actor,
    evidence: Evidence | None,
    access: AccessContext,
    *,
    bytes_left: text_checks._BytesLeft = None,
) -> dict:
    text, session, kind = args["text"], args["session"], args.get("kind", "plan")
    if not isinstance(text, str) or not text.strip():
        raise RegistryError("text must be a non-empty string")
    if not isinstance(session, str) or not session.strip():
        raise RegistryError("session must be a non-empty string")
    if kind not in ("ticket", "plan"):
        raise RegistryError("kind must be ticket or plan")
    ticket = args.get("ticket") or ""
    if not isinstance(ticket, str):
        raise RegistryError("ticket must be a ticket key such as ENG-123")
    person = text_checks._verified_person(actor, evidence)
    if evidence is None or evidence.session != session.strip() or not person:
        return text_checks._decision_check(reasons=["unverified_session"], chain_trusted=False)
    if not reg.db.can_write:
        return text_checks._decision_check(reasons=["review_execution_unavailable"])

    text_checks._prune_expired_jobs(reg)
    job_id = "txt_" + uuid.uuid4().hex
    candidates = reg.text_check_candidates(person, access)
    sentences = agent_requirements.sentences(reg, text, access)
    request: list[dict] = []
    tickets: list[str] = []
    if candidates:
        request, tickets, scope = text_checks._owner_request(
            reg, ticket.strip(), candidates, access
        )
    else:
        scope = "no_owner_decisions"
        if not sentences:
            return text_checks._result_page(
                job_id, text_checks._decision_check(reasons=[scope]), 0, bytes_left
            )
    # The judge reads the exact stored words. Only ``_result`` quotes them, to their typist.
    statements, same = text_checks._distinct(candidates)
    parts = text_checks._parts(text, text_checks._TEXT_PART_BYTES, text_checks._PART_OVERLAP_BYTES)
    limit = text_checks._batch_bytes(parts)
    # With the caller's own credential and access: what one submits never clears a check of another.
    caller = [person, actor.kind, actor.sub, access.cache_key]
    keep = [
        text_checks._digest(caller, ticket.strip().upper(), kind, part) for part in [*parts, ""]
    ]
    told = text_checks._current_instructions()
    # With the judge's instructions: under new ones, the same words are judged again.
    revisions = {
        row["id"]: text_checks._digest(told["compare"], row["id"], text_checks._statement(row))[:16]
        for row in candidates
    }
    wholes = {
        key: text_checks._digest(told["compare"], words)[:16] for key, words in statements.items()
    }
    kept = text_checks._kept(reg, keep)
    judged = {
        decision_id
        for decision_id, statement in statements.items()
        if all(
            text_checks._statement_key(wholes[decision_id], fragment) in kept[scope]
            for fragment in text_checks._parts(statement, limit, text_checks._PART_OVERLAP_BYTES)
            for scope in keep[:-1]
        )
    }
    # Decisions already judged get batches of their own, which need no judge.
    split = (
        {key: words for key, words in statements.items() if (key in judged) is known}
        for known in (False, True)
    )
    payload = {
        "kind": kind,
        "parts": parts,
        "batches": [batch for group in split for batch in text_checks._batches(group, limit)],
        "keep": keep,
        "instructions": told,
        "owner": text_checks._digest("text check owner", person),
        # Of the person alone, because the owner's pick is. It holds what was compared, no answer.
        "covered": text_checks._approval_scope(
            person,
            ticket,
            kind,
            sha256(text.replace("\r\n", "\n").strip().encode()).hexdigest(),
        ),
        "revisions": revisions,
        "wholes": wholes,
        "inputs": {
            "scope": text_checks._digest(
                told["scope"],
                scope,
                tickets,
                [[row["id"], row["date"], row["text"]] for row in request],
            )[:16],
            "citations": text_checks._digest(told["citations"], sentences)[:16],
        },
        "same": same,
        "decisions": {row["id"]: [row["author"], row["source_url"]] for row in candidates},
        "request": request,
        "settlement_dates": {
            row["id"]: row["decided_at"] for row in candidates if row["decided_at"]
        },
        "same_ticket": (
            sorted(reg.decisions_of_tickets(tickets[:1]) & {entry["id"] for entry in request})
            if not scope
            else []
        ),
        "scope": scope,
        "tickets": tickets,
        "sentences": text_checks._sentence_batches(sentences),
    }
    payload["kept"] = answers = text_checks._recall(payload, kept, {})
    done = not text_checks._base_open_count(payload, answers)
    text_checks._note_coverage(reg, payload)
    basis = text_checks._basis(reg, text_checks._coverage(payload, answers))
    deadline = text_checks.time.time() + text_checks.JOB_SECONDS
    page = (
        {}
        if done
        else text_checks._work_page(
            job_id,
            payload,
            answers,
            bytes_left,
            basis=basis,
            revision=text_checks._revision(deadline),
        )
    )
    reg.db.execute(
        "INSERT INTO registry_text_checks (id, principal, person, session, access_key, "
        "deadline_at, payload) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            job_id,
            actor.sub,
            person,
            evidence.session,
            access.cache_key,
            deadline,
            json.dumps(payload),
        ),
    )
    # With every comparison kept, only settlements can be left to judge.
    return (
        text_checks.work(reg, {"job_id": job_id}, actor, evidence, access, bytes_left=bytes_left)
        if done
        else page
    )
