"""Run one frozen secondary review and park each seat call as work.

The engine is the signed-off shape: agentic tools on, conversations on,
registry context off. It is not the review API's reduced builder.
``review_snapshot`` keeps the filter on round 1, resolves no threads, edits
no walkthrough in place, and does not write to GitHub. The poster does.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import time
import uuid
from collections.abc import Awaitable, Callable, Coroutine, Iterable
from contextvars import ContextVar
from dataclasses import replace
from functools import partial
from typing import Any

from mira import __version__, poll_threads
from mira.auto_review import queue_metrics
from mira.auto_review.activity import changed_lines
from mira.auto_review.author_self_review import (
    load_author_self_review,
    section_for_head,
)
from mira.auto_review.config import (
    CALL_TIMEOUT_SECONDS,
    DEFAULT_ROLE,
    ROLE_SKILL,
    flag_on,
    paused,
    skill_line,
    trial_mira_config,
)
from mira.auto_review.incremental import carry_findings
from mira.auto_review.missed_pushes import MissedPushSweep
from mira.auto_review.poster import (
    POST_RETRY_BASE_DELAY_SECONDS,
    POST_RETRY_MAX_DELAY_SECONDS,
    POST_RETRY_WINDOW_SECONDS,
    TRANSIENT_POST_CODE,
    ReviewPostDeferred,
    commit_status_enabled,
    post_if_current,
    review_routing_context,
)
from mira.auto_review.result_codec import load_result
from mira.auto_review.review_check import ReviewCheckPublisher
from mira.auto_review.reviewer_routing import (
    commit_companies,
    legacy_company,
    line_excludes,
    review_routing,
)
from mira.auto_review.store import (
    POST_TRANSIENT_FAILED_CODE,
    PROVIDER_ERROR_CODE,
    PULL_CLOSED_CODE,
    RETRYABLE_SKIP_CODES,
    AutoReviewRequest,
    AutoReviewStore,
    AutoReviewWork,
)
from mira.db import naming
from mira.exceptions import LLMError, MiraError
from mira.models import ReviewResult
from mira.off_loop import finish
from mira.registry.review_decisions import (
    add_decision_pass,
    attach_review_decisions,
    without_decision_pass,
)
from mira.review_api.snapshot import (
    FrozenSnapshot,
    ReadOnlySnapshotProvider,
    SnapshotError,
    SnapshotReader,
)
from mira.tracing import datadog, review_usage

logger = logging.getLogger(__name__)

WORK_POLL_SECONDS = 0.5
LEASE_SECONDS = 120.0
# A replacement instance waits this long before adopting a lapsed lease, so
# shutdown can requeue the head itself. Measured rollouts overlap for about
# 15 seconds; the lease itself is 120 seconds.
ROLLOUT_GRACE_SECONDS = 60.0
# How often an executor renews its row in the list of live executors.
RUNNER_BEAT_SECONDS = 10.0
# On shutdown, cancelled reviews get this long to close their model sessions.
# Then their heads are requeued anyway. The platform may allow only 10 seconds
# after the stop signal, and the web server takes up to 5 of them first.
STOP_CLEANUP_SECONDS = 2.0
# Before that, a claim already sent to the database gets this long to land.
STOP_CLAIM_SECONDS = 0.5
STOP_EXIT_SECONDS = 0.5
DEADLINE_SECONDS = 3 * 60 * 60
POLL_SECONDS = 2.0
# How often the worker retries publishing accepted decision resolutions.
RESOLUTION_SWEEP_SECONDS = 60.0
POST_RETRY_MAX_ATTEMPTS = 5
POST_RETRY_TIMEOUT_SECONDS = 60.0
POST_RETRY_BACKOFF_SECONDS = 2.0


class ReviewBudget:
    """One review's time limit, which does not run while it waits for room."""

    def __init__(self, seconds: float) -> None:
        self._timeout = asyncio.timeout(seconds)
        self._running = False
        # The calls that wait for room now, and the time left when the first began.
        self._holds = 0
        self._left = 0.0

    async def __aenter__(self) -> ReviewBudget:
        await self._timeout.__aenter__()
        self._token = _review_budget.set(self)
        self._running = True
        return self

    async def __aexit__(self, *exc: Any) -> None:
        self._running = False
        _review_budget.reset(self._token)
        await self._timeout.__aexit__(*exc)

    def hold(self) -> None:
        """Stop the limit. Parallel calls each hold it, and the last release restarts it."""
        self._holds += 1
        when = self._timeout.when()
        if self._holds == 1 and when is not None and self._adjustable():
            self._left = when - asyncio.get_running_loop().time()
            self._timeout.reschedule(None)

    def release(self) -> None:
        self._holds -= 1
        if self._holds == 0 and self._timeout.when() is None and self._adjustable():
            self._timeout.reschedule(asyncio.get_running_loop().time() + self._left)

    def _adjustable(self) -> bool:
        return self._running and not self._timeout.expired()


_review_stage: ContextVar[str] = ContextVar("mira_review_stage", default="review")
_review_budget: ContextVar[ReviewBudget | None] = ContextVar("mira_review_budget", default=None)

# True once the process running this review is stopping. The review's next run then
# takes over the calls that are still open.
_stopping: ContextVar[Callable[[], bool]] = ContextVar(
    "mira_review_stopping", default=lambda: False
)

ReaderFactory = Callable[[str, str, int], Awaitable[SnapshotReader]]
_executor: AutoReviewExecutor | None = None


def wake_executor() -> None:
    if _executor is not None:
        _executor.wake()


def active_store() -> AutoReviewStore | None:
    return _executor.store if _executor is not None else None


class AutoReviewUnavailable(Exception):
    """The automatic review executor is disabled or paused."""


async def replay_legacy_gate(request_id: str, head_sha: str) -> str | None:
    """Revive one pre-fix gate failure whose invalid output an admin verified."""
    from mira.core.repository_control import RepositoryKey, repository_work_allowed

    executor = _executor
    if executor is None or not flag_on() or paused(executor.store._db):
        raise AutoReviewUnavailable
    req = await asyncio.to_thread(executor.store.get, request_id)
    if (
        req is None
        or req.platform != "github"
        or req.role != "gate"
        or req.head_sha != head_sha
        or req.state != "skipped"
        or req.error_code != "review_failed"
        or req.posted_review_id
    ):
        return None
    repo = RepositoryKey(req.platform, req.owner, req.repo)
    started_at = time.time()
    if not repository_work_allowed(repo, started_at=started_at, controls=executor.store._db):
        return None
    reader = await executor.reader_factory(req.owner, req.repo, req.installation_id)
    pull = await reader.get_pull(req.pr_number)
    if paused(executor.store._db):
        raise AutoReviewUnavailable
    if (
        pull.state != "open"
        or pull.head_sha != head_sha
        or not repository_work_allowed(repo, started_at=started_at, controls=executor.store._db)
    ):
        return None
    row, inserted = await asyncio.to_thread(
        executor.store.enqueue,
        platform=req.platform,
        owner=req.owner,
        repo=req.repo,
        pr_number=req.pr_number,
        head_sha=head_sha,
        base_sha=pull.base_sha,
        installation_id=req.installation_id,
        title=pull.title,
        role=req.role,
        skill=req.skill,
        revive_unposted=True,
        legacy_gate_request_id=req.id,
    )
    if not inserted:
        return None
    executor.wake()
    logger.info("auto review replayed legacy gate request=%s replacement=%s", req.id, row.id)
    return row.id


