"""The secondary reviewer's GitHub write, through ``mira.review_publish``.

One ``COMMENT`` review, anchored to the frozen head. The body and every
inline comment carry the secondary-reviewer label and that sha. A second
call for a head that already posted returns the existing review id.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from contextvars import ContextVar
from dataclasses import replace
from typing import Any

from mira.auto_review.activity import record_posted_review
from mira.auto_review.config import REVIEW_EVENT, review_preamble
from mira.auto_review.result_codec import dump_result
from mira.auto_review.reviewer_routing import ReviewerRouting
from mira.auto_review.store import (
    POST_TRANSIENT_FAILED_CODE,
    UNANCHORED_POST_FAILED_CODE,
    AutoReviewStore,
)
from mira.core.review_finish import BLOCKER_CEILING
from mira.exceptions import StaleReviewError, UnanchoredReviewError
from mira.models import PRInfo, ReviewResult, Severity
from mira.off_loop import finish
from mira.review_publish import (
    PublishOptions,
    RenderedReview,
    publish_review,
    render_review,
    walkthrough_confidence,
)

logger = logging.getLogger(__name__)

# A transient GitHub failure requeues the head. Backoff doubles from the base
# up to the cap. The head is marked failed only once the window has passed
# since its first transient failure.
POST_RETRY_WINDOW_SECONDS = 2 * 60 * 60
POST_RETRY_BASE_DELAY_SECONDS = 30.0
POST_RETRY_MAX_DELAY_SECONDS = 10 * 60.0
TRANSIENT_POST_CODE = "post_transient"

_TOO_MANY = re.compile(r"too many (\d{3}) error responses")


class ReviewPostDeferred(Exception):
    """The GitHub write failed transiently and the head was queued again."""

    def __init__(self, attempt: int, delay: float, cause: BaseException) -> None:
        super().__init__(
            f"review post deferred (attempt {attempt}, retry in {delay:.0f}s): {cause}"
        )
        self.attempt = attempt
        self.delay = delay


def _transient_status(status: int) -> bool:
    return status >= 500 or status in (403, 429)


def is_transient_post_error(exc: BaseException) -> bool:
    """Whether a provider failure is worth retrying later.

    GitHub 5xx, 429, a secondary rate limit, a connection error, or a
    timeout anywhere in the exception chain. Any other 4xx is final.
    """
    import httpx
    import requests  # type: ignore[import-untyped]
    import urllib3.exceptions
    from github import GithubException, RateLimitExceededException

    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, StaleReviewError):
            return False
        if isinstance(current, RateLimitExceededException):
            return True
        if isinstance(current, GithubException):
            status = int(current.status or 0)
            if status >= 500 or status == 429:
                return True
            if status == 403:
                return "rate limit" in str(current).lower()
            if status:
                return False
        match = _TOO_MANY.search(str(current))
        if match:
            return _transient_status(int(match.group(1)))
        if isinstance(
            current,
            (
                ConnectionError,
                TimeoutError,
                httpx.TransportError,
                requests.exceptions.ConnectionError,
                requests.exceptions.Timeout,
                requests.exceptions.RetryError,
                urllib3.exceptions.MaxRetryError,
                urllib3.exceptions.ProtocolError,
                urllib3.exceptions.TimeoutError,
            ),
        ):
            return True
        current = current.__cause__ or current.__context__
    return False


async def find_posted_review(
    provider: object, pr_info: PRInfo, marker: str, *, required: bool = False
) -> int | None:
    """Id of a review already on the pull request for this head and role.

    A provider without the lookup returns None.
    """
    find = getattr(provider, "find_review_with_marker", None)
    if find is None:
        if required:
            raise RuntimeError("provider cannot verify the outcome of the previous review post")
        return None
    found = await find(pr_info, marker)
    return int(found) if found else None


async def adopted_confidence(
    provider: object, pr_info: PRInfo, review_id: int, local_confidence: int
) -> int:
    """The score to record for an adopted review.

    ``shown`` is the walkthrough score the adopted review itself shows (0 when
    the provider cannot read it or it cannot be verified) and
    ``local_confidence`` is the clamped score of this result (0 when it has
    none). With a local score, the lower of the two: a lower adopted score
    wins, and text forged into the adopted body cannot lift the score above
    what the findings allow. With no local score, a verified score at the
    Blocker ceiling or below is kept, so it still fails the gate status, and
    any higher score is 0, so the head is never final on the adopted body
    alone. 0 leaves the head eligible for another review.
    """
    read = getattr(provider, "get_review_body", None)
    if read is None:
        return 0
    try:
        body = await read(pr_info, review_id)
    except Exception as exc:
        logger.warning("auto review: could not read adopted review %s: %s", review_id, exc)
        return 0
    shown = walkthrough_confidence(body or "")
    if local_confidence > 0:
        return min(shown, local_confidence)
    return shown if 0 < shown <= BLOCKER_CEILING else 0


review_routing_context: ContextVar[ReviewerRouting | None] = ContextVar(
    "auto_review_routing", default=None
)


REQUIRED_CHECK_INCOMPLETE = "Required review check incomplete: no verdict after retries"


def _review_marker(head_sha: str, role: str, incomplete: bool) -> str:
    preamble = review_preamble(head_sha, role)
    if incomplete:
        preamble = preamble.removesuffix(f"Role: {role}") + (
            f"Role: incomplete\n\n{REQUIRED_CHECK_INCOMPLETE}"
        )
    return preamble


def _publish_options(
    head_sha: str, role: str, routing: dict[str, Any] | None, *, incomplete: bool = False
) -> PublishOptions:
    """The secondary reviewer's labels: head preamble, comment prefix, routing footer."""
    preamble = _review_marker(head_sha, role, incomplete)
    return PublishOptions(
        bot_name="kory-source",
        heading=preamble,
        comment_prefix=preamble,
        footer_suffix=_routing_footer(routing),
        commit_sha=head_sha,
        require_current_head=True,
    )


