"""Run one review-API job: capture the snapshot, review it, classify the outcome.

A requester job (the default) uses the kory seat provider for every
model role. Kory Source runs no inference for it: each logical model call
becomes a ``review_api_work`` row that the client who submitted the job runs
on its own seats and posts back. The relay URL, token, and session are never
read here.

A server job (``execution_mode = 'server'``) runs its calls inside this
service. A kory role still records each call as a work row, then answers
it on the in-process ``LocalSeat`` the review service owns. Any other
configured provider (OpenRouter, an OpenAI-compatible endpoint, Bedrock) is
built with ``create_llm`` for that role. Either way the job stays a dry run on
the read-only provider and writes nothing to GitHub.

There is no cloud-key or local fallback, ensemble sampling and tool calling
stay off, and cross-PR overlap detection is skipped because it reads other
PRs. Each job observes
its own model calls through ``kory.call_observer``. A failed call in
any pass, including the optional passes the engine tolerates, fails the job
with a code that names the cause, so a seat failure never reads as a clean
review.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from mira.core.review_finish import finish_review
from mira.exceptions import LLMError, MiraError
from mira.legacy_names import is_kory_provider
from mira.llm.kory_model import resolution_fields
from mira.registry.required_decisions import (
    disposition_store,
    dispositions,
    finding_key,
    finding_ref,
    initial_status,
    record_job,
)
from mira.registry.uncited import advisory_findings
from mira.review_api.snapshot import (
    FrozenSnapshot,
    ReadOnlySnapshotProvider,
    ReadOnlyViolation,
    SnapshotError,
    SnapshotReader,
    local_snapshot,
)
from mira.review_api.store import ReviewJob, ReviewJobStore
from mira.review_text import any_ci_config, is_ci_config_path, strip_check_status

logger = logging.getLogger(__name__)

# Router failure state -> job error code. Seat exhaustion and workstation
# outage stay distinct so a client can tell "wait for a seat" from "the
# workstation is down".
_STATE_ERRORS = {
    "seat_exhausted": "seat_exhausted",
    "workstation_outage": "workstation_outage",
    "timeout": "model_timeout",
    "model_mismatch": "model_mismatch",
}
_CODE_ERRORS = {
    "kory_seat_exhausted": "seat_exhausted",
    "kory_workstation_outage": "workstation_outage",
    "kory_timeout": "model_timeout",
    "kory_model_mismatch": "model_mismatch",
}

# Hook for registry-supplied review rules. Each provider takes
# the frozen snapshot and returns ``{"title", "content"}`` rules that are
# appended to the custom rules the engine already loads.
CustomRulesProvider = Callable[[FrozenSnapshot], Awaitable[list[dict[str, str]]]]
custom_rules_providers: list[CustomRulesProvider] = []

# How often a waiting call re-reads its work row. The answer may land on any
# instance, so the database is polled; 500 ms keeps a small Cloud SQL quiet.
WORK_POLL_SECONDS = 0.5


class JobFailure(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass
class JobOutcome:
    state: str
    error_code: str = ""
    error_message: str = ""
    result: dict[str, Any] | None = None
    model_calls: list[dict[str, Any]] = field(default_factory=list)


StageCallback = Callable[..., None]
ReaderFactory = Callable[[str, str], Awaitable[SnapshotReader]]


def _work_store() -> ReviewJobStore:
    from mira.review_api import service

    svc = service.current()
    if svc is not None:
        return svc.store
    from mira.dashboard.api import _app_db

    return ReviewJobStore(_app_db)


def requester_transport(
    store: ReviewJobStore, job_id: str
) -> Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]:
    """A ``KoryProvider`` transport that parks each attempt as a work row.

    It returns ``{text, actual_model}`` once the requester answers, or raises
    ``RouterTransportError`` with the same ``kind`` values the HTTP transport
    uses, so retries and the pin check stay in the provider.
    """
    from mira.llm.kory import RouterTransportError

    async def transport(request: dict[str, Any]) -> dict[str, Any]:
        body = request["body"]
        work_id = store.create_work(
            job_id, body["prompt"], body["model"], int(body["timeout_seconds"])
        )
        try:
            while True:
                work = store.get_work(work_id)
                if work is None or work.state == "expired":
                    raise RouterTransportError("work item expired", kind="router_failed")
                if work.state == "answered":
                    evidence = json.loads(work.model_resolution_json or "{}")
                    return {"text": work.text, "actual_model": work.actual_model, **evidence}
                if work.state == "failed":
                    raise RouterTransportError(
                        f"requester reported {work.error_code}",
                        kind=work.error_code,
                        body={"actual_model": work.actual_model or "unknown"},
                    )
                if time.time() > work.deadline_at and store.time_out_work(work_id):
                    raise RouterTransportError("no answer before the work deadline", kind="timeout")
                await asyncio.sleep(WORK_POLL_SECONDS)
        except asyncio.CancelledError:
            # A sibling failed or the job deadline fired. Not a second failure.
            store.expire_work(work_id=work_id)
            raise

    return transport


def server_transport(
    seat: Any, *, store: ReviewJobStore | None = None, job_id: str = ""
) -> Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]:
    """A ``KoryProvider`` transport that answers each call on this host.

    With a job store, each attempt is recorded as a ``review_api_work`` row.
    Registry checks outside a review job use the same seat without work rows.
    ``seat`` is a ``LocalSeat``:
    ``complete(body, timeout) -> (status, payload)`` with the relay's shapes.
    """
    from mira.llm.kory import _STATUS_KIND, RouterTransportError

    async def transport(request: dict[str, Any]) -> dict[str, Any]:
        body = request["body"]
        timeout = float(request.get("timeout") or body.get("timeout_seconds") or 900)
        if body.get("close") is True:
            status, payload = await seat.complete(body, timeout)
            if status >= 400:
                raise RouterTransportError(
                    str(payload.get("error") or "close failed"),
                    kind=str(payload.get("state") or "router_failed"),
                    body=payload,
                )
            return payload
        work_id = (
            store.create_work(job_id, body["prompt"], body["model"], int(body["timeout_seconds"]))
            if store is not None
            else ""
        )
        try:
            status, payload = await seat.complete(body, timeout)
        except asyncio.CancelledError:
            if store is not None:
                store.expire_work(work_id=work_id)
            raise
        except Exception as exc:
            if store is not None:
                store.settle_work(work_id, actual_model="unknown", error_code="workstation_outage")
            raise RouterTransportError(str(exc), kind="workstation_outage") from exc
        if not isinstance(payload, dict):
            payload = {}
        actual = str(payload.get("actual_model") or "unknown")
        if status >= 400:
            state = str(payload.get("state") or _STATUS_KIND.get(status, "router_failed"))
            if store is not None:
                store.settle_work(work_id, actual_model=actual, error_code=state)
            detail = str(payload.get("detail") or payload.get("error") or state)
            raise RouterTransportError(detail, kind=state, body=payload)
        if store is not None:
            store.settle_work(
                work_id,
                text=str(payload.get("text") or ""),
                actual_model=actual,
                resolution=resolution_fields(payload),
            )
        return payload

    return transport


class ObservedProvider:
    """A standard provider whose calls report to ``call_observer``.

    Only ``KoryProvider`` reports calls on its own. Without this, a
    failed standard-provider call that the engine absorbs would leave the job
    ``succeeded`` with no findings, and a gate would pass. Each public call is
    recorded as ``ok`` or ``provider_error``, so ``_failed_call`` fails the job.
    """

    _OBSERVED = ("complete", "complete_with_tools", "complete_agentic", "review", "walkthrough")

    def __init__(self, inner: Any, role: str) -> None:
        self._inner = inner
        self._role = role

    def __getattr__(self, name: str) -> Any:
        value = getattr(self._inner, name)
        if name not in self._OBSERVED or not callable(value):
            return value

        async def observed(*args: Any, **kwargs: Any) -> Any:
            started = time.monotonic()
            try:
                result = await value(*args, **kwargs)
            except BaseException as exc:
                if not isinstance(exc, asyncio.CancelledError):
                    self._record("provider_error", started, type(exc).__name__)
                raise
            self._record("ok", started)
            return result

        return observed

    def _record(self, state: str, started: float, error: str = "") -> None:
        from mira.llm.kory import call_observer

        observer = call_observer.get()
        if observer is None:
            return
        config = getattr(self._inner, "config", None)
        model = str(getattr(config, "model", "") or "unknown")
        # A configured fallback may have answered, and the provider does not
        # say which model did; never claim the primary model then.
        served = ""
        if state == "ok":
            served = getattr(self._inner, "served_model", "") or (
                model if not getattr(config, "fallback_model", None) else ""
            )
        entry: dict[str, Any] = {
            "state": state,
            "requested_model": model,
            "actual_model": served or "unknown",
            "attempts": 1,
            "priority": self._role,
            "attribution": "",
            "wall_s": round(time.monotonic() - started, 3),
        }
        if error:
            entry["error"] = error
        observer(entry)


def _server_seat() -> Any:
    from mira.review_api import service

    svc = service.current()
    return svc.server_seat() if svc is not None else None


def _is_router(provider: str) -> bool:
    return is_kory_provider(provider)


def _build_engine(provider: ReadOnlySnapshotProvider, job: ReviewJob):  # type: ignore[no-untyped-def]
    from mira.config import load_config
    from mira.core.engine import ReviewEngine
    from mira.dashboard.models_config import llm_config_for
    from mira.llm import create_llm
    from mira.llm.kory import KoryProvider

    config = load_config()
    server = job.execution_mode == "server"
    if not server and not _is_router(config.llm.provider):
        raise JobFailure(
            "seat_provider_unconfigured",
            "The review API runs only on kory seats; llm.provider is not kory.",
        )
    review = config.review.model_copy(
        update={
            "ensemble_runs": 1,
            "agentic_tools": False,
            "security_agentic": False,
            "overlap": config.review.overlap.model_copy(update={"enabled": False}),
        }
    )
    config = config.model_copy(update={"review": review})
    transport: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]] | None = None
    llms = {}
    for role in ("review", "indexing", "security"):
        role_config = llm_config_for(role, config.llm)
        if server and not _is_router(role_config.provider):
            llms[role] = ObservedProvider(create_llm(role_config), role)
            continue
        if not _is_router(role_config.provider):
            raise JobFailure("seat_provider_unconfigured", f"The {role} model is not a kory seat.")
        if transport is None:
            if server:
                seat = _server_seat()
                if seat is None:
                    raise JobFailure(
                        "seat_provider_unconfigured",
                        "Server execution needs a kory binary and a router "
                        "configuration with at least one account on this host.",
                    )
                transport = server_transport(seat, store=_work_store(), job_id=job.id)
            else:
                transport = requester_transport(_work_store(), job.id)
        llms[role] = KoryProvider(
            role_config.model_copy(update={"model": "auto"}), transport=transport, relay=False
        )
    return ReviewEngine(
        config=config,
        llm=llms["review"],
        provider=provider,
        bot_name="",
        dry_run=True,
        indexing_llm=llms["indexing"],
        security_llm=llms["security"],
    )


def _team_conventions(owner: str, repo: str) -> str:
    try:
        from mira.dashboard.api import _app_db

        record = _app_db.get_repo(owner, repo)
        return record.conventions if record and record.conventions else ""
    except Exception:
        return ""


def _record_required(snapshot: FrozenSnapshot, result: Any, *, platform: str) -> None:
    """Record the job's required findings so a citation can settle them. Never raises."""
    if not any(c.decision_required for c in result.comments):
        return
    try:
        store = disposition_store()
        if store is not None:
            record_job(store, snapshot.meta, result, platform=platform)
    except Exception:
        logger.warning("review job: required findings not recorded", exc_info=True)