def seat_transport(
    store: AutoReviewStore, request_id: str = "", run_id: str = ""
) -> Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]:
    """Queue relay work and wait for model answers.

    A request with ``take_over`` waits for that stored call instead of a new one.
    ``run_id`` tells this run from the next one of the same review.
    Review conversation closes only wait for the queue write.
    """
    from mira.llm.kory import RouterTransportError

    # Conversations whose open turn is left for the next run. A close would stop
    # the worker's turn.
    left_open: set[str] = set()

    async def drop(work_id: str, conversation: str) -> None:
        """Expire a cancelled call, unless another run has the review now."""
        if not run_id:
            await asyncio.to_thread(store.expire_work, work_id)
        elif not await asyncio.to_thread(store.drop_calls, request_id, run_id, [work_id]):
            parent = await asyncio.to_thread(store.get, request_id)
            if conversation and parent is not None and parent.state in ("queued", "running"):
                left_open.add(conversation)

    async def transport(request: dict[str, Any]) -> dict[str, Any]:
        body = request.get("body") or {}
        close = bool(body.get("close"))
        conversation = str(body.get("conversation_id") or "")
        if close and conversation in left_open:
            return {"state": "closed", "conversation_id": conversation}
        timeout = int(body.get("timeout_seconds") or request.get("timeout") or CALL_TIMEOUT_SECONDS)
        if not request_id and not close:
            late = await asyncio.to_thread(
                store.take_late_answer, str(body.get("prompt") or ""), str(body.get("model") or "")
            )
            if late is not None:
                logger.info("auto review seat call work=%s reused a late answer", late.id)
                return _answered_payload(late)
        usage = review_usage.current.get()
        work_id = str(request.get("take_over") or "")
        if not work_id:
            create = asyncio.to_thread(
                store.create_work,
                request_id,
                prompt="" if close else str(body.get("prompt") or ""),
                model="" if close else str(body.get("model") or ""),
                timeout_seconds=timeout,
                conversation_id=conversation,
                close=close,
                priority=str(body.get("priority") or "review"),
                open_key=str(request.get("open_key") or ""),
                run_id=run_id,
                stage=_review_stage.get() if request_id and not close else "",
            )
            # A thread can finish inserting after cancellation. Standalone answers
            # remain reusable, but a cancelled review must not leave a new seat open.
            # A stopping process does leave it: a worker may already have claimed it.
            inserting = asyncio.create_task(create)
            inserting.add_done_callback(_log_insert_failure)
            try:
                work_id = await asyncio.shield(inserting)
            except asyncio.CancelledError:
                if request_id:
                    leave = not close and _stopping.get()()
                    if leave and conversation:
                        left_open.add(conversation)
                    work_id = await inserting
                    if leave:
                        if usage is not None and work_id:
                            usage.sent(str(body.get("prompt") or ""))
                    elif close:
                        await asyncio.to_thread(store.expire_work, work_id)
                    else:
                        await drop(work_id, conversation)
                raise
            if not work_id:
                # Another run has the review, or it ended. The session may be that run's.
                if close:
                    return {"state": "closed", "conversation_id": conversation}
                raise RouterTransportError("auto review is no longer running", kind="router_failed")
            if usage is not None and not close:
                usage.sent(str(body.get("prompt") or ""))
        if close and request_id:
            return {"state": "queued", "conversation_id": conversation}
        started = time.monotonic()
        budget, holding = _review_budget.get(), False
        try:
            while True:
                if request_id:
                    parent = await poll_threads.seat_poll(store.get, request_id)
                    if parent is not None and parent.state == "superseded":
                        await asyncio.to_thread(store.expire_work, work_id)
                        raise asyncio.CancelledError
                    if (
                        parent is None
                        or parent.state != "running"
                        or (run_id and parent.run_id != run_id)
                    ):
                        # Waiting or running again, the review still needs the answer.
                        if close or parent is None or parent.state not in ("queued", "running"):
                            await asyncio.to_thread(store.expire_work, work_id)
                        elif conversation:
                            left_open.add(conversation)
                        raise RouterTransportError(
                            "auto review is no longer running", kind="router_failed"
                        )
                work = await poll_threads.seat_poll(store.get_work, work_id)
                if work is None or work.state == "expired":
                    raise RouterTransportError("work item expired", kind="router_failed")
                if work.state == "answered":
                    if not request_id:
                        await asyncio.to_thread(store.delete_standalone_work, work_id)
                    # The caller marks a review's answer as read once it has used it.
                    payload = _answered_payload(work)
                    if usage is not None and not close:
                        usage.answered(work.prompt, work.text, payload.get("usage"))
                    return payload
                if work.state == "failed":
                    logger.info(
                        "auto review seat failure request=%s work=%s error=%s reason=%s",
                        request_id,
                        work_id,
                        work.error_code,
                        work.failure_reason or "unavailable",
                    )
                    # A relay timeout response arrives after the relay closes
                    # the turn. A transport or work deadline cannot tell us
                    # whether the seat is still running.
                    kind = work.error_code or "router_failed"
                    if (
                        request_id
                        and not close
                        and kind == "timeout"
                        and work.failure_reason == "http_504:timeout"
                    ):
                        kind = "completed_timeout"
                    raise RouterTransportError(
                        f"seat worker reported {work.error_code}",
                        kind=kind,
                        body={"actual_model": work.actual_model},
                    )
                waiting = work.room_wait_until > time.time()
                if budget is not None and waiting != holding:
                    # Set at each dedicated poll while only room is missing, and
                    # cleared by the claim. It lapses when those polls stop.
                    holding = waiting
                    if waiting:
                        budget.hold()
                    else:
                        budget.release()
                if time.time() > work.deadline_at and await asyncio.to_thread(
                    store.time_out_work, work_id
                ):
                    raise RouterTransportError("no answer before the work deadline", kind="timeout")
                await asyncio.sleep(WORK_POLL_SECONDS)
        except asyncio.CancelledError:
            # A standalone caller (a decision write's judge) gave up first. Its
            # call stays open until its own deadline so a slow worker's answer
            # is kept for ``take_late_answer`` instead of refused with 409. A
            # stopping process leaves a review's call open for the next run.
            if request_id and not close and _stopping.get()():
                if conversation:
                    left_open.add(conversation)
            elif request_id and close:
                await asyncio.to_thread(store.expire_work, work_id)
            elif request_id:
                await drop(work_id, conversation)
            raise
        finally:
            if budget is not None and holding:
                budget.release()
            logger.info(
                "auto review seat call request=%s work=%s close=%s seconds=%.3f",
                request_id,
                work_id,
                close,
                time.monotonic() - started,
            )

    return transport


