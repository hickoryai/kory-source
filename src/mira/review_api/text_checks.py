"""Requester jobs that compare MCP ticket or plan text with registry decisions."""

from __future__ import annotations

import json
import time
from dataclasses import asdict
from typing import Any

from mira.llm.kory import RouterTransportError
from mira.registry import get_registry
from mira.registry.access import AccessContext, context_for_actor
from mira.registry.conflicts import judge_messages, parse_judgment
from mira.registry.decision_evidence import Evidence
from mira.registry.model import Actor, RegistryError
from mira.registry.service import TEXT_CHECK_LIMIT, text_check_result
from mira.registry.wording import identity, viewer_for_actor
from mira.review_api import service
from mira.review_api.runner import JobOutcome, StageCallback, requester_transport
from mira.review_api.store import ReviewJob, ReviewJobStore

# Allow time for a client poll and a seat response. One attempt per candidate.
WORK_TIMEOUT_SECONDS = 60


def submit_text_check(
    args: dict, actor: Actor, evidence: Evidence | None, access: AccessContext, evidence_key: str
) -> dict:
    text, session, kind = args["text"], args["session"], args.get("kind", "plan")
    if not isinstance(text, str) or not text.strip():
        raise RegistryError("text must be a non-empty string")
    if not isinstance(session, str) or not session.strip():
        raise RegistryError("session must be a non-empty string")
    if kind not in ("ticket", "plan"):
        raise RegistryError("kind must be ticket or plan")
    session = session.strip()
    if evidence is None or evidence.session != session or not identity(evidence.subject):
        return text_check_result(text, reason="unverified_session", chain_trusted=False)

    svc = service.current()
    if svc is None or svc.executor is None:
        return text_check_result(text, reason="review_execution_unavailable")

    # Preserve the verified scope and only the session identifiers from the
    # chain. A worker on another instance can derive the same registry access.
    payload = {
        "actor": asdict(actor),
        "access_key": access.cache_key,
        "evidence_key": evidence_key,
        "owner": identity(evidence.subject),
        "sessions": tuple(dict.fromkeys((session, *(event.session for event in evidence.events)))),
        "kind": kind,
        "text": text[: TEXT_CHECK_LIMIT + 1],
    }
    job = svc.store.create(
        principal=actor.sub,
        owner="",
        repo="",
        pr_number=0,
        head_sha="",
        base_sha="",
        max_queued=svc.settings.max_queued,
        text_check_json=json.dumps(payload),
    )
    if job is None:
        return text_check_result(text, reason="review_queue_full")
    svc.executor.wake()
    return {
        "id": job.id,
        "state": job.state,
        "status_url": f"{svc.settings.public_url}/api/reviews/{job.id}",
        "execution_mode": job.execution_mode,
    }


def owns_text_check(job: ReviewJob, actor: Actor, evidence_key: str) -> bool:
    payload = json.loads(job.text_check_json)
    return (
        payload["actor"] == asdict(actor)
        and payload["evidence_key"] == evidence_key
        and payload["access_key"] == context_for_actor(actor).cache_key
    )


async def run_text_check(
    job: ReviewJob, store: ReviewJobStore, set_stage: StageCallback
) -> JobOutcome:
    payload = json.loads(job.text_check_json)
    actor = Actor(**payload["actor"])
    access = context_for_actor(actor)
    if access.cache_key != payload["access_key"]:
        return JobOutcome(
            "failed", "registry_scope_changed", "Registry access changed after submission."
        )
    registry = get_registry()
    if registry is None:
        return JobOutcome("failed", "registry_unavailable", "The registry is unavailable.")

    calls: list[dict[str, Any]] = []
    transport = requester_transport(store, job.id)

    async def judge(new: dict, candidate: dict) -> dict | str:
        messages = judge_messages(new, candidate)
        prompt = (
            "Compare the supplied statements using only the quoted evidence. "
            "Do not use tools, files, or commands.\n\n"
            + "\n\n".join(message["content"] for message in messages)
        )
        started = time.monotonic()
        call: dict[str, Any] = {"requested_model": "auto", "actual_model": "unknown", "attempts": 1}
        try:
            answer = await transport(
                {
                    "body": {
                        "prompt": prompt,
                        "model": "auto",
                        "timeout_seconds": WORK_TIMEOUT_SECONDS,
                    }
                }
            )
            call["actual_model"] = answer["actual_model"]
            verdict = parse_judgment(answer["text"])
            call["state"] = "ok"
            return verdict
        except RouterTransportError as exc:
            call["state"] = exc.kind
            call["actual_model"] = exc.body.get("actual_model", "unknown")
            if exc.kind == "timeout":
                return "judge_timeout" if exc.body else "unanswered"
            return "judge_error"
        except ValueError:
            call["state"] = "bad_response"
            return "judge_error"
        finally:
            call["wall_s"] = round(time.monotonic() - started, 3)
            calls.append(call)

    set_stage("reviewing")
    result = await registry.text_decision_check(
        payload["text"],
        tuple(payload["sessions"]),
        owner=payload["owner"],
        judge=judge,
        access=access,
        viewer=viewer_for_actor(actor),
        kind=payload["kind"],
    )
    set_stage("persisting")
    return JobOutcome("succeeded", result={"decision_check": result}, model_calls=calls)