def render_secondary_review(
    result: ReviewResult,
    head_sha: str,
    role: str = "opinion",
    routing: dict[str, Any] | None = None,
    diff_text: str | None = None,
) -> RenderedReview:
    """The exact review the secondary reviewer posts, through the shared renderer."""
    options = _publish_options(head_sha, role, routing, incomplete=result.required_check_incomplete)
    if result.required_check_incomplete and result.walkthrough is not None:
        result = replace(result, walkthrough=replace(result.walkthrough, confidence_score=None))
    rendered = render_review(result, diff_text, options)
    if not result.required_check_incomplete:
        return rendered
    # The ship waiter also reads ratings in free text, including the fallback body.
    return replace(
        rendered,
        body=rendered.body.replace("Confidence: ", "Confidence "),
        body_with_all_findings=rendered.body_with_all_findings.replace(
            "Confidence: ", "Confidence "
        ),
        inline=tuple(
            replace(item, body=item.body.replace("Confidence: ", "Confidence "))
            for item in rendered.inline
        ),
    )


def posted_confidence(
    result: ReviewResult, head_sha: str, role: str, diff_text: str | None = None
) -> int:
    """The ``Confidence: N/5`` the posted body shows, or 0 when it shows none."""
    return render_secondary_review(result, head_sha, role, diff_text=diff_text).confidence


def _routing_footer(routing: dict[str, Any] | None) -> str:
    if routing is None:
        return ""
    detected = ", ".join(routing["detected_companies"]) or "unknown"
    preference = " then ".join(routing["preference"])
    return (
        f"Code families: {detected}  \n"
        f"Requested preference: {preference}  \n"
        f"Fallback: {routing['fallback']}"
    )


async def post_secondary_review(
    provider: object,
    pr_info: PRInfo,
    result: ReviewResult,
    head_sha: str,
    role: str = "opinion",
    routing: dict[str, Any] | None = None,
    diff_text: str | None = None,
    *,
    rendered: RenderedReview | None = None,
    on_published: Any = None,
) -> int:
    """Post the frozen review through ``publish_review`` on ``head_sha``.

    ``diff_text`` is the pull request diff at ``head_sha``. Comments outside
    it go in the review body. ``rendered`` is the review already rendered for
    this result, so the posted body and the recorded confidence are the same.
    """
    if REVIEW_EVENT != "COMMENT":
        raise RuntimeError("secondary review event must stay COMMENT")
    if rendered is None:
        rendered = render_secondary_review(result, head_sha, role, routing, diff_text)
    published = await publish_review(
        provider,
        pr_info,
        result,
        diff_text,
        _publish_options(head_sha, role, routing, incomplete=result.required_check_incomplete),
        rendered=rendered,
    )
    if on_published is not None:
        on_published(published)
    return published.review_id