def _log_insert_failure(done: asyncio.Future) -> None:
    if not done.cancelled() and (error := done.exception()) is not None:
        logger.warning("Could not queue standalone seat call: %s", error)


def _answered_payload(work: AutoReviewWork) -> dict[str, Any]:
    if work.is_close:
        payload = dict(work.conversation() or {})
        payload.setdefault("state", "closed")
        if work.conversation_id:
            payload.setdefault("conversation_id", work.conversation_id)
        return payload
    payload = {"text": work.text, "actual_model": work.actual_model}
    if work.request_id:
        payload["work_id"] = work.id
    if work.usage_json:
        payload["usage"] = json.loads(work.usage_json)
    if work.model_resolution_json:
        payload.update(json.loads(work.model_resolution_json))
    conversation = work.conversation()
    if conversation is not None and conversation.get("id"):
        payload["conversation"] = conversation
    return payload


def build_trial_engine(provider: ReadOnlySnapshotProvider, transport: Callable[..., Any]) -> Any:
    """Agentic tools on, conversations on, registry off. Does not call ``load_config``."""
    from mira.core.engine import ReviewEngine
    from mira.llm.kory import KoryProvider

    config = trial_mira_config()
    llm = KoryProvider(config.llm, transport=transport, relay=False)
    return ReviewEngine(
        config=config,
        llm=llm,
        provider=provider,
        bot_name="kory-source",
        dry_run=True,
        indexing_llm=llm,
        security_llm=llm,
        registry_context=False,
    )


async def capture(
    reader: SnapshotReader, req: AutoReviewRequest, *, store: AutoReviewStore | None = None
) -> FrozenSnapshot:
    """Freeze the sha from the webhook, even if the PR has moved since."""
    meta = await reader.get_pull(req.pr_number)
    if req.id.startswith("ar_manual_") and (meta.state != "open" or meta.head_sha != req.head_sha):
        raise SnapshotError("stale_request", "Pull request closed or head changed.")
    if store is not None and meta.state == "open" and meta.head_sha == req.head_sha:
        await finish(store.supersede_predecessors, req)
    if meta.head_sha != req.head_sha or (req.base_sha and meta.base_sha != req.base_sha):
        meta = replace(
            meta,
            head_sha=req.head_sha,
            base_sha=req.base_sha or meta.base_sha,
            changed_files=0,
        )
    if not meta.head_sha or not meta.base_sha:
        raise SnapshotError("diff_unavailable", "missing base or head sha")
    return await reader.freeze(meta)


async def _close_seats(engine: Any, abandoned: Iterable[str] = ()) -> None:
    """Close the run's sessions, and the ``abandoned`` ones of an earlier run."""
    llm = getattr(engine, "llm", None)
    if llm is not None and abandoned:
        with contextlib.suppress(Exception):
            await llm.close_sessions(abandoned)
    close = getattr(llm, "close_conversations", None)
    if close is None:
        return
    with contextlib.suppress(Exception):
        await close()


async def _previous_company(
    reader: SnapshotReader, req: AutoReviewRequest, posted: list[tuple[str, str]]
) -> str:
    for review_id, audit in posted:
        if audit:
            with contextlib.suppress(ValueError, AttributeError):
                if company := json.loads(audit).get("served_company"):
                    return company
            continue
        try:
            body = await reader.posted_review_body(req.pr_number, review_id)
        except Exception:
            logger.info("auto review previous footer unavailable request=%s", req.id)
            continue
        if company := legacy_company(body):
            return company
    return ""


