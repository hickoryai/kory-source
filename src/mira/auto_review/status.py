"""One rule for where a pull request's review stands. Read-only.

``review_statuses`` answers for many pull requests with a fixed number of
queries. Every place that shows a review state must use it, so they agree.

Each role's latest round of a commit gives that role's state. A rerun that was
skipped or replaced leaves the commit's earlier posted review standing. The
commit itself is then settled in this order:

1. A posted 5/5 review, any role and any round, is ``passed``, unless the
   latest posted gate review still has a Blocker.
2. Otherwise the gate review decides. With no gate review on record, the
   other role's review does.

A review whose required repository rule did not finish is never ``passed``.

Blocker and warning counts come from stored records: the required-decision
rows of that review, or else its dashboard event. The event has no request ID,
so it is matched on when the review started and finished. A count that cannot
be matched with certainty is ``None``, never zero.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from contextlib import closing
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from typing import Any, Literal

from mira.auto_review.poster import TRANSIENT_POST_CODE
from mira.auto_review.store import (
    FINAL_CONFIDENCE,
    FINAL_REVIEW_POSTED_CODE,
    INTERRUPT_CAP_CODE,
    MAX_INTERRUPTIONS,
    POST_TRANSIENT_FAILED_CODE,
    PROVIDER_ERROR_CODE,
    PULL_CLOSED_CODE,
    RETRYABLE_SKIP_CODES,
    REVIEW_OUTPUT_INVALID_CODE,
    SEAT_RETRY_DELAYS,
    SEAT_RETRY_EXHAUSTED_CODE,
    UNANCHORED_POST_FAILED_CODE,
    AutoReviewStore,
    StatusFinding,
    StatusRow,
)
from mira.core.review_finish import BLOCKER_CEILING
from mira.registry.required_decisions import is_cleared

ReviewState = Literal[
    "none",
    "queued",
    "reviewing",
    "waiting",
    "retrying",
    "skipped",
    "passed",
    "blockers",
    "superseded",
]

GATE = "gate"
# The event is written right after the row is marked posted.
_EVENT_START_TOLERANCE = 0.25
_EVENT_DELAY_SECONDS = 60.0

_NO_ACTION = "No action needed."
_WAIT_OR_REQUEST = "No action needed. To run it now, request a review."
_RETRY_OR_REQUEST = (
    "The next pull request event retries this commit. To run it now, request a review."
)
_PUSH_OR_REQUEST = "This commit is not retried by itself. Push a new commit or request a review."
_INCOMPLETE_REASON = "A required review check did not finish."
_SEAT_REASONS = {
    "seat_exhausted": "No eligible review account has room.",
    "timeout": "The review account did not answer in time.",
}

# Plain words for stored codes. A stored message can hold internal error text,
# so it is never returned.
_SKIP_REASONS = {
    INTERRUPT_CAP_CODE: "The review was interrupted too many times.",
    SEAT_RETRY_EXHAUSTED_CODE: "The review model stayed unavailable through every retry.",
    PROVIDER_ERROR_CODE: "The review model was unavailable.",
    PULL_CLOSED_CODE: "The pull request closed before the review could run again.",
    REVIEW_OUTPUT_INVALID_CODE: "The review model returned an answer that could not be read.",
    POST_TRANSIENT_FAILED_CODE: "GitHub did not respond while the review was being posted.",
    UNANCHORED_POST_FAILED_CODE: "GitHub refused the finished review.",
    "post_failed": "GitHub refused the finished review.",
    "post_retry_exhausted": "The pull request kept changing while the review was being posted.",
    "github_unavailable": "GitHub could not be read.",
    "deadline_exceeded": "The review did not finish in time.",
    "paused": "Automatic reviews were paused.",
    "repository_disabled": "Reviews were disabled for this repository.",
    "diff_unavailable": "GitHub could not provide the changes to review.",
    "pr_not_found": "GitHub could not find the pull request.",
    "stale_request": "The pull request closed or changed before the review started.",
    FINAL_REVIEW_POSTED_CODE: "Not needed. This commit already has a 5/5 review.",
}


@dataclass(frozen=True)
class RoleStatus:
    role: str
    state: ReviewState
    reason: str
    next_step: str
    started_at: str | None = None
    attempt: int | None = None
    max_attempts: int | None = None
    blockers: int | None = None
    warnings: int | None = None
    # When a review that failed more than once runs again.
    retry_at: str | None = None
    # When the last run failed, for a review that gave up or has a ``retry_at``.
    failed_at: str | None = None


@dataclass(frozen=True)
class ReviewStatus:
    pr_number: int
    head_sha: str
    state: ReviewState
    reason: str
    next_step: str
    # The role whose review gives ``state`` and the fields below.
    settled_by: str | None = None
    started_at: str | None = None
    attempt: int | None = None
    max_attempts: int | None = None
    blockers: int | None = None
    warnings: int | None = None
    retry_at: str | None = None
    failed_at: str | None = None
    roles: tuple[RoleStatus, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return asdict(self) | {"roles": [asdict(role) for role in self.roles]}


@dataclass(frozen=True)
class _Result:
    """What one posted review found. ``None`` means the records cannot say."""

    blockers: int | None
    warnings: int | None
    # A Blocker was posted and every one has since been settled by a decision.
    cleared: bool = False


def review_statuses(
    store: AutoReviewStore,
    owner: str,
    repo: str,
    pr_numbers: Iterable[int],
    *,
    heads: Mapping[int, str] | None = None,
    platform: str = "github",
) -> dict[int, ReviewStatus]:
    """Status of each pull request's newest commit, or of the one named in ``heads``."""
    named = heads or {}
    wanted = {number: [named.get(number, "")] for number in pr_numbers}
    found = commit_statuses(store, owner, repo, wanted, platform=platform)
    return {number: statuses[0] for number, statuses in found.items()}