def _finding(index: int, c: Any) -> dict[str, Any]:
    keep = is_ci_config_path(c.path)
    suggestion = c.suggestion
    if suggestion:
        suggestion = strip_check_status(suggestion, keep_file_defects=keep)
    return {
        "id": f"f{index + 1}",
        "path": c.path,
        "line": c.line,
        "end_line": c.end_line,
        "severity": c.severity.name.lower(),
        "category": c.category,
        "title": strip_check_status(c.title, keep_file_defects=keep),
        "body": strip_check_status(c.body or "", keep_file_defects=keep),
        "confidence": c.confidence,
        "suggestion": suggestion,
        "source_pass": c.source_pass,
        # Validated registry citations are not wired in yet. Never guessed here.
        "registry_ids": [],
        # A person must decide it before merge: open or needs_owner.
        "decision_required": bool(c.decision_required),
        "disposition": initial_status(c) if c.decision_required else None,
        # The finding id a citation names, and the decision that settled it.
        "decision_key": finding_key(c) if c.decision_required else None,
        "decision_ref": None,
        "decision_id": None,
    }


def _coverage(snapshot: FrozenSnapshot, result: Any) -> dict[str, Any]:
    reviewed = list(result.reviewed_paths)
    considered = set(result.total_paths)
    skipped: list[dict[str, str]] = []
    unavailable = set(snapshot.unavailable_paths)
    for path in snapshot.changed_paths:
        if path in unavailable:
            skipped.append({"path": path, "reason": "patch_unavailable"})
        elif path not in considered:
            skipped.append({"path": path, "reason": "excluded_by_filter"})
    for path in result.skipped_paths:
        skipped.append({"path": path, "reason": "size_or_priority_cap"})
    return {
        "changed_files": len(snapshot.changed_paths),
        "reviewed_files": len(reviewed),
        "reviewed_paths": reviewed,
        "skipped": skipped,
        "note": result.skipped_reason or "",
    }