async def execute_request(
    store: AutoReviewStore,
    req: AutoReviewRequest,
    reader_factory: ReaderFactory,
    *,
    engine_factory: Callable[..., Any] = build_trial_engine,
    poster: Callable[..., Any] | None = None,
    on_request_changed: Callable[[AutoReviewRequest], None] | None = None,
) -> None:
    """Review one running head and post it only if that head is still current."""

    def advance(request_id: str, head_sha: str) -> AutoReviewRequest | None:
        moved = store.advance(request_id, head_sha)
        # Named in the same step: a cancellation during it must requeue the new head.
        if moved is not None and on_request_changed is not None:
            on_request_changed(moved)
        return moved

    current = await finish(store.get, req.id)
    if current is None or current.state != "running" or current.lease_owner != req.lease_owner:
        return
    if not await finish(store.repository_allows, current):
        await finish(
            store.mark_skipped, req.id, "repository_disabled", "The repository was disabled."
        )
        return
    started = time.monotonic()
    try:
        waited = await finish(store.attempt_wait, req.run_id)
    except Exception:
        logger.warning("auto review queue timing unavailable request=%s", req.id, exc_info=True)
        waited = None
    if waited is not None:
        logger.info("auto review started request=%s queue_wait_seconds=%.3f", req.id, waited)
        datadog.record_wait(
            "mira.review.queue_wait", req.started_at - waited, ended_at=req.started_at
        )
        datadog.tag_current({"mira.queue_wait_ms": round(waited * 1000, 1)})
    from mira.llm.kory import review_recovery_route, review_skill_line

    role = req.role if req.role in ROLE_SKILL else DEFAULT_ROLE
    skill_token = review_skill_line.set(None)
    recovery_token = review_recovery_route.set(None)
    routing_token = review_routing_context.set(None)
    try:
        live = None
        try:
            reader = await reader_factory(req.owner, req.repo, req.installation_id)
            if (
                current.seat_retry_count
                or current.verify_pending_post
                or current.output_retry_count
            ):
                live = await reader.get_pull(req.pr_number)
            if (
                live is not None
                and live.state != "open"
                and current.output_retry_count
                and not current.verify_pending_post
            ):
                # Reopening the pull request queues this head again.
                await finish(
                    store.mark_skipped,
                    req.id,
                    PULL_CLOSED_CODE,
                    "The pull request closed before the retry.",
                    lease_owner=req.lease_owner,
                )
                return
            if live is None or live.head_sha == req.head_sha:
                fetch_started = time.monotonic()
                snapshot = await capture(reader, req, store=store)
                await finish(store.set_author, req.id, snapshot.meta.author)
        except Exception as exc:
            if not (
                current.seat_retry_count
                or current.verify_pending_post
                or current.retry_result_json
                or current.output_retry_count
            ):
                raise
            if isinstance(exc, SnapshotError) and exc.code not in RETRYABLE_SKIP_CODES:
                # A missing sha or a deleted pull request fails the same way
                # on every attempt, so the head is skipped with that code.
                raise
            # A retry keeps its saved review and its pending-post check instead
            # of being skipped because GitHub could not be read this time.
            await finish(_defer_retry_fetch, store, current, exc)
            return
        if live is not None and live.head_sha != req.head_sha:
            await finish(_make_way, store, req, live, role)
            return
        logger.info(
            "auto review snapshot request=%s seconds=%.3f", req.id, time.monotonic() - fetch_started
        )
        fresh = await finish(store.get, req.id)
        if fresh is None or fresh.state != "running" or fresh.lease_owner != req.lease_owner:
            return
        from mira.core.engine import _restrict_diff_to_paths

        # A head queued again after a transient GitHub write failure posts the
        # review it already finished instead of reviewing again.
        result = None
        resumed = load_result(fresh.retry_result_json)
        if resumed is not None:
            logger.info(
                "auto review resuming post request=%s attempt=%d", req.id, fresh.post_attempts + 1
            )
        carried = None
        diff_text = snapshot.diff_text
        comparison_base = snapshot.merge_base_sha
        reviewing_delta = False
        prior = await finish(
            store.latest_posted_head,
            req.platform,
            req.owner,
            req.repo,
            req.pr_number,
            exclude_sha=snapshot.meta.head_sha,
        )
        if prior and resumed is None:
            try:
                delta = await reader.incremental(snapshot.meta, prior, paths=snapshot.changed_paths)
                diff_text = _restrict_diff_to_paths(delta.diff_text, set(snapshot.changed_paths))
                comparison_base = delta.merge_base_sha
                reviewing_delta = True
            except SnapshotError as exc:
                logger.info(
                    "auto review full fallback request=%s reason=%s previous=%s head=%s",
                    req.id,
                    exc.code,
                    prior,
                    snapshot.meta.head_sha,
                )
        while True:
            posted_reviews = await finish(store.posted_reviews, req)
            history_unavailable = False
            try:
                detected = commit_companies(await reader.pull_commits(snapshot.meta))
            except Exception:
                logger.info("auto review commit history unavailable request=%s", req.id)
                detected = set()
                history_unavailable = True
            previous = await _previous_company(reader, req, posted_reviews)
            routing = review_routing(
                role,
                req.skill,
                detected,
                previous,
                history_unavailable=history_unavailable,
                # A retry after an unreadable answer starts with the other gate model.
                alternate=req.output_retry_count % 2 == 1,
            )
            review_routing_context.set(routing)
            review_skill_line.set(
                skill_line(role, prefer=routing.preference, exclude=routing.exclude)
            )
            if role == "gate":
                review_recovery_route.set(routing.gate_recovery_line)
            provider = ReadOnlySnapshotProvider(
                reader,
                snapshot,
                comparison_base_sha=comparison_base,
                enable_repository_rules=role == "gate",
            )
            if resumed is not None:
                result, resumed = resumed, None
            else:
                result = await _review(
                    store,
                    req,
                    reader,
                    snapshot,
                    provider,
                    engine_factory,
                    diff_text,
                    carried,
                    reviewing_delta,
                )
                if result is None:
                    return
            posting_deadline = time.monotonic() + POST_RETRY_TIMEOUT_SECONDS
            advanced = False
            for attempt in range(POST_RETRY_MAX_ATTEMPTS):
                fresh = await finish(store.get, req.id)
                if (
                    fresh is None
                    or fresh.state != "running"
                    or fresh.lease_owner != req.lease_owner
                ):
                    return
                if fresh.posted_review_id == "pending":
                    # A live reservation belongs to its writer until lease recovery.
                    return
                if attempt:
                    remaining = posting_deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    await asyncio.sleep(
                        min(POST_RETRY_BACKOFF_SECONDS * 2 ** (attempt - 1), remaining)
                    )
                if time.monotonic() >= posting_deadline:
                    break
                if await finish(paused, store._db):
                    await finish(
                        store.mark_skipped,
                        req.id,
                        "paused",
                        "auto review was paused before posting",
                    )
                    return
                checked_at = time.time()
                meta = await reader.get_pull(req.pr_number)
                if req.id.startswith("ar_manual_") and (
                    meta.state != "open" or meta.head_sha != req.head_sha
                ):
                    await finish(
                        store.supersede_running, req, meta.head_sha if meta.state == "open" else ""
                    )
                    return
                if meta.head_sha != snapshot.meta.head_sha:
                    latest = await reader.freeze(meta)
                    await finish(
                        store.enqueue,
                        platform=req.platform,
                        owner=req.owner,
                        repo=req.repo,
                        pr_number=req.pr_number,
                        head_sha=meta.head_sha,
                        base_sha=meta.base_sha,
                        installation_id=req.installation_id,
                        title=meta.title,
                        role=role,
                        skill=req.skill,
                    )
                    carried = None
                    next_diff_text = latest.diff_text
                    next_comparison_base = latest.merge_base_sha
                    next_reviewing_delta = False
                    fallback_reason = ""
                    try:
                        delta = await reader.incremental(
                            meta,
                            snapshot.meta.head_sha,
                            paths=latest.changed_paths,
                            previous_paths=snapshot.changed_paths,
                        )
                        carried = carry_findings(
                            without_decision_pass(result),
                            delta.diff_text,
                            set(latest.changed_paths),
                        )
                        next_diff_text = _restrict_diff_to_paths(
                            delta.diff_text, set(latest.changed_paths)
                        )
                        next_comparison_base = delta.merge_base_sha
                        next_reviewing_delta = True
                    except SnapshotError as exc:
                        fallback_reason = exc.code
                    next_req = await finish(advance, req.id, meta.head_sha)
                    if next_req is None:
                        # Another push can supersede the captured target while
                        # its diff is being fetched. Keep the finished result
                        # and compare directly to the next live head instead.
                        continue
                    if fallback_reason:
                        logger.info(
                            "auto review full fallback request=%s reason=%s previous=%s head=%s",
                            next_req.id,
                            fallback_reason,
                            snapshot.meta.head_sha,
                            meta.head_sha,
                        )
                    logger.info(
                        "auto review advanced request=%s head=%s next_request=%s next_head=%s incremental=%s",
                        req.id,
                        snapshot.meta.head_sha,
                        next_req.id,
                        meta.head_sha,
                        carried is not None,
                    )
                    await finish(store.publish_usage, req.id, role=role, outcome="superseded")
                    req = next_req
                    snapshot = latest
                    diff_text = next_diff_text
                    comparison_base = next_comparison_base
                    reviewing_delta = next_reviewing_delta
                    advanced = True
                    break
                await finish(
                    store.supersede_queued_except, fresh, meta.head_sha, checked_at=checked_at
                )
                try:
                    if poster is None:
                        posted = await post_if_current(
                            store,
                            req.id,
                            _posting_provider(req),
                            snapshot.pr_info(),
                            result,
                            snapshot.meta.head_sha,
                            lines_changed=changed_lines(snapshot.diff_text),
                            diff_text=snapshot.diff_text,
                            lease_owner=req.lease_owner,
                        )
                    else:
                        posted = await poster(
                            store,
                            req.id,
                            snapshot.pr_info(),
                            result,
                            snapshot.meta.head_sha,
                        )
                except ReviewPostDeferred as deferred:
                    # Queued again with its result; not a review failure.
                    logger.warning(
                        "auto review post deferred request=%s pr=%s head=%s attempt=%d "
                        "retry_in=%.0fs: %s",
                        req.id,
                        req.pr_number,
                        snapshot.meta.head_sha,
                        deferred.attempt,
                        deferred.delay,
                        deferred.__cause__,
                    )
                    return
                if posted is not None:
                    return
                # Re-read after backoff if a push raced posting preparation.
                # The attempt and wall-clock budgets also cover failed adoption.
            if not advanced:
                await finish(
                    store.mark_skipped,
                    req.id,
                    "post_retry_exhausted",
                    f"Posting or head adoption refused within {POST_RETRY_MAX_ATTEMPTS} attempts "
                    f"or {POST_RETRY_TIMEOUT_SECONDS:g}s budget",
                )
                return
    except asyncio.CancelledError:
        await finish(store.requeue_unposted, req.id, lease_owner=req.lease_owner)
        raise
    except SnapshotError as exc:
        if req.output_retry_count and exc.code in RETRYABLE_SKIP_CODES:
            await finish(store.retry_invalid_output, req, str(exc), code=exc.code)
        else:
            await finish(
                store.mark_skipped, req.id, exc.code, str(exc), lease_owner=req.lease_owner
            )
    except Exception as exc:
        logger.exception("auto review %s failed", req.id)
        if (
            role == "gate"
            and isinstance(exc, LLMError)
            and exc.code in {"kory_bad_response", "kory_empty_response"}
        ):
            await finish(store.retry_invalid_output, req, exc.safe_message)
        elif req.output_retry_count and (outage := _provider_outage_code(exc)):
            # An outage between retries must not end them.
            message = exc.safe_message if isinstance(exc, MiraError) else type(exc).__name__
            await finish(
                store.retry_invalid_output, req, f"{outage}: {message}", code=PROVIDER_ERROR_CODE
            )
        elif seat_failure := _provider_outage_code(exc, seat_only=True):
            message = exc.safe_message if isinstance(exc, MiraError) else type(exc).__name__
            await finish(store.retry_seat_failure, req, f"{seat_failure}: {message}")
        elif provider_failure := _provider_outage_code(exc):
            message = exc.safe_message if isinstance(exc, MiraError) else type(exc).__name__
            await finish(
                store.mark_skipped,
                req.id,
                PROVIDER_ERROR_CODE,
                f"{provider_failure}: {message}",
                lease_owner=req.lease_owner,
            )
        else:
            await finish(
                store.mark_skipped,
                req.id,
                "review_failed",
                "review_failed",
                lease_owner=req.lease_owner,
            )
    finally:
        review_routing_context.reset(routing_token)
        review_recovery_route.reset(recovery_token)
        review_skill_line.reset(skill_token)
        final = await finish(_final_state, store, req.id, role)
        logger.info(
            "auto review finished request=%s seconds=%.3f state=%s",
            req.id,
            time.monotonic() - started,
            final.state if final else "missing",
        )