def commit_statuses(
    store: AutoReviewStore,
    owner: str,
    repo: str,
    wanted: Mapping[int, Sequence[str]],
    *,
    platform: str = "github",
) -> dict[int, list[ReviewStatus]]:
    """Status of each named commit of each pull request, in the order given.

    An empty name stands for the pull request's newest commit. The stored rounds and
    findings are read once, however many commits are named. A pull request with many
    pushes has many of both, and reading them again for each commit kept the
    interpreter busy while decision searches waited.
    """
    by_pr: dict[int, list[StatusRow]] = {number: [] for number in wanted}
    for row in store.status_rows(platform, owner, repo, list(wanted)):
        by_pr[row.pr_number].append(row)

    newest = {number: _newest_head(rows) for number, rows in by_pr.items()}
    heads = {number: [sha or newest[number] for sha in shas] for number, shas in wanted.items()}
    by_head: dict[tuple[int, str], list[StatusRow]] = {
        (number, sha): [] for number, shas in heads.items() for sha in shas
    }
    for rows in by_pr.values():
        for row in rows:
            if (group := by_head.get((row.pr_number, row.head_sha))) is not None:
                group.append(row)
    posted = [row for rows in by_head.values() for row in rows if row.state == "posted"]
    results = _results(store, platform, owner, repo, posted)
    return {
        number: [
            _head_status(number, sha, by_head[number, sha], by_pr[number], newest[number], results)
            for sha in shas
        ]
        for number, shas in heads.items()
    }


def _newest_head(rows: list[StatusRow]) -> str:
    """The commit pushed last.

    A commit replaced in every role is passed over while another has a live or
    finished review: after a force-push back, that other commit is current.
    """
    if not rows:
        return ""
    live = [row for row in rows if row.state != "superseded"] or rows
    return max(live, key=lambda row: (row.created_at, row.id)).head_sha


def _head_status(
    number: int,
    head_sha: str,
    rows: list[StatusRow],
    all_rows: list[StatusRow],
    newest: str,
    results: Mapping[str, _Result],
) -> ReviewStatus:
    if not rows:
        return ReviewStatus(
            number,
            head_sha,
            "none",
            "No review on record.",
            "Request a review if this commit needs one.",
        )
    roles: dict[str, RoleStatus] = {}
    latest_posted: dict[str, StatusRow] = {}
    for role in sorted({row.role for row in rows}, key=lambda name: (name != GATE, name)):
        # The current row, then archived rounds, newest first.
        rounds = sorted(
            (row for row in rows if row.role == role),
            key=lambda row: (not row.archived, row.created_at, row.id),
            reverse=True,
        )
        current = rounds[0]
        posted = next((row for row in rounds if row.state == "posted"), None)
        if posted is not None:
            latest_posted[role] = posted
            if current.state in ("skipped", "superseded"):
                current = posted
        blocked_by_running = any(
            row.state == "running" and row.role == role and row.head_sha != head_sha
            for row in all_rows
        )
        roles[role] = _role_status(
            current, results.get(current.id), blocked_by_running, head_sha == newest
        )

    settled = roles.get(GATE) or next(iter(roles.values()))
    gate_post = latest_posted.get(GATE)
    gate_blocked = (
        gate_post is not None
        and _posted_status(gate_post, results[gate_post.id]).state == "blockers"
    )
    if not gate_blocked and settled.state != "passed":
        finals = [
            row
            for row in rows
            if row.state == "posted"
            and row.posted_confidence == FINAL_CONFIDENCE
            and _posted_status(row, results[row.id]).state == "passed"
        ]
        if finals:
            latest = max(finals, key=lambda row: (row.finished_at, row.id))
            settled = _posted_status(latest, results[latest.id])
    return ReviewStatus(
        number,
        head_sha,
        settled.state,
        settled.reason,
        settled.next_step,
        settled_by=settled.role,
        started_at=settled.started_at,
        attempt=settled.attempt,
        max_attempts=settled.max_attempts,
        blockers=settled.blockers,
        warnings=settled.warnings,
        retry_at=settled.retry_at,
        failed_at=settled.failed_at,
        roles=tuple(roles.values()),
    )