def actual_models_from_work(store: AutoReviewStore, request_id: str) -> list[str]:
    """Models the seat reported on answers that produced review text.

    ``work.model`` is the requested id and is not used. Close calls, failures,
    and an ``unknown`` report contribute nothing.
    """
    models: list[str] = []
    for work in store.work_for_request(request_id):
        if work.is_close or work.state != "answered" or work.error_code:
            continue
        if not work.text.strip():
            continue
        actual = work.actual_model.strip()
        if not actual or actual.lower() == "unknown":
            continue
        if actual not in models:
            models.append(actual)
    return models


async def post_if_current(
    store: AutoReviewStore,
    request_id: str,
    provider: object,
    pr_info: PRInfo,
    result: ReviewResult,
    head_sha: str,
    *,
    lines_changed: int = 0,
    diff_text: str | None = None,
    lease_owner: str | None = None,
) -> int | None:
    """Post at most once. Superseded and already-posted heads do not write again.

    A review of this head and role already on the pull request is adopted
    instead of posted again. A transient GitHub failure releases the
    reservation, keeps the finished result, and queues the head for a later
    attempt (``ReviewPostDeferred``); after ``POST_RETRY_WINDOW_SECONDS`` it
    is marked ``post_failed``. Any other failure is marked ``post_failed``
    and re-raised. The request that records the post also records one
    dashboard review event; ``lines_changed`` is its diff size.

    An incomplete required repository rule uses the seat retry schedule unless
    there are Blockers to publish. Those findings are labeled as incomplete. An
    unfinished decision check never holds a review back: the review says that
    decisions were not checked, and posts.
    """
    existing = await finish(store.get, request_id)
    if existing is None:
        return None
    if existing.state == "posted" and existing.posted_review_id not in {"", "pending"}:
        return int(existing.posted_review_id or 0)
    if lease_owner is not None and existing.lease_owner != lease_owner:
        return None
    if not await finish(store.repository_allows, existing):
        await finish(
            store.mark_skipped,
            request_id,
            "repository_disabled",
            "The repository was disabled.",
            lease_owner=existing.lease_owner,
        )
        return None
    result.actual_models = list(
        dict.fromkeys(
            result.actual_models + await finish(actual_models_from_work, store, request_id)
        )
    )
    preference = review_routing_context.get()
    routing = preference.audit(result.actual_models) if preference else None
    role = existing.role or "opinion"
    # Rendered once: the posted body and the stored confidence come from it.
    rendered = render_secondary_review(result, head_sha, role, routing, diff_text)
    marker = _review_marker(head_sha, role, result.required_check_incomplete)
    if request_id.startswith("ar_manual_"):
        # Recovery can adopt only a post from this run, even on an unchanged head.
        marker = f"<!-- review-request:{request_id} -->"
        rendered = replace(
            rendered,
            body=f"{rendered.body}\n\n{marker}",
            body_with_all_findings=f"{rendered.body_with_all_findings}\n\n{marker}",
        )
    if not await finish(
        store.begin_post,
        request_id,
        result_json=dump_result(result),
        lease_owner=lease_owner if lease_owner is not None else existing.lease_owner,
    ):
        return None
    if result.required_check_incomplete and not any(
        comment.severity == Severity.BLOCKER for comment in result.comments
    ):
        if role == "gate" and await finish(store.repository_allows, existing):
            try:
                await publish_gate_status(provider, pr_info, result, head_sha, raise_transient=True)
            except Exception as exc:
                await finish(_defer, store, existing, result, exc)

        def retry_later() -> None:
            store.cancel_post(existing.id, lease_owner=existing.lease_owner)
            store.retry_seat_failure(existing, REQUIRED_CHECK_INCOMPLETE)

        await finish(retry_later)
        return None
    try:
        adopted = await find_posted_review(
            provider, pr_info, marker, required=bool(existing.verify_pending_post)
        )
    except Exception as exc:
        if existing.verify_pending_post or is_transient_post_error(exc):
            # Posting blind could duplicate a review an earlier attempt left.
            await finish(_defer, store, existing, result, exc)
        logger.warning(
            "auto review: could not list reviews request=%s, posting: %s", request_id, exc
        )
        adopted = None
    if not await finish(store.repository_allows, existing):
        await finish(
            store.mark_skipped,
            request_id,
            "repository_disabled",
            "The repository was disabled.",
            lease_owner=existing.lease_owner,
        )
        return None
    if adopted:
        return await _adopt(
            store,
            existing,
            provider,
            pr_info,
            result,
            head_sha,
            role,
            adopted,
            routing,
            lines_changed,
            rendered.confidence,
        )
    posted: list[Any] = []
    try:
        review_id = await post_secondary_review(
            provider,
            pr_info,
            result,
            head_sha,
            role,
            routing,
            diff_text=diff_text,
            rendered=rendered,
            on_published=posted.append,
        )
    except StaleReviewError:
        await finish(store.cancel_post, request_id, lease_owner=existing.lease_owner)
        return None
    except Exception as exc:
        if isinstance(exc, UnanchoredReviewError) and not is_transient_post_error(exc):
            # Retryable: the next pull request event queues this head again.
            await finish(
                store.mark_skipped,
                request_id,
                UNANCHORED_POST_FAILED_CODE,
                str(exc),
                lease_owner=existing.lease_owner,
            )
            raise
        if not is_transient_post_error(exc):
            await finish(
                store.mark_skipped,
                request_id,
                "post_failed",
                str(exc),
                lease_owner=existing.lease_owner,
            )
            raise
        # GitHub can create the review and still answer with a server error.
        try:
            adopted = await find_posted_review(provider, pr_info, marker)
        except Exception:
            adopted = None
        if adopted:
            return await _adopt(
                store,
                existing,
                provider,
                pr_info,
                result,
                head_sha,
                role,
                adopted,
                routing,
                lines_changed,
                rendered.confidence,
            )
        await finish(_defer, store, existing, result, exc)
    marked = recorded = False

    def record() -> None:
        nonlocal recorded
        if marked and posted and not recorded:
            recorded = True
            _record_required(store, existing, pr_info, result, head_sha, role, posted[0])

    def mark() -> bool:
        nonlocal marked
        marked = _mark_posted(
            store, existing, pr_info, result, review_id, routing, lines_changed, rendered.confidence
        )
        if role != "gate":
            record()
        return marked

    try:
        if not await finish(mark):
            return None
        if role == "gate" and await finish(store.repository_allows, existing):
            await publish_gate_status(provider, pr_info, result, head_sha)
        # Recorded after the first gate status, so a citation's refreshed status
        # (which needs this record) always follows it.
        await finish(record)
    except asyncio.CancelledError:
        # A posted head is never posted again, so nothing later would record these.
        await finish(record)
        raise
    return review_id