def _make_way(store: AutoReviewStore, req: AutoReviewRequest, live: Any, role: str) -> None:
    """Queue the pull request's newer head and end the run of the old one, as one step."""
    store.enqueue(
        platform=req.platform,
        owner=req.owner,
        repo=req.repo,
        pr_number=req.pr_number,
        head_sha=live.head_sha,
        base_sha=live.base_sha,
        installation_id=req.installation_id,
        title=live.title,
        role=role,
        skill=req.skill,
    )
    store.supersede_running(req, live.head_sha)


def _final_state(store: AutoReviewStore, request_id: str, role: str) -> AutoReviewRequest | None:
    """The ended review's row. Publishes what a superseded one used."""
    final = store.get(request_id)
    if final is not None and final.state == "superseded":
        store.publish_usage(request_id, role=role, outcome=final.state)
    return final


def _defer_retry_fetch(store: AutoReviewStore, row: AutoReviewRequest, exc: Exception) -> None:
    """Queue a retrying head again after GitHub could not be read.

    A head with a saved review waits on the transient post schedule and
    fails once its window is spent. A retry after an unreadable answer stays on
    that schedule. A seat retry uses one of its retries.
    """
    message = f"{type(exc).__name__}: {exc}"
    logger.warning("auto review retry could not read GitHub request=%s: %s", row.id, message)
    if not (row.verify_pending_post or row.retry_result_json):
        if row.output_retry_count:
            store.retry_invalid_output(row, message, code="github_unavailable")
        else:
            store.retry_seat_failure(row, f"pull_unavailable: {message}")
        return
    now = time.time()
    attempt = int(row.post_attempts or 0) + 1
    since = float(row.post_retry_since or 0) or now
    if now - since >= POST_RETRY_WINDOW_SECONDS:
        store.mark_skipped(
            row.id,
            POST_TRANSIENT_FAILED_CODE,
            f"GitHub still unreadable after {attempt} attempts over "
            f"{(now - since) / 60:.0f} minutes: {message}",
            lease_owner=row.lease_owner,
        )
        return
    delay = min(POST_RETRY_MAX_DELAY_SECONDS, POST_RETRY_BASE_DELAY_SECONDS * 2 ** (attempt - 1))
    store.defer_recovery(
        row.id,
        retry_at=now + delay,
        code=TRANSIENT_POST_CODE,
        message=message,
        lease_owner=row.lease_owner,
    )


def _defer_late_retry(store: AutoReviewStore, job: AutoReviewRequest, message: str) -> None:
    """Queue a retry again after it ran past its deadline.

    A finished review keeps its result and waits to post. The row is read again,
    because the claim that started ``job`` does not show what the run stored.
    """
    row = store.get(job.id)
    if row is None or row.state != "running" or row.run_id != job.run_id:
        return
    if row.retry_result_json:
        _defer_retry_fetch(store, row, TimeoutError(message))
    else:
        store.retry_invalid_output(row, message, code="deadline_exceeded")