_HIT_KEYS = ("relation", "approved_id", "existing_clause", "new_clause", "path", "line")


def _decision_check(checks: list[dict[str, Any]]) -> dict[str, Any]:
    """The job's contradiction check as notes. No check seen means it did not run."""
    check = checks[-1] if checks else {}
    status = "ran" if check.get("status") == "ran" else "not_run"
    hits = [
        {key: hit.get(key) for key in _HIT_KEYS}
        for hit in check.get("hits") or []
        if isinstance(hit, dict)
    ]
    return {"status": status, "hits": hits}


def _failed_call(calls: list[dict[str, Any]]) -> JobFailure | None:
    for call in calls:
        state = call.get("state")
        if state and state != "ok":
            code = _STATE_ERRORS.get(state, "model_call_failed")
            return JobFailure(
                code,
                f"A model call ended in state {state!r} "
                f"(requested {call.get('requested_model')}, actual {call.get('actual_model')}).",
            )
    return None


async def run_job(
    job: ReviewJob, reader_factory: ReaderFactory | None, set_stage: StageCallback
) -> JobOutcome:
    from mira.auto_review.config import DEFAULT_ROLE, ROLE_SKILL, skill_line
    from mira.core.repository_control import RepositoryKey, repository_work_allowed
    from mira.llm.kory import call_observer, job_llm, review_skill_line
    from mira.registry.review_gate import decision_check_sink

    calls: list[dict[str, Any]] = []
    checks: list[dict[str, Any]] = []
    role = job.role if job.role in ROLE_SKILL else DEFAULT_ROLE
    skill_token = review_skill_line.set(skill_line(role))
    try:
        if job.snapshot_diff:
            snapshot = local_snapshot(
                job.owner, job.repo, job.base_sha, job.requested_head_sha, job.snapshot_diff
            )
            set_stage(
                "reviewing",
                reviewed_head_sha=snapshot.meta.head_sha,
                base_sha=snapshot.meta.base_sha,
                merge_base_sha=snapshot.merge_base_sha,
            )
            provider = ReadOnlySnapshotProvider(None, snapshot)
        else:
            if reader_factory is None:
                raise JobFailure(
                    "review_execution_unavailable", "No GitHub App is configured to read the PR."
                )
            reader = await reader_factory(job.owner, job.repo)
            meta = await reader.get_pull(job.pr_number)
            if meta.head_sha != job.requested_head_sha:
                raise JobFailure(
                    "head_sha_mismatch",
                    f"PR head moved to {meta.head_sha} before capture; requested "
                    f"{job.requested_head_sha}. Nothing was reviewed.",
                )
            snapshot = await reader.freeze(meta)
            set_stage(
                "reviewing",
                reviewed_head_sha=meta.head_sha,
                base_sha=meta.base_sha,
                merge_base_sha=snapshot.merge_base_sha,
            )
            provider = ReadOnlySnapshotProvider(reader, snapshot)
        engine = _build_engine(provider, job)
        extra_rules: list[dict[str, str]] = []
        for rules_provider in custom_rules_providers:
            extra_rules.extend(await rules_provider(snapshot))

        token = call_observer.set(calls.append)
        # The registry judge reads this, so its calls are this job's work too.
        judge_token = job_llm.set(engine.llm)
        sink_token = decision_check_sink.set(checks.append)
        try:
            result = await engine.review_snapshot(
                snapshot.pr_info(),
                snapshot.diff_text,
                team_conventions=_team_conventions(job.owner, job.repo),
                extra_custom_rules=extra_rules or None,
            )
        finally:
            decision_check_sink.reset(sink_token)
            job_llm.reset(judge_token)
            call_observer.reset(token)

        if provider.write_attempts:
            raise JobFailure(
                "write_blocked", f"Blocked GitHub writes: {', '.join(provider.write_attempts)}"
            )
        failure = _failed_call(calls)
        if failure is not None:
            raise failure
        if not repository_work_allowed(
            RepositoryKey(job.platform, job.owner, job.repo), started_at=job.created_at
        ):
            return JobOutcome("interrupted", "repository_disabled", "The repository was disabled.")
        set_stage("persisting")
        # Advisory only, and appended here so a PR with no reviewable file
        # still gets them. A GitHub-posting review gets them as one general PR
        # comment instead (registry.review_gate.finish).
        result.comments.extend(advisory_findings(snapshot.pr_info()))
        # The same finishing step every posted review takes, after the last
        # change to the findings.
        finish_review(result, snapshot.diff_text)
        _record_required(snapshot, result, platform=job.platform)
        findings = [
            item
            for item in (_finding(i, c) for i, c in enumerate(result.comments))
            if item["title"].strip() or item["body"].strip() or (item["suggestion"] or "").strip()
        ]
        for item in findings:
            if item["decision_key"]:
                # What a citation names: this finding on this exact head.
                item["decision_ref"] = finding_ref(item["decision_key"], snapshot.meta.head_sha)
        keep_files = any_ci_config(c.path for c in result.comments)
        if result.walkthrough is not None:
            keep_files = keep_files or any_ci_config(
                fc.path for fc in result.walkthrough.file_changes
            )
        key_issues = []
        for issue in result.key_issues:
            text = strip_check_status(issue.issue, keep_file_defects=is_ci_config_path(issue.path))
            if text.strip():
                key_issues.append({"issue": text, "path": issue.path, "line": issue.line})
        walkthrough = None
        if result.walkthrough is not None:
            walkthrough = strip_check_status(
                result.walkthrough.summary, keep_file_defects=keep_files
            )
        return JobOutcome(
            state="succeeded",
            result={
                "summary": strip_check_status(result.summary or "", keep_file_defects=keep_files),
                "walkthrough": walkthrough,
                "findings": findings,
                "key_issues": key_issues,
                "coverage": _coverage(snapshot, result),
                "decision_check": _decision_check(checks),
                "required_decisions": dispositions(result, snapshot.meta.head_sha),
            },
            model_calls=calls,
        )
    except JobFailure as exc:
        return JobOutcome("failed", exc.code, exc.message, model_calls=calls)
    except SnapshotError as exc:
        return JobOutcome("failed", exc.code, str(exc), model_calls=calls)
    except ReadOnlyViolation as exc:
        return JobOutcome("failed", "write_blocked", str(exc), model_calls=calls)
    except LLMError as exc:
        failure = _failed_call(calls)
        code = _CODE_ERRORS.get(exc.code) or (failure.code if failure else "model_call_failed")
        return JobOutcome("failed", code, exc.safe_message, model_calls=calls)
    except MiraError as exc:
        failure = _failed_call(calls)
        if failure is not None:
            return JobOutcome("failed", failure.code, failure.message, model_calls=calls)
        return JobOutcome("failed", "review_failed", exc.safe_message, model_calls=calls)
    finally:
        review_skill_line.reset(skill_token)