def _record_required(
    store: AutoReviewStore,
    existing: Any,
    pr_info: PRInfo,
    result: ReviewResult,
    head_sha: str,
    role: str,
    published: Any,
) -> None:
    """Record each posted required-decision finding for this head, if the repository is still on.

    A finding that cannot be recorded never raises.
    """
    if not store.repository_allows(existing):
        return
    try:
        from mira.registry.required_decisions import record_posted

        record_posted(
            store,
            pr_info,
            result,
            published,
            head_sha=head_sha,
            base_sha=existing.base_sha or pr_info.base_sha or "",
            role=role,
            platform=existing.platform,
            installation_id=int(existing.installation_id or 0),
            bot_name=_publish_options(head_sha, role, None).bot_name,
        )
    except Exception:
        logger.warning("auto review: required-decision findings not recorded", exc_info=True)


def _mark_posted(
    store: AutoReviewStore,
    existing: Any,
    pr_info: PRInfo,
    result: ReviewResult,
    review_id: int,
    routing: dict[str, Any] | None,
    lines_changed: int,
    confidence: int,
) -> bool:
    """Record the post; only the call that moves the request to posted records its event.

    ``confidence`` is the score the rendered body shows, so a head whose
    review carries a Blocker is never stored as a final 5/5.
    """
    if not store.mark_posted(
        existing.id,
        review_id,
        routing,
        confidence,
        lease_owner=existing.lease_owner,
        required_check_incomplete=result.required_check_incomplete,
    ):
        return False
    record_posted_review(existing, pr_info, result, lines_changed=lines_changed)
    return True