# Provider failures that can clear by themselves: no free seat, a workstation
# outage or a timed-out completion. The catch-all ``router_failed`` and
# ``kory_failed`` also cover a rejected token or a malformed request, so they
# are not listed. A bad configuration and a pinned-model mismatch stay
# ``review_failed``. Invalid gate output has its own retryable code.
_TRANSIENT_LLM_CODES = frozenset(
    {
        "kory_seat_exhausted",
        "kory_workstation_outage",
        "kory_timeout",
        "codex_timeout",
    }
)
_TRANSIENT_ROUTER_KINDS = frozenset({"seat_exhausted", "workstation_outage", "timeout"})
# A catch-all says nothing about the failure itself, so the error it was
# explicitly raised from (``raise ... from cause``) decides instead.
_CATCH_ALL_LLM_CODES = frozenset({"kory_failed"})
_CATCH_ALL_ROUTER_KINDS = frozenset({"kory_failed", "router_failed"})


def _provider_outage(exc: BaseException) -> bool:
    """True when ``exc`` or an exception it wraps is a transient provider failure."""
    return _provider_outage_code(exc) is not None


def _provider_outage_code(exc: BaseException, *, seat_only: bool = False) -> str | None:
    from mira.llm.kory import RouterTransportError

    llm_codes = {"kory_workstation_outage", "kory_timeout"} if seat_only else _TRANSIENT_LLM_CODES
    router_kinds = {"workstation_outage", "timeout"} if seat_only else _TRANSIENT_ROUTER_KINDS
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, TimeoutError):
            return None if seat_only else "timeout"
        # The first provider error in the chain decides: a deterministic one
        # is not overridden by an earlier outage it was raised while handling.
        # A catch-all defers to its explicit cause only; implicit context is
        # not followed, so ``from None`` and an unrelated error raised while
        # handling an outage both stay deterministic.
        if isinstance(current, LLMError):
            if current.code in _CATCH_ALL_LLM_CODES:
                current = current.__cause__
                continue
            return current.code if current.code in llm_codes else None
        if isinstance(current, RouterTransportError):
            if current.kind in _CATCH_ALL_ROUTER_KINDS:
                current = current.__cause__
                continue
            return current.kind if current.kind in router_kinds else None
        # An explicit cause always counts. Implicit context counts unless the
        # raise suppressed it (``from None``), so a deterministic error raised
        # while handling a timeout is not mistaken for an outage.
        if current.__cause__ is not None:
            current = current.__cause__
        elif not current.__suppress_context__:
            current = current.__context__
        else:
            current = None
    return None


def _saved_answers(store: AutoReviewStore, request_id: str, run_id: str) -> Any:
    """What earlier runs of this request asked. Unreadable rows only cost new calls."""
    from mira.llm.kory import OpenCall, SavedAnswer, SavedAnswers, review_skill_line

    kept: list[SavedAnswer] = []
    live: list[OpenCall] = []
    lost: list[str] = []
    try:
        kept = [SavedAnswer(*row) for row in store.kept_answers(request_id)]
        calls, lost = store.open_calls(request_id)
        live = [OpenCall(*call) for call in calls]
    except Exception:
        logger.warning("auto review saved answers unreadable request=%s", request_id, exc_info=True)
    return SavedAnswers(
        kept,
        open_calls=live,
        lost=lost,
        keep=partial(store.keep_answer, run_id=run_id),
        mark=partial(store.set_open_key, run_id=run_id),
        # Read at each call: a gate review can move to a route that excludes more.
        excluded=lambda model: line_excludes(review_skill_line.get() or "", model),
    )


async def _review(
    store: AutoReviewStore,
    req: AutoReviewRequest,
    reader: SnapshotReader,
    snapshot: FrozenSnapshot,
    provider: ReadOnlySnapshotProvider,
    engine_factory: Callable[..., Any],
    diff_text: str,
    carried: Any,
    reviewing_delta: bool,
) -> Any:
    """Run the engine on the frozen head. None when the review tried to write."""
    from mira.llm.kory import saved_answers

    engine = engine_factory(provider, seat_transport(store, req.id, req.run_id))
    usage = review_usage.ReviewUsage()
    saved = None
    counting = review_usage.current.set(usage)
    try:
        kwargs: dict[str, Any] = (
            {"previous_result": carried, "full_diff_text": snapshot.diff_text}
            if carried is not None
            else {}
        )
        if reviewing_delta:
            kwargs["incremental"] = True
        # Already on the pull request, or absent. Never a wait.
        # A matching description is left as captured. A matching author
        # comment is appended so the review reads it from the description.
        section = await load_author_self_review(reader, snapshot)
        pr_info = snapshot.pr_info()
        if section and section_for_head(pr_info.description, pr_info.head_sha) is None:
            body = (pr_info.description or "").rstrip()
            pr_info = replace(pr_info, description=f"{body}\n\n{section}" if body else section)
        saved = await asyncio.to_thread(_saved_answers, store, req.id, req.run_id)
        reusing = saved_answers.set(saved)
        try:
            decided = ReviewResult()
            result = await _beside(
                engine.review_snapshot(pr_info, diff_text, **kwargs),
                attach_review_decisions(
                    engine,
                    reader,
                    snapshot,
                    snapshot.diff_text,
                    decided,
                    required=req.role == "gate",
                    recorded=partial(_recorded_findings, store, req, snapshot.meta.head_sha),
                ),
            )
            add_decision_pass(result, decided)
        finally:
            saved_answers.reset(reusing)
        if result.decision_review is not None:
            usage.decisions = result.decision_review.outcome
        return None if await finish(_write_blocked, store, req, provider) else result
    finally:
        review_usage.current.reset(counting)
        # Saved before the review can end, which is when its use is published.
        await finish(store.add_usage, req.id, usage)
        abandoned: list[str] = []
        if saved is not None:
            logger.info(
                "auto review answers request=%s reused=%d asked=%d taken_over=%d asked_again=%d",
                req.id,
                saved.reused,
                saved.asked,
                saved.taken_over,
                saved.asked_again,
            )
            if not _stopping.get()():
                # This run did not ask these questions again.
                calls = saved.unclaimed()
                if calls and await finish(
                    store.drop_calls, req.id, req.run_id, [call.work_id for call in calls]
                ):
                    abandoned = [call.conversation_id for call in calls if call.conversation_id]
        # Queue the closes while this run still owns the review.
        await _close_seats(engine, abandoned)


async def _beside(
    review: Coroutine[Any, Any, ReviewResult], decisions: Coroutine[Any, Any, None]
) -> ReviewResult:
    """Run the review and its decision check at the same time, and wait for both.

    A failed check still lets the review finish, so that its answers are saved. A
    failed or stopped review ends the check first: no call outlives this function.
    """
    from mira.llm.kory import beside_review

    token = beside_review.set(True)
    stage_token = _review_stage.set("decisions")
    try:
        checking = asyncio.create_task(decisions)  # keeps the values set here
    finally:
        _review_stage.reset(stage_token)
        beside_review.reset(token)
    try:
        result = await review
        await checking
    except BaseException:
        checking.cancel()
        await asyncio.gather(checking, return_exceptions=True)
        raise
    return result