def _role_status(
    row: StatusRow, result: _Result | None, blocked_by_running: bool, is_newest: bool
) -> RoleStatus:
    if row.state == "posted":
        assert result is not None
        return _posted_status(row, result)
    if row.state == "superseded" or (row.state == "queued" and not is_newest):
        return RoleStatus(
            row.role,
            "superseded",
            "A newer push replaced this commit.",
            "Follow the newest commit.",
        )
    attempt, limit = _attempts(row)
    status = RoleStatus(
        row.role,
        "queued",
        "The review is queued.",
        _NO_ACTION,
        started_at=_iso(row.started_at),
        attempt=attempt,
        max_attempts=limit,
    )
    if row.state == "running":
        if row.waiting_for_room:
            return replace(status, state="waiting", reason="Waiting for room on a review account.")
        return replace(status, state="reviewing", reason="The review is running.")
    if row.state == "skipped":
        return replace(
            status,
            state="skipped",
            reason=_skip_reason(row),
            # A retry that was skipped without a run keeps the time of the last failure.
            failed_at=_iso(row.output_failed_at or row.finished_at),
            next_step=_NO_ACTION
            if row.error_code == FINAL_REVIEW_POSTED_CODE
            else _RETRY_OR_REQUEST
            if row.error_code in RETRYABLE_SKIP_CODES
            else _PUSH_OR_REQUEST,
        )
    if blocked_by_running:
        return replace(
            status, state="waiting", reason="Waiting for the previous commit's review to finish."
        )
    if attempt > 1 or row.post_attempts:
        status = replace(status, state="retrying", reason=_retry_reason(row))
        if not row.output_failed_at:
            return status
        status = replace(status, next_step=_WAIT_OR_REQUEST)
        if row.output_retry_count == 1:
            return status  # The first retry runs at once.
        return replace(status, retry_at=_iso(row.retry_at), failed_at=_iso(row.output_failed_at))
    return status


def _posted_status(row: StatusRow, result: _Result) -> RoleStatus:
    attempt, limit = _attempts(row)
    status = RoleStatus(
        row.role,
        "passed",
        "The review passed.",
        _passed_next_step(result.warnings),
        started_at=_iso(row.started_at),
        attempt=attempt,
        max_attempts=limit,
        blockers=result.blockers,
        warnings=result.warnings,
    )
    # A Blocker holds the posted score at the ceiling or below, so a low score
    # with no known Blocker still cannot be shown as a pass.
    low_score = 0 < row.posted_confidence <= BLOCKER_CEILING and not result.cleared
    if result.blockers or low_score:
        reason = f"The review scored {row.posted_confidence}/5."
        if result.blockers:
            reason = (
                f"The review found {result.blockers} blocker{'s' if result.blockers != 1 else ''}."
            )
        return replace(
            status,
            state="blockers",
            reason=reason,
            next_step="Read the review on the pull request, fix what it found and push.",
        )
    if row.required_check_incomplete:
        return replace(
            status, state="skipped", reason=_INCOMPLETE_REASON, next_step=_PUSH_OR_REQUEST
        )
    if result.blockers is None:
        return replace(
            status,
            state="skipped",
            reason="A review was posted, but its result could not be confirmed.",
            next_step="Read the review on the pull request, or request a new one.",
        )
    return status


def _passed_next_step(warnings: int | None) -> str:
    if warnings is None:
        return "Read the review on the pull request. Its warning count is unknown."
    return "Read the warnings on the pull request." if warnings else _NO_ACTION