async def _adopt(
    store: AutoReviewStore,
    existing: Any,
    provider: object,
    pr_info: PRInfo,
    result: ReviewResult,
    head_sha: str,
    role: str,
    review_id: int,
    routing: dict[str, Any] | None,
    lines_changed: int,
    local_confidence: int,
) -> int | None:
    confidence = await adopted_confidence(provider, pr_info, review_id, local_confidence)
    logger.info(
        "auto review: adopted review %s already on GitHub request=%s head=%s role=%s",
        review_id,
        existing.id,
        head_sha,
        role,
    )
    if not await finish(
        _mark_posted,
        store,
        existing,
        pr_info,
        result,
        review_id,
        routing,
        lines_changed,
        confidence,
    ):
        return None
    if role == "gate" and await finish(store.repository_allows, existing):
        await publish_gate_status(
            provider, pr_info, result, head_sha, adopted_confidence=confidence
        )
    return review_id


def _defer(store: AutoReviewStore, existing: Any, result: ReviewResult, exc: BaseException) -> None:
    """Queue the head for a later attempt, or fail it once the window is spent.

    Always raises: ``ReviewPostDeferred`` when queued again, ``exc`` when failed.
    """
    now = time.time()
    attempt = int(existing.post_attempts or 0) + 1
    since = float(existing.post_retry_since or 0) or now
    if now - since >= POST_RETRY_WINDOW_SECONDS:
        store.mark_skipped(
            existing.id,
            POST_TRANSIENT_FAILED_CODE,
            f"GitHub write still failing after {attempt} attempts over "
            f"{(now - since) / 60:.0f} minutes: {exc}",
            lease_owner=existing.lease_owner,
        )
        raise exc
    delay = min(POST_RETRY_MAX_DELAY_SECONDS, POST_RETRY_BASE_DELAY_SECONDS * 2 ** (attempt - 1))
    if not store.defer_post(
        existing.id,
        retry_at=now + delay,
        result_json=dump_result(result),
        code=TRANSIENT_POST_CODE,
        message=str(exc),
        lease_owner=existing.lease_owner,
    ):
        raise exc
    raise ReviewPostDeferred(attempt, delay, exc) from exc


COMMIT_STATUS_ENV = "MIRA_GITHUB_COMMIT_STATUS"
GATE_STATUS_CONTEXT = "kory-source/gate"


def commit_status_enabled() -> bool:
    return os.environ.get(COMMIT_STATUS_ENV, "").strip() == "1"


def gate_status(
    blockers: int,
    warnings: int,
    *,
    required_check_incomplete: bool,
    adopted_confidence: int | None = None,
) -> tuple[str, str]:
    if blockers:
        return "failure", f"{blockers} blocker(s), {warnings} warning(s)"
    if adopted_confidence and adopted_confidence <= BLOCKER_CEILING:
        return "failure", f"Posted review scored {adopted_confidence}/5"
    if required_check_incomplete:
        return "error", REQUIRED_CHECK_INCOMPLETE
    return "success", f"0 blocker(s), {warnings} warning(s)" if warnings else "No blockers"


async def publish_gate_status(
    provider: object,
    pr_info: PRInfo,
    result: ReviewResult,
    head_sha: str,
    *,
    adopted_confidence: int | None = None,
    raise_transient: bool = False,
) -> bool:
    """Opt-in GitHub commit status for a gate review.

    ``failure`` when the review has a Blocker, ``error`` when a required check
    is incomplete, and ``success`` when the gate passes. The review
    itself stays a ``COMMENT``; whether the status is required is the
    repository's branch protection, which Kory Source never changes.

    ``adopted_confidence`` is the score recorded for a review already on the
    pull request, which this result did not post. A score at the Blocker
    ceiling or below reports ``failure`` even when the local findings have no
    Blocker. An unverified score (0) leaves the local findings to decide.
    ``raise_transient`` leaves a recoverable write failure to the caller's
    posting retry while it still holds the post reservation.
    """
    if not commit_status_enabled() or not head_sha:
        return False
    post = getattr(provider, "post_commit_status", None)
    if post is None:
        return False
    blockers = sum(1 for c in result.comments if c.severity == Severity.BLOCKER)
    warnings = sum(1 for c in result.comments if c.severity == Severity.WARNING)
    state, description = gate_status(
        blockers,
        warnings,
        required_check_incomplete=result.required_check_incomplete,
        adopted_confidence=adopted_confidence,
    )
    try:
        await post(pr_info, head_sha, state, description, GATE_STATUS_CONTEXT, pr_info.url)
    except Exception as exc:
        if raise_transient and is_transient_post_error(exc):
            raise
        logger.warning("auto review: gate commit status not posted: %s", exc)
        return False
    return True