def _recorded_findings(
    store: AutoReviewStore, req: AutoReviewRequest, head_sha: str
) -> tuple[list[Any], str]:
    """The decision findings of this pull request, and the version reviewed before this one."""
    pull = (req.owner, req.repo, req.pr_number)
    last = store.latest_posted_head(req.platform, *pull, exclude_sha=head_sha)
    return store.dispositions_for_pull(*pull, platform=req.platform), last or ""


def _write_blocked(
    store: AutoReviewStore, req: AutoReviewRequest, provider: ReadOnlySnapshotProvider
) -> bool:
    """Skip a review that tried to write to GitHub."""
    if not provider.write_attempts:
        return False
    store.mark_skipped(
        req.id,
        "write_blocked",
        "review tried to write to GitHub: " + ", ".join(provider.write_attempts),
    )
    return True


def _installation_provider(installation_id: int) -> Any:
    """GitHub writer for one installation."""
    from mira.providers.github import GitHubProvider

    if _app_auth is None:
        raise RuntimeError("no GitHub App is configured")
    return GitHubProvider(partial(_app_auth.get_installation_token, installation_id))


def _posting_provider(req: AutoReviewRequest) -> Any:
    """GitHub writer for the installation that delivered the webhook."""
    from mira.providers.github import GitHubProvider

    if _app_auth is None:
        raise RuntimeError("no GitHub App is configured")
    token = partial(_app_auth.get_installation_token, req.installation_id)
    return GitHubProvider(token)


_app_auth: Any = None


def running_release() -> str:
    """What this process runs: its version, and its Cloud Run revision if it has one."""
    return f"{__version__} {os.environ.get('K_REVISION', '')}".strip()