def _attempts(row: StatusRow) -> tuple[int, int | None]:
    """This attempt, and the attempt at which the review can first give up.

    Interruptions and model failures have separate limits, so a review that
    met both can run more often than either limit alone allows. Retries after an
    unreadable answer end by time, so they have no last attempt.
    """
    # The final interruption is counted when the review is skipped, not run.
    # A shutdown gives one back before its requeue counts one, so it can be -1.
    interruptions = max(0, min(row.interrupt_count, MAX_INTERRUPTIONS - 1))
    attempt = 1 + interruptions + row.seat_retry_count + row.output_retry_count
    if row.output_retry_count:
        return attempt, None
    left = min(
        MAX_INTERRUPTIONS - 1 - interruptions,
        max(0, len(SEAT_RETRY_DELAYS) - row.seat_retry_count),
    )
    return attempt, attempt + left


def _skip_reason(row: StatusRow) -> str:
    if row.check_incomplete_error:
        return _INCOMPLETE_REASON
    if reason := _SEAT_REASONS.get(row.seat_error):
        return reason
    return _SKIP_REASONS.get(row.error_code, "The review failed.")


def _retry_reason(row: StatusRow) -> str:
    if row.output_failed_at:
        # Built from stored values only, so the check is not rewritten as time passes.
        when = "now"
        if row.output_retry_count > 1:
            when = f"at {datetime.fromtimestamp(row.retry_at, UTC):%H:%M} UTC"
        return f"{_skip_reason(row)} The review will try again {when}."
    if row.check_incomplete_error:
        return _INCOMPLETE_REASON + " The review will try again."
    if reason := _SEAT_REASONS.get(row.seat_error):
        return reason + " The review will try again."
    if row.error_code == PROVIDER_ERROR_CODE:
        return "The review model was unavailable. The review will try again."
    if row.error_code == TRANSIENT_POST_CODE:
        return "GitHub did not respond. The review will try again."
    return "The review was interrupted and will start again."


def _iso(timestamp: float) -> str | None:
    if timestamp <= 0:
        return None
    return datetime.fromtimestamp(timestamp, UTC).isoformat(timespec="seconds")


def _results(
    store: AutoReviewStore, platform: str, owner: str, repo: str, posted: list[StatusRow]
) -> dict[str, _Result]:
    if not posted:
        return {}
    findings: dict[tuple[int, str, str, str], list[StatusFinding]] = {}
    # Required-decision rows carry no platform. Only GitHub reviews write them.
    if platform == "github":
        for f in store.status_findings(
            owner, repo, sorted({row.pr_number for row in posted}), platform=platform
        ):
            findings.setdefault((f.pr_number, f.head_sha, f.role, str(f.review_id)), []).append(f)

    results: dict[str, _Result] = {}
    unmatched: list[StatusRow] = []
    for row in posted:
        key = (row.pr_number, row.head_sha, row.role, row.posted_review_id)
        if recorded := findings.get(key):
            found = recorded[0].gate_blockers
            left = max(0, found - sum(1 for f in recorded if is_cleared(f)))
            results[row.id] = _Result(
                left, recorded[0].gate_warnings, cleared=found > 0 and left == 0
            )
        else:
            unmatched.append(row)
    if unmatched:
        events: dict[int, list[tuple[int, int, int, int, float]]] = {}
        for event in _events(platform, owner, repo, sorted({row.pr_number for row in unmatched})):
            events.setdefault(event[0], []).append(event)
        for row in unmatched:
            results[row.id] = _event_result(row, events.get(row.pr_number, ()))
    return results


def _events(
    platform: str, owner: str, repo: str, numbers: list[int]
) -> list[tuple[int, int, int, int, float]]:
    from mira.index.store import IndexStore

    index = IndexStore.open(owner, repo, platform=platform, create=False)
    if index is None:
        return []
    with closing(index):
        return index.review_counts(numbers)


def _event_result(row: StatusRow, events: Iterable[tuple[int, int, int, int, float]]) -> _Result:
    """``events`` are the review events of the row's own pull request."""
    counts = {
        (blockers, warnings)
        for _, blockers, warnings, duration_ms, created_at in events
        if row.started_at > 0
        and 0 <= created_at - row.finished_at <= _EVENT_DELAY_SECONDS
        and abs(created_at - duration_ms / 1000 - row.started_at) <= _EVENT_START_TOLERANCE
    }
    if len(counts) == 1:
        return _Result(*counts.pop())
    # A score above the ceiling is only ever posted without a Blocker.
    return _Result(0 if row.posted_confidence > BLOCKER_CEILING else None, None)