class AutoReviewExecutor:
    """Claims queued heads. Starts only when the operator sets the flag."""

    def __init__(self, store: AutoReviewStore, reader_factory: ReaderFactory) -> None:
        self.store = store
        self.release = running_release()
        self._started_at: float | None = None
        self._next_beat = 0.0
        self._replaced = False
        self.reader_factory = reader_factory
        self.worker_id = "arw_" + uuid.uuid4().hex[:12]
        self._wake = asyncio.Event()
        self._loop_task: asyncio.Task[None] | None = None
        self._tasks: set[asyncio.Task[None]] = set()
        self._stopping = False
        self._claiming: asyncio.Future[AutoReviewRequest | None] | None = None
        self._claim_abandoned = False
        self._next_sweep = 0.0
        self._logged_minute = 0
        self._checks = ReviewCheckPublisher(store, self.worker_id)
        self._missed_pushes = MissedPushSweep(store, self.worker_id, reader_factory, self.wake)

    async def start(self) -> None:
        interrupted = await asyncio.to_thread(
            self.store.interrupt_expired, grace_seconds=ROLLOUT_GRACE_SECONDS
        )
        if interrupted:
            logger.warning("auto review: requeued %d head(s) with a lapsed lease", interrupted)
        self._loop_task = asyncio.create_task(self._loop())

    def wake(self) -> None:
        self._wake.set()

    async def stop(self) -> None:
        """Requeue the running reviews, then leave the list of live executors.

        No step may keep a later one from running, and the waits are bounded,
        because the platform kills the process soon after the stop signal. The
        store calls stay on the event loop: no request is open any more, and a
        full thread pool must not delay them.
        """
        self._stopping = True
        if self._loop_task is not None:
            self._loop_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._loop_task
        # First, so that a head claimed just now is requeued with the others below.
        await self._settle_claim()
        running: list[tuple[str, float]] = []
        try:
            running = self.store.forgive_shutdown(self.worker_id)
        except Exception:
            logger.exception("auto review: this shutdown counts as an interruption")
        tasks = [*self._tasks, *self._checks.tasks, *self._missed_pushes.tasks]
        await self._cancel(tasks, STOP_CLEANUP_SECONDS)
        for request_id, started_at in running:
            try:
                self.store.requeue_unposted(request_id, lease_owner=self.worker_id)
                self._log_shutdown_requeue(request_id, started_at)
            except Exception:
                logger.exception("auto review: requeue at shutdown failed for %s", request_id)
        await self._cancel(tasks, STOP_EXIT_SECONDS)
        self._checks.release()
        self._missed_pushes.release()
        try:
            self.store.remove_runner(self.worker_id)
        except Exception:
            logger.warning("auto review: executor row not removed", exc_info=True)

    @staticmethod
    async def _cancel(tasks: list[asyncio.Task[None]], seconds: float) -> None:
        pending = [task for task in tasks if not task.done()]
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.wait(pending, timeout=seconds)

    def _log_shutdown_requeue(self, request_id: str, started_at: float) -> None:
        """One line per review that this shutdown makes start again, so they can be counted."""
        row = self.store.get(request_id)
        if row is None or row.state not in ("queued", "running"):
            return
        # A post in flight keeps its lease and is checked on GitHub, not reviewed again.
        if row.lease_owner == self.worker_id:
            return
        logger.info(
            "auto review requeued at shutdown request=%s ran_seconds=%.0f",
            request_id,
            max(0.0, time.time() - started_at),
        )

    def _may_claim(self) -> bool:
        """False while a newer release runs. A failed check keeps the last answer.

        Runs in the claim thread only.
        """
        try:
            now = time.monotonic()
            if now >= self._next_beat:
                self._started_at = self.store.register_runner(
                    self.worker_id, self.release, self._started_at
                )
                self._next_beat = now + RUNNER_BEAT_SECONDS
            replaced = self.store.runner_replaced(self.worker_id)
        except Exception:
            logger.warning("auto review: live executor check failed", exc_info=True)
            return not self._replaced
        if replaced != self._replaced:
            self._replaced = replaced
            logger.info(
                "auto review executor %s %s",
                self.worker_id,
                "was replaced by a newer release and claims no new reviews"
                if replaced
                else "claims reviews again; no newer release is running",
            )
        return not replaced

    async def _next_job(self) -> AutoReviewRequest | None:
        """Claim one head off the event loop.

        A cancellation stops the wait, not the thread, and can also drop a job
        already claimed. ``stop`` waits for the claim, then requeues its head.
        """
        self._claiming = asyncio.ensure_future(poll_threads.review_claim(self._claim))
        return await asyncio.shield(self._claiming)

    def _claim(self) -> AutoReviewRequest | None:
        """In the claim thread: the newest head, unless this executor may not claim."""
        if self._stopping or not self._may_claim() or self._stopping:
            return None
        job = self.store.claim_next(
            self.worker_id,
            lease_seconds=LEASE_SECONDS,
            deadline_seconds=DEADLINE_SECONDS,
            # Only a gate review publishes the commit status.
            keep_gate=commit_status_enabled(),
        )
        if job is not None and self._claim_abandoned:
            # ``stop`` no longer waits, so nothing else gives this head back.
            self.store.requeue_unposted(job.id, lease_owner=self.worker_id)
            return None
        return job

    async def _settle_claim(self) -> None:
        """Let a claim in flight reach the database, for a bounded time."""
        if self._claiming is None or self._claiming.done():
            return
        await asyncio.wait({self._claiming}, timeout=STOP_CLAIM_SECONDS)
        # A claim that lands later gives its head back itself.
        self._claim_abandoned = not self._claiming.done()

    @naming.as_job("auto-review")
    async def _loop(self) -> None:
        while not self._stopping:
            await self._log_queue()
            try:
                await asyncio.to_thread(
                    self.store.interrupt_expired, grace_seconds=ROLLOUT_GRACE_SECONDS
                )
                # Every claimable head starts now. Reviews have no concurrency cap.
                while (job := await self._next_job()) is not None:
                    task = asyncio.create_task(self._run(job))
                    self._tasks.add(task)
                    task.add_done_callback(self._finished)
                await self._publish_resolutions()
            except Exception:
                logger.exception("auto review executor poll failed")
            # These run in the background: a review never waits for them.
            self._checks.kick(_app_auth)
            if _app_auth is not None:
                self._missed_pushes.kick()
            await self._wait()

    async def _log_queue(self) -> None:
        """Write this minute's ``review_queue`` line unless another instance has.

        A failed claim or read drops the line and never stops the loop.
        """
        now = time.time()
        minute = int(now // 60)
        if minute == self._logged_minute:
            return
        self._logged_minute = minute
        try:
            if await asyncio.to_thread(self.store.claim_queue_minute, self.worker_id, now):
                queue_metrics.review_queue(await asyncio.to_thread(self.store.queue_snapshot, now))
        except Exception:
            logger.warning("review_queue line skipped", exc_info=True)

    async def _publish_resolutions(self) -> None:
        """Retry accepted decision resolutions not yet on GitHub, at most once a minute."""
        from mira.registry.required_decisions import reconcile_resolutions

        now = time.monotonic()
        if _app_auth is None or now < self._next_sweep:
            return
        self._next_sweep = now + RESOLUTION_SWEEP_SECONDS
        await reconcile_resolutions(self.store, _installation_provider)

    def _finished(self, task: asyncio.Task[None]) -> None:
        self._tasks.discard(task)
        self.wake()

    async def _wait(self) -> None:
        self._wake.clear()
        sleep_task = asyncio.create_task(asyncio.sleep(POLL_SECONDS))
        wake_task = asyncio.create_task(self._wake.wait())
        try:
            await asyncio.wait({sleep_task, wake_task}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in (sleep_task, wake_task):
                if not task.done():
                    task.cancel()
            pending = asyncio.gather(sleep_task, wake_task, return_exceptions=True)
            try:
                await asyncio.shield(pending)
            except asyncio.CancelledError:
                await pending
                raise

    async def _run(self, job: AutoReviewRequest) -> None:
        def request_changed(request: AutoReviewRequest) -> None:
            nonlocal job
            job = request

        async def heartbeat() -> None:
            while True:
                await asyncio.sleep(max(1.0, LEASE_SECONDS / 3))
                if not await asyncio.to_thread(
                    self.store.heartbeat, job.id, self.worker_id, LEASE_SECONDS
                ):
                    return

        _stopping.set(lambda: self._stopping)
        pulse = asyncio.create_task(heartbeat())
        try:
            # Its own trace, linked to the request that queued it when this
            # process saw that request.
            with datadog.span(
                "mira.review.run",
                tags={"mira.role": job.role},
                link=datadog.take_origin(f"auto_review:{job.id}"),
                detached=True,
            ):
                async with ReviewBudget(DEADLINE_SECONDS):
                    await execute_request(
                        self.store, job, self.reader_factory, on_request_changed=request_changed
                    )
        except TimeoutError:
            late = "the review did not finish in time"
            if job.output_retry_count:
                await finish(_defer_late_retry, self.store, job, late)
            else:
                await finish(
                    self.store.mark_skipped,
                    job.id,
                    "deadline_exceeded",
                    late,
                    lease_owner=self.worker_id,
                    unposted_only=True,
                )
        except asyncio.CancelledError:
            await finish(self.store.requeue_unposted, job.id, lease_owner=self.worker_id)
            raise
        except Exception:
            logger.exception("auto review executor crashed on %s", job.id)
            await finish(
                self.store.mark_skipped,
                job.id,
                "internal_error",
                "internal_error",
                lease_owner=self.worker_id,
                unposted_only=True,
            )
        finally:
            pulse.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await pulse
            # A reservation left without an outcome no longer has a writer.
            # Expire it now so the sweep verifies GitHub without waiting out
            # the lease the heartbeat last renewed.
            await finish(self.store.expire_pending_lease, job.id, self.worker_id)


def _reader_factory(app_auth: Any) -> ReaderFactory:
    from mira.dashboard.api import _app_db

    async def factory(owner: str, repo: str, installation_id: int) -> SnapshotReader:
        record = await asyncio.to_thread(_app_db.get_repo, owner, repo, platform="github")
        install = installation_id or (record.installation_id if record else 0)
        if not install:
            raise SnapshotError(
                "repo_not_installed", f"{owner}/{repo} has no GitHub App installation"
            )
        token = partial(app_auth.get_installation_token, install)
        return SnapshotReader(owner, repo, token)

    return factory


async def start_auto_review(app_auth: Any) -> None:
    """Create the tables. Claim work only when the flag is on."""
    global _executor, _app_auth
    from mira.dashboard.api import _app_db

    _app_auth = app_auth
    store = await asyncio.to_thread(AutoReviewStore, _app_db)
    if not flag_on():
        logger.info("%s is unset; secondary reviewer is off", "KORY_SOURCE_AUTO_REVIEW")
        return
    if app_auth is None:
        logger.warning("auto review flag is on but no GitHub App is configured")
        return
    _executor = AutoReviewExecutor(store, _reader_factory(app_auth))
    await _executor.start()
    logger.info("auto review executor %s started", _executor.worker_id)
    # A host that holds a router configuration answers its own seat calls.
    from mira.auto_review.worker import start_local_reviewer

    await start_local_reviewer()


async def stop_auto_review() -> None:
    global _executor, _app_auth
    executor, _executor = _executor, None
    _app_auth = None
    from mira.auto_review.worker import stop_local_reviewer

    # The requeue goes first: stopping the local reviewer has no time limit.
    try:
        if executor is not None:
            await executor.stop()
    finally:
        await stop_local_reviewer()
