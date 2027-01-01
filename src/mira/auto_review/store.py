"""Durable secondary-review rows, kept apart from the public review-API tables.

``auto_review_requests`` is unique on ``(platform, owner, repo, pr_number,
head_sha, role)``. A second delivery of the same head and role updates nothing.
Explicit reruns move finished rows into ``auto_review_history`` by request ID.
``auto_review_work`` holds the seat body, including ``conversation_id`` and
``close``, so the public ``review_api_work`` schema stays unchanged.

States: ``queued``, ``running``, ``superseded``, ``posted``, ``skipped``.
A newer head can start while an older head of the same pull request and role
is running. After GitHub confirms the replacement, it supersedes obsolete
runs. Explicit requests and reviews with a pending GitHub write are protected.
A posted head is left on the commit it reviewed. A running head whose lease
lapses goes back to ``queued``. A post interrupted during shutdown waits for
lease expiry before checking GitHub for the outcome. After three interruptions
the head is skipped, so a head that keeps stopping the service is not retried forever.
An orderly shutdown is not one of the three. A gate review whose answer could not
be read is queued again on ``OUTPUT_RETRY_DELAYS`` for ``OUTPUT_RETRY_WINDOW_SECONDS``.
``auto_review_runners`` lists the live executors, so one that a newer release has replaced claims nothing new.
A waiting automatic review is skipped when every posted review of its head is 5/5.
"""

from __future__ import annotations

import json
import logging
import time
import uuid
from collections.abc import Collection, Iterator
from contextlib import closing, contextmanager
from dataclasses import astuple, dataclass
from typing import TYPE_CHECKING, Any, Literal, NamedTuple

from mira.auto_review import queue_metrics
from mira.auto_review.diagnostics import validated_failure_reason
from mira.auto_review.queue_metrics import QueueSnapshot
from mira.auto_review.reviewer_routing import prompt_models, router_line_cut
from mira.dashboard.db import AppDatabase
from mira.db.write_log import write_transaction
from mira.tracing import datadog
from mira.tracing.review_usage import ReviewUsage

if TYPE_CHECKING:
    from mira.registry.worker_pool import ReviewPool

logger = logging.getLogger(__name__)

ReviewPRKey = tuple[str, str, str, int]
ReviewStatus = Literal["Completed", "Waiting", "In-Flight"]

# Each review contributes one sample: the sum of the gaps before its attempts.
_WAIT_SECONDS = (
    "CASE WHEN state IN ('running', 'posted') AND started_at > 0 THEN "
    "(SELECT SUM(CASE WHEN a.started_at >= a.requested_at THEN a.started_at - a.requested_at ELSE 0 END) "
    "FROM auto_review_attempts a WHERE a.request_id = history.id) END"
)


@dataclass(frozen=True)
class QueueActivity:
    status: ReviewStatus
    last_queued_at: float
    wait_rounds: int
    avg_wait_ms: float | None


class StatusRow(NamedTuple):
    """The part of one review round that its status depends on.

    ``status_rows`` builds its SELECT from these names in this order, for current
    and archived rounds, so a new stored column needs no change there.
    """

    id: str
    pr_number: int
    head_sha: str
    role: str
    state: str
    created_at: float
    started_at: float
    finished_at: float
    interrupt_count: int
    seat_retry_count: int
    post_attempts: int
    error_code: str
    posted_review_id: str
    posted_confidence: int
    required_check_incomplete: int
    output_retry_count: int
    output_failed_at: float
    retry_at: float
    check_incomplete_error: int
    seat_error: str
    waiting_for_room: int
    archived: int


class StatusFinding(NamedTuple):
    """One required-decision finding, without its text."""

    pr_number: int
    head_sha: str
    role: str
    review_id: int
    gate_blockers: int
    gate_warnings: int
    status: str
    comment_synced: int


class ReviewedCommit(NamedTuple):
    """One commit with review rounds, in every pull request that holds it."""

    owner: str
    repo: str
    head_sha: str
    pr_numbers: tuple[int, ...]
    installation_id: int
    # A round is queued or running.
    live: bool
    active_at: float


class StoredCheck(NamedTuple):
    """What the GitHub check of one commit last showed."""

    check_run_id: int
    # Both are empty from the start of a write until GitHub confirms it.
    posted_state: str
    posted_digest: str
    attempts: int
    retry_at: float


# Standalone decision judgments have no pull request or kept conversation.
_WORK_ACTIVE = (
    "(request_id = '' OR EXISTS (SELECT 1 FROM auto_review_requests r "
    "WHERE r.id = auto_review_work.request_id AND r.state = 'running')) "
)
# Cleanup survives completion. A queued retry may still need the conversation,
# so _close_lost_calls expires its closes before the new run starts.
_WORK_CLAIMABLE = (
    "(auto_review_work.close = 1 AND NOT EXISTS (SELECT 1 FROM auto_review_requests r "
    "WHERE r.id = auto_review_work.request_id AND r.state = 'queued') OR "
    + _WORK_ACTIVE.replace("(request_id", "(auto_review_work.request_id")
    + ") "
)
# A restart puts a review back in the queue while a worker still answers its call.
# The next run of the same request reads that answer.
_WORK_ANSWERABLE = (
    "(close = 1 OR "
    + _WORK_ACTIVE.replace("r.state = 'running'", "r.state IN ('running', 'queued')")
    + ") "
)

# One lapsed lease is one interruption, and the third skips the head. An orderly
# shutdown gives its interruption back; see ``forgive_shutdown``.
MAX_INTERRUPTIONS = 3
# An executor not seen for this long no longer holds older ones back.
RUNNER_LIVE_SECONDS = 60.0
_RUNNER_KEPT_SECONDS = 24 * 3600.0
INTERRUPT_CAP_CODE = "interrupted_retry_cap"
INTERRUPT_CAP_MESSAGE = (
    f"skipped after {MAX_INTERRUPTIONS} interrupted attempts; this head is not retried again"
)

# A transient GitHub write failure that outlasted the posting retry window.
POST_TRANSIENT_FAILED_CODE = "post_transient_failed"
# GitHub rejected a current-head review with its inline comments and again
# with them moved into the review body.
UNANCHORED_POST_FAILED_CODE = "post_unanchored_failed"
# The review stopped on a model provider outage, exhaustion or timeout.
PROVIDER_ERROR_CODE = "provider_error"
REVIEW_OUTPUT_INVALID_CODE = "review_output_invalid"
# A gate review whose answer could not be read runs again at once, then after these
# waits. The last one repeats until the window since the first failure ends.
OUTPUT_RETRY_DELAYS = (0.0, 120.0, 600.0, 3600.0)
OUTPUT_RETRY_WINDOW_SECONDS = 24 * 3600.0
SEAT_RETRY_EXHAUSTED_CODE = "seat_retry_exhausted"
SEAT_RETRY_DELAYS = (30.0, 60.0)
# The pull request closed before a retry. Reopening it queues the head again.
PULL_CLOSED_CODE = "pull_closed"
# The head earned a 5/5 while this review waited. Not retryable: the head is final.
FINAL_REVIEW_POSTED_CODE = "final_review_posted"
FINAL_REVIEW_POSTED_MESSAGE = "every posted review of this head is 5/5"
NEWER_HEAD_CODE = "newer_head"


def _restored_head_key(platform: str, owner: str, repo: str, number: int, role: str) -> str:
    return f"auto_review:restored_head:{platform}:{owner}/{repo}#{number}:{role}"


# Skip codes a later pull request event may retry. Each one is an outage, a
# timeout or a race that can clear by itself, so a fresh request can succeed.
# Every other code, such as ``write_blocked``, ``diff_unavailable``,
# ``post_failed`` (a GitHub 4xx), ``review_failed``, ``internal_error`` or
# ``interrupted_retry_cap``, would fail the same way again, so its head stays
# skipped until a push brings a new head.
RETRYABLE_SKIP_CODES = frozenset(
    {
        POST_TRANSIENT_FAILED_CODE,
        UNANCHORED_POST_FAILED_CODE,
        # Posting or head adoption lost a race with a push within its budget.
        "post_retry_exhausted",
        # A GitHub read failed with a 5xx, rate limit or connection error.
        "github_unavailable",
        PROVIDER_ERROR_CODE,
        REVIEW_OUTPUT_INVALID_CODE,
        PULL_CLOSED_CODE,
        # The review ran past its deadline, usually a slow provider.
        "deadline_exceeded",
        # An operator paused automatic reviews; the head can run once resumed.
        "paused",
        "repository_disabled",
    }
)

_HEAD_ROLE_KEY = "platform, owner, repo, pr_number, head_sha, role"
_REQUEST_SCHEMA = """
    id TEXT PRIMARY KEY,
    platform TEXT NOT NULL,
    owner TEXT NOT NULL,
    repo TEXT NOT NULL,
    pr_number INTEGER NOT NULL,
    head_sha TEXT NOT NULL,
    base_sha TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    installation_id INTEGER NOT NULL DEFAULT 0,
    state TEXT NOT NULL,
    posted_review_id TEXT NOT NULL DEFAULT '',
    error_code TEXT NOT NULL DEFAULT '',
    error_message TEXT NOT NULL DEFAULT '',
    lease_owner TEXT NOT NULL DEFAULT '',
    lease_expires_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    created_at DOUBLE PRECISION NOT NULL,
    updated_at DOUBLE PRECISION NOT NULL,
    started_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    finished_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    interrupt_count INTEGER NOT NULL DEFAULT 0,
    role TEXT NOT NULL DEFAULT 'opinion',
    skill TEXT NOT NULL DEFAULT '',
    reviewer_routing_json TEXT NOT NULL DEFAULT '',
    post_attempts INTEGER NOT NULL DEFAULT 0,
    post_retry_since DOUBLE PRECISION NOT NULL DEFAULT 0,
    retry_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    retry_result_json TEXT NOT NULL DEFAULT '',
    posted_confidence INTEGER NOT NULL DEFAULT 0,
    seat_retry_count INTEGER NOT NULL DEFAULT 0,
    verify_pending_post INTEGER NOT NULL DEFAULT 0,
    required_check_incomplete INTEGER NOT NULL DEFAULT 0,
    run_id TEXT NOT NULL DEFAULT '',
    output_retry_count INTEGER NOT NULL DEFAULT 0,
    output_retry_since DOUBLE PRECISION NOT NULL DEFAULT 0,
    output_failed_at DOUBLE PRECISION NOT NULL DEFAULT 0
"""

_DISPOSITION_KEY = "platform, owner, repo, pr_number, head_sha, role, finding_key"
_DISPOSITION_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS auto_review_dispositions (
    id TEXT PRIMARY KEY,
    platform TEXT NOT NULL DEFAULT 'github',
    owner TEXT NOT NULL,
    repo TEXT NOT NULL,
    pr_number INTEGER NOT NULL,
    head_sha TEXT NOT NULL,
    base_sha TEXT NOT NULL DEFAULT '',
    role TEXT NOT NULL,
    finding_key TEXT NOT NULL,
    comment_id BIGINT NOT NULL DEFAULT 0,
    review_id BIGINT NOT NULL DEFAULT 0,
    installation_id BIGINT NOT NULL DEFAULT 0,
    status TEXT NOT NULL,
    earlier_decision_id TEXT NOT NULL DEFAULT '',
    decision_id TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT '',
    body TEXT NOT NULL DEFAULT '',
    finding_json TEXT NOT NULL DEFAULT '',
    gate_blockers INTEGER NOT NULL DEFAULT 0,
    gate_warnings INTEGER NOT NULL DEFAULT 0,
    comment_synced INTEGER NOT NULL DEFAULT 0,
    status_synced INTEGER NOT NULL DEFAULT 0,
    publish_attempts INTEGER NOT NULL DEFAULT 0,
    publish_retry_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    created_at DOUBLE PRECISION NOT NULL,
    updated_at DOUBLE PRECISION NOT NULL,
    UNIQUE ({_DISPOSITION_KEY})
)
"""

SCHEMA = f"""
CREATE TABLE IF NOT EXISTS review_deliveries (
    delivery_key TEXT PRIMARY KEY,
    request_id TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS review_deliveries_request_idx ON review_deliveries (request_id);
CREATE TABLE IF NOT EXISTS auto_review_requests (
{_REQUEST_SCHEMA},
    UNIQUE ({_HEAD_ROLE_KEY})
);
CREATE TABLE IF NOT EXISTS auto_review_history (
{_REQUEST_SCHEMA}
);
CREATE INDEX IF NOT EXISTS auto_review_history_head_idx
    ON auto_review_history (platform, owner, repo, pr_number, head_sha, role);
CREATE INDEX IF NOT EXISTS auto_review_history_started_idx
    ON auto_review_history (started_at);
CREATE INDEX IF NOT EXISTS auto_review_requests_state_idx
    ON auto_review_requests (state, created_at);
CREATE TABLE IF NOT EXISTS auto_review_attempts (
    run_id TEXT PRIMARY KEY,
    request_id TEXT NOT NULL,
    requested_at DOUBLE PRECISION NOT NULL,
    started_at DOUBLE PRECISION NOT NULL,
    ended_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    end_reason TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS auto_review_attempts_request_idx
    ON auto_review_attempts (request_id, started_at);
CREATE TABLE IF NOT EXISTS auto_review_work (
    id TEXT PRIMARY KEY,
    request_id TEXT NOT NULL,
    state TEXT NOT NULL,
    prompt TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    timeout_seconds INTEGER NOT NULL,
    conversation_id TEXT NOT NULL DEFAULT '',
    close INTEGER NOT NULL DEFAULT 0,
    priority TEXT NOT NULL DEFAULT 'review',
    created_at DOUBLE PRECISION NOT NULL,
    deadline_at DOUBLE PRECISION NOT NULL,
    text TEXT NOT NULL DEFAULT '',
    actual_model TEXT NOT NULL DEFAULT '',
    error_code TEXT NOT NULL DEFAULT '',
    conversation_json TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS auto_review_work_request_idx
    ON auto_review_work (request_id, state);
CREATE TABLE IF NOT EXISTS auto_review_workers (
    id TEXT PRIMARY KEY,
    seen_at DOUBLE PRECISION NOT NULL
);
CREATE TABLE IF NOT EXISTS auto_review_runners (
    id TEXT PRIMARY KEY,
    release_name TEXT NOT NULL,
    started_at DOUBLE PRECISION NOT NULL,
    seen_at DOUBLE PRECISION NOT NULL
);
CREATE TABLE IF NOT EXISTS auto_review_seat_owners (
    request_id TEXT PRIMARY KEY,
    worker TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS auto_review_authors (
    request_id TEXT PRIMARY KEY,
    author TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS auto_review_usage (
    request_id TEXT PRIMARY KEY,
    usage_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS auto_review_handbacks (
    request_id TEXT NOT NULL,
    workstation TEXT NOT NULL,
    handed_back_at DOUBLE PRECISION NOT NULL,
    UNIQUE (request_id, workstation)
);
{_DISPOSITION_SCHEMA};
CREATE INDEX IF NOT EXISTS auto_review_dispositions_comment_idx
    ON auto_review_dispositions (owner, repo, pr_number, comment_id);
CREATE TABLE IF NOT EXISTS auto_review_publication_locks (
    lock_key TEXT PRIMARY KEY,
    holder TEXT NOT NULL,
    expires_at DOUBLE PRECISION NOT NULL
);
CREATE TABLE IF NOT EXISTS auto_review_checks (
    owner TEXT NOT NULL,
    repo TEXT NOT NULL,
    head_sha TEXT NOT NULL,
    check_run_id BIGINT NOT NULL DEFAULT 0,
    posted_state TEXT NOT NULL DEFAULT '',
    posted_digest TEXT NOT NULL DEFAULT '',
    attempts INTEGER NOT NULL DEFAULT 0,
    retry_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    updated_at DOUBLE PRECISION NOT NULL,
    UNIQUE (owner, repo, head_sha)
);
"""

# A seat worker's claim on one call. Each poll renews the claims of the calls
# that worker still runs, so a worker that stops polling loses them.
WORK_LEASE_SECONDS = 30.0
# A standalone answer that arrived after its caller left is kept this long past
# its deadline: longer than the conflict recheck's one-hour backoff plus its
# 5-minute interval, so the retry can reuse it. A live caller reads its answer
# within one poll, so an answer still here ``LATE_ANSWER_GRACE_SECONDS`` after
# its deadline has no caller left.
LATE_ANSWER_KEEP_SECONDS = 7200.0
LATE_ANSWER_GRACE_SECONDS = 10.0
# Polls that name no worker share this identity.
LEGACY_WORKER = "legacy"
_CLAIM_ATTEMPTS = 8
# The work id of the last import sent, until a review call follows it. Kept in the
# database, because any service instance can answer the next poll.
IMPORT_TURN_SETTING = "auto_review_import_turn"
# A handed-back call gets its full time again this many times. After that it
# keeps the deadline it has, so returning a call cannot keep it open for ever.
MAX_FULL_HAND_BACKS = 10
_HAND_BACKS_KEPT_SECONDS = 24 * 3600.0
# How many ids one statement names. Every database allows more.
_IDS_PER_STATEMENT = 500
# How a workstation that uses its own token is named among the workers.
_WORKSTATION_WORKER = "workstation/"
# A kept conversation's turn that reached a workstation without that conversation.
LOST_CONTEXT_CODE = "lost_context"
# The start of a prompt, which holds the router line with the model choices.
_PROMPT_HEAD = 1000
# The ``auto_review_publication_locks`` row that names this minute's log writer.
_QUEUE_MINUTE_KEY = "review-queue-minute"
# The relay refuses a larger request body, so a larger call can never run.
MAX_SEAT_BODY_BYTES = 8 * 1024 * 1024
PROMPT_TOO_LARGE_CODE = "prompt_too_large"


def encoded_bytes(value: Any) -> int:
    """Size of ``value`` in the encoding the poll reply and the relay request use."""
    encoded = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return len(encoded.encode("utf-8", "surrogatepass"))


_REQUEST_COLUMNS = (
    "id, platform, owner, repo, pr_number, head_sha, base_sha, title, installation_id, "
    "state, posted_review_id, error_code, error_message, lease_owner, lease_expires_at, "
    "created_at, updated_at, started_at, finished_at, interrupt_count, role, skill, reviewer_routing_json, "
    "post_attempts, post_retry_since, retry_at, retry_result_json, posted_confidence, "
    "seat_retry_count, verify_pending_post, required_check_incomplete, run_id, "
    "output_retry_count, output_retry_since, output_failed_at"
)
# Queue mutations address the current table. Reads that include earlier rounds use both.
_REQUEST_HISTORY = (
    f"(SELECT {_REQUEST_COLUMNS} FROM auto_review_requests "
    f"UNION ALL SELECT {_REQUEST_COLUMNS} FROM auto_review_history)"
)

_WORK_COLUMNS = (
    "id, request_id, state, prompt, model, timeout_seconds, conversation_id, close, "
    "priority, created_at, deadline_at, text, actual_model, error_code, conversation_json, "
    "failure_reason, model_resolution_json, claim_id, room_wait_until, usage_json, stage"
)
# Give the gate a head start when calls contend. An older opinion still
# moves ahead of newer gates once the difference reaches this window.
_GATE_HEAD_START_SECONDS = 120
_WORK_QUEUE_ORDER = (
    "ORDER BY auto_review_work.created_at - CASE WHEN auto_review_work.close = 0 AND "
    "auto_review_work.request_id <> '' AND EXISTS (SELECT 1 FROM auto_review_requests g "
    "WHERE g.id = auto_review_work.request_id AND g.role = 'gate') "
    f"THEN {_GATE_HEAD_START_SECONDS} ELSE 0 END, auto_review_work.created_at, "
    "auto_review_work.id"
)


def _released_claim() -> str:
    """The claim id of a released call. A poll that read the call before then
    finds another id, so its claim fails."""
    return "ar_" + uuid.uuid4().hex


ACTIVE_POST_STATES = ("queued", "running")
# A posted review of an unchanged head with this confidence is final.
FINAL_CONFIDENCE = 5


@dataclass
class AutoReviewRequest:
    id: str
    platform: str
    owner: str
    repo: str
    pr_number: int
    head_sha: str
    base_sha: str
    title: str
    installation_id: int
    state: str
    posted_review_id: str
    error_code: str
    error_message: str
    lease_owner: str
    lease_expires_at: float
    created_at: float
    updated_at: float
    started_at: float
    finished_at: float
    interrupt_count: int
    role: str
    skill: str
    reviewer_routing_json: str = ""
    # ``retry_at`` delays queued work. A posting reservation stores the finished
    # review in ``retry_result_json`` so recovery can reuse it.
    post_attempts: int = 0
    post_retry_since: float = 0.0
    retry_at: float = 0.0
    retry_result_json: str = ""
    # The "Confidence: N/5" the posted review body shows; 0 when it shows none.
    posted_confidence: int = 0
    seat_retry_count: int = 0
    verify_pending_post: int = 0
    required_check_incomplete: int = 0
    # Names the newest run. A new claim changes it, and a requeue keeps it, so a run
    # that lost the review stays distinct from the next one while the review waits.
    run_id: str = ""
    # Retries after an answer that could not be read, and when the first one failed.
    output_retry_count: int = 0
    output_retry_since: float = 0.0
    # When the last run failed, while the head waits for such a retry. Otherwise 0.
    output_failed_at: float = 0.0


_DISPOSITION_COLUMNS = (
    "id, platform, owner, repo, pr_number, head_sha, base_sha, role, finding_key, comment_id, "
    "review_id, installation_id, status, earlier_decision_id, decision_id, reason, body, "
    "finding_json, gate_blockers, gate_warnings, comment_synced, status_synced, "
    "publish_attempts, publish_retry_at, created_at, updated_at"
)


@dataclass
class Disposition:
    """One required-decision finding on one reviewed head.

    ``status`` is ``open``, ``needs_owner`` or ``resolved_by_decision``.
    ``finding_key`` is the finding id. ``review_id`` is the review that posted
    it (0 for a review-API job, which posts nothing). ``comment_id`` is its
    inline comment, or 0 when it sits in that review's body. ``body`` is its text as posted, so a
    resolution edits only its badge. ``gate_blockers`` and ``gate_warnings``
    are the posted review's counts, so the gate status can be recomputed from
    the findings left. ``comment_synced`` and ``status_synced`` say which
    steps of publishing a resolution are done; ``publish_retry_at`` is when
    the sweep tries the rest again.
    """

    id: str
    platform: str
    owner: str
    repo: str
    pr_number: int
    head_sha: str
    base_sha: str
    role: str
    finding_key: str
    comment_id: int
    review_id: int
    installation_id: int
    status: str
    earlier_decision_id: str
    decision_id: str
    reason: str
    body: str
    finding_json: str
    gate_blockers: int
    gate_warnings: int
    comment_synced: int
    status_synced: int
    publish_attempts: int
    publish_retry_at: float
    created_at: float
    updated_at: float


@dataclass
class AutoReviewWork:
    id: str
    request_id: str
    state: str
    prompt: str
    model: str
    timeout_seconds: int
    conversation_id: str
    close: int
    priority: str
    created_at: float
    deadline_at: float
    text: str
    actual_model: str
    error_code: str
    conversation_json: str
    failure_reason: str
    model_resolution_json: str
    # The current claim. Each claim of the call gets a new one.
    claim_id: str = ""
    # Until when the call waits only for a workstation's accounts to have room.
    room_wait_until: float = 0
    # The token counts the model reported, or "".
    usage_json: str = ""
    stage: str = ""

    @property
    def is_close(self) -> bool:
        return bool(self.close)

    def seat_body(self) -> dict[str, Any]:
        """The relay request this row is waiting on."""
        if self.is_close:
            return {"conversation_id": self.conversation_id, "close": True}
        body: dict[str, Any] = {
            "prompt": self.prompt,
            "model": self.model,
            "priority": self.priority or "review",
            "timeout_seconds": self.timeout_seconds,
        }
        if self.conversation_id:
            body["conversation_id"] = self.conversation_id
        return body

    def oversized(self) -> bool:
        """True when the relay would refuse this body. Logs the refusal."""
        size = encoded_bytes(self.seat_body())
        if size <= MAX_SEAT_BODY_BYTES:
            return False
        logger.warning(
            "auto review seat call refused request=%s work=%s bytes=%d limit=%d",
            self.request_id,
            self.id,
            size,
            MAX_SEAT_BODY_BYTES,
        )
        return True

    def conversation(self) -> dict[str, Any] | None:
        if not self.conversation_json:
            return None
        try:
            data = json.loads(self.conversation_json)
        except json.JSONDecodeError:
            return None
        return data if isinstance(data, dict) else None


class _PgCursor:
    """Translate ``?`` placeholders for psycopg."""

    def __init__(self, cur: Any) -> None:
        self._cur = cur

    def execute(self, sql: str, params: tuple = ()) -> None:
        self._cur.execute(sql.replace("?", "%s"), params)

    def fetchone(self) -> Any:
        return self._cur.fetchone()

    def fetchall(self) -> Any:
        return self._cur.fetchall()

    @property
    def rowcount(self) -> int:
        return int(self._cur.rowcount)


def _new_run_id() -> str:
    return "run_" + uuid.uuid4().hex


class AutoReviewStore:
    def __init__(self, db: AppDatabase) -> None:
        self._db = db
        with self._cursor() as cur:
            # sqlite3 does not start transactions for DDL. Keep rename, copy
            # and index recreation atomic, including across process restarts.
            if db._backend == "sqlite" and not cur.connection.in_transaction:
                cur.execute("BEGIN IMMEDIATE")
            for statement in SCHEMA.split(";"):
                if statement.strip():
                    cur.execute(statement)
            self._ensure_interrupt_count(cur)
            self._ensure_role(cur)
            self._ensure_skill(cur)
            self._ensure_reviewer_routing(cur)
            self._ensure_retry_columns(cur)
            self._ensure_head_role_unique(cur)
            self._ensure_disposition_scope(cur)
            # A legacy SQLite table rebuild drops its old indexes.
            cur.execute(
                "CREATE INDEX IF NOT EXISTS auto_review_requests_started_at_idx "
                "ON auto_review_requests (started_at)"
            )
            self._ensure_work_columns(cur)
            self._ensure_worker_columns(cur)

    def _ensure_disposition_scope(self, cur: Any) -> None:
        """Migrate the prior GitHub-only disposition key without dropping findings."""
        if self._db._backend == "sqlite":
            cur.execute("PRAGMA table_info(auto_review_dispositions)")
            if any(row[1] == "platform" for row in cur.fetchall()):
                return
            cur.execute(
                "ALTER TABLE auto_review_dispositions RENAME TO auto_review_dispositions_old"
            )
            cur.execute(_DISPOSITION_SCHEMA)
            legacy = _DISPOSITION_COLUMNS.replace("platform, ", "", 1)
            cur.execute(
                f"INSERT INTO auto_review_dispositions ({legacy}) "  # noqa: S608
                f"SELECT {legacy} FROM auto_review_dispositions_old"
            )
            cur.execute("DROP TABLE auto_review_dispositions_old")
            cur.execute(
                "CREATE INDEX auto_review_dispositions_comment_idx "
                "ON auto_review_dispositions (owner, repo, pr_number, comment_id)"
            )
        elif self._db._backend == "mysql":
            if (
                "platform"
                not in (self._mysql_disposition_columns(cur).get("mira_uk_1") or "").lower()
            ):
                self._ensure_mysql_disposition_scope()
        else:
            cur.execute(self._POSTGRES_DISPOSITION_KEY_QUERY, self._POSTGRES_LEGACY_DISPOSITION_KEY)
            if cur.fetchone() is not None:
                self._ensure_postgres_disposition_scope()

    _POSTGRES_DISPOSITION_KEY_QUERY = (
        "SELECT conname FROM pg_constraint WHERE conrelid = "
        "'auto_review_dispositions'::regclass AND contype = 'u' "
        "AND pg_get_constraintdef(oid) = ?"
    )
    _POSTGRES_LEGACY_DISPOSITION_KEY = (f"UNIQUE ({_DISPOSITION_KEY.removeprefix('platform, ')})",)

    def _ensure_postgres_disposition_scope(self) -> None:
        from psycopg import sql

        from mira.db.postgres import connect

        with closing(connect(self._db._url)) as conn, write_transaction(conn), conn.cursor() as cur:
            cur.execute("LOCK TABLE auto_review_dispositions IN ACCESS EXCLUSIVE MODE")
            cur.execute(
                self._POSTGRES_DISPOSITION_KEY_QUERY.replace("?", "%s"),
                self._POSTGRES_LEGACY_DISPOSITION_KEY,
            )
            old = cur.fetchone()
            if old is not None:
                cur.execute(
                    sql.SQL(
                        "ALTER TABLE auto_review_dispositions ADD COLUMN IF NOT EXISTS "
                        "platform TEXT NOT NULL DEFAULT 'github', DROP CONSTRAINT {}, ADD UNIQUE ("
                        + _DISPOSITION_KEY
                        + ")"
                    ).format(sql.Identifier(old[0]))
                )

    @staticmethod
    def _mysql_disposition_columns(cur: Any) -> dict[str, str | None]:
        cur.execute(
            "SELECT column_name, generation_expression FROM information_schema.columns "
            "WHERE table_schema = DATABASE() AND table_name = 'auto_review_dispositions' "
            "AND column_name IN ('platform', 'mira_uk_1')"
        )
        return dict(cur.fetchall())

    def _ensure_mysql_disposition_scope(self) -> None:
        from mira.db import mysql

        with (
            closing(mysql.connect(self._db._url)) as conn,
            write_transaction(conn),
            conn.cursor() as cur,
        ):
            cur.lock_for_transaction("auto_review_dispositions:platform")
            columns = self._mysql_disposition_columns(cur)
            if "platform" not in columns:
                cur.execute(
                    "ALTER TABLE auto_review_dispositions ADD COLUMN "
                    "platform TEXT NOT NULL DEFAULT 'github'"
                )
            if "platform" not in (columns.get("mira_uk_1") or "").lower():
                with conn.raw.cursor() as native:
                    native.execute(
                        "ALTER TABLE auto_review_dispositions MODIFY mira_uk_1 BINARY(32) AS "
                        "(UNHEX(SHA2(JSON_ARRAY(platform, owner, repo, pr_number, head_sha, "
                        "role, finding_key), 256))) STORED NOT NULL INVISIBLE AFTER platform"
                    )

    def repository_allows(self, request: AutoReviewRequest) -> bool:
        from mira.core.repository_control import RepositoryKey, repository_work_allowed

        return repository_work_allowed(
            RepositoryKey(request.platform, request.owner, request.repo),
            started_at=request.created_at,
            controls=self._db,
        )

    @contextmanager
    def _cursor(self) -> Iterator[Any]:
        if self._db._backend == "sqlite":
            conn = self._db._sqlite_conn
            assert conn is not None
            # The worker API and judge use separate stores on one connection.
            with self._db._sqlite_lock:
                cur = conn.cursor()
                try:
                    yield cur
                    conn.commit()
                except BaseException:
                    conn.rollback()
                    raise
                finally:
                    cur.close()
            return
        try:
            with self._db._pg_cursor() as raw:
                yield _PgCursor(raw)
        except BaseException:
            with self._db._pg_lock:
                if self._db._pg_conn is not None:
                    self._db._pg_conn.rollback()
            raise
        self._db._pg_commit()

    def _one(self, sql: str, params: tuple = ()) -> AutoReviewRequest | None:
        with self._cursor() as cur:
            cur.execute(sql, params)
            row = cur.fetchone()
        return AutoReviewRequest(*row) if row else None

    def get(self, request_id: str) -> AutoReviewRequest | None:
        return self._one(
            f"SELECT {_REQUEST_COLUMNS} FROM {_REQUEST_HISTORY} AS history WHERE id = ?",
            (request_id,),
        )

    def get_by_head(
        self,
        owner: str,
        repo: str,
        pr_number: int,
        head_sha: str,
        platform: str = "github",
        role: str | None = None,
    ) -> AutoReviewRequest | None:
        sql = (
            f"SELECT {_REQUEST_COLUMNS} FROM auto_review_requests WHERE platform = ? "  # noqa: S608
            "AND owner = ? AND repo = ? AND pr_number = ? AND head_sha = ?"
        )
        params: tuple[Any, ...] = (platform, owner, repo, pr_number, head_sha)
        if role is not None:
            sql += " AND role = ?"
            params = (*params, role)
        return self._one(sql + " ORDER BY role, id LIMIT 1", params)

    def list_for_head(
        self, owner: str, repo: str, pr_number: int, head_sha: str, platform: str = "github"
    ) -> list[AutoReviewRequest]:
        with self._cursor() as cur:
            cur.execute(
                f"SELECT {_REQUEST_COLUMNS} FROM {_REQUEST_HISTORY} AS history WHERE platform = ? "  # noqa: S608
                "AND owner = ? AND repo = ? AND pr_number = ? AND head_sha = ? "
                "ORDER BY role, id",
                (platform, owner, repo, pr_number, head_sha),
            )
            rows = cur.fetchall()
        return [AutoReviewRequest(*row) for row in rows]

    def heads_on_record(
        self, owner: str, repo: str, pr_numbers: list[int]
    ) -> dict[int, frozenset[str]]:
        """Every commit of each GitHub pull request that ever had a review request."""
        found: dict[int, set[str]] = {number: set() for number in pr_numbers}
        with self._cursor() as cur:
            for offset in range(0, len(pr_numbers), _IDS_PER_STATEMENT):
                chunk = pr_numbers[offset : offset + _IDS_PER_STATEMENT]
                here = (
                    "WHERE platform = 'github' AND owner = ? AND repo = ? "
                    f"AND pr_number IN ({', '.join('?' for _ in chunk)})"
                )
                cur.execute(
                    f"SELECT pr_number, head_sha FROM auto_review_requests {here} "  # noqa: S608
                    f"UNION SELECT pr_number, head_sha FROM auto_review_history {here}",
                    (owner, repo, *chunk, owner, repo, *chunk),
                )
                for number, head_sha in cur.fetchall():
                    found[int(number)].add(str(head_sha))
        return {number: frozenset(heads) for number, heads in found.items()}

    def posted_reviews(self, req: AutoReviewRequest) -> list[tuple[str, str]]:
        with self._cursor() as cur:
            cur.execute(
                f"SELECT posted_review_id, reviewer_routing_json FROM {_REQUEST_HISTORY} AS history "
                "WHERE platform = ? AND owner = ? AND repo = ? AND pr_number = ? "
                "AND state = 'posted' AND posted_review_id NOT IN ('', 'pending', '0') "
                "ORDER BY finished_at DESC, id DESC",
                (req.platform, req.owner, req.repo, req.pr_number),
            )
            return [(str(review_id), str(routing)) for review_id, routing in cur.fetchall()]

    def final_review(
        self, platform: str, owner: str, repo: str, pr_number: int, head_sha: str
    ) -> AutoReviewRequest | None:
        """A posted review of this head, any role, whose body shows Confidence: 5/5."""
        return self._one(
            f"SELECT {_REQUEST_COLUMNS} FROM {_REQUEST_HISTORY} AS history WHERE platform = ? "  # noqa: S608
            "AND owner = ? AND repo = ? AND pr_number = ? AND head_sha = ? "
            "AND state = 'posted' AND posted_confidence = ? ORDER BY finished_at, id LIMIT 1",
            (platform, owner, repo, pr_number, head_sha, FINAL_CONFIDENCE),
        )

    def latest_posted_head(
        self,
        platform: str,
        owner: str,
        repo: str,
        pr_number: int,
        *,
        exclude_sha: str | None = None,
    ) -> str | None:
        """Newest posted head other than ``exclude_sha``, or none.

        A posted role of the head under review is not an earlier head.
        """
        sql = (
            f"SELECT head_sha FROM {_REQUEST_HISTORY} AS history "  # noqa: S608
            "WHERE platform = ? AND owner = ? AND repo = ? AND pr_number = ? "
            "AND state = 'posted'"
        )
        params: list[Any] = [platform, owner, repo, pr_number]
        if exclude_sha:
            sql += " AND head_sha != ?"
            params.append(exclude_sha)
        sql += " ORDER BY finished_at DESC, id DESC LIMIT 1"
        with self._cursor() as cur:
            cur.execute(sql, tuple(params))
            row = cur.fetchone()
        return str(row[0]) if row else None

    def posted_repositories(self) -> list[tuple[str, str, str]]:
        """``(platform, owner, repo)`` of every repository with a posted review."""
        with self._cursor() as cur:
            cur.execute(
                f"SELECT DISTINCT platform, owner, repo FROM {_REQUEST_HISTORY} AS history "
                "WHERE state = 'posted' ORDER BY platform, owner, repo"
            )
            return [(str(r[0]), str(r[1]), str(r[2])) for r in cur.fetchall()]

    def active_rounds(self) -> list[tuple[ReviewPRKey, str, str]]:
        """Return the title and state of each live round, newest first."""
        with self._cursor() as cur:
            cur.execute(
                "SELECT platform, owner, repo, pr_number, title, state "
                "FROM auto_review_requests WHERE state IN ('queued', 'running') "
                "ORDER BY created_at DESC, id DESC"
            )
            return [((p, o, r, n), title, state) for p, o, r, n, title, state in cur.fetchall()]

    def queue_activity(
        self, keys: list[ReviewPRKey], bounds: tuple[float, float] | None = None
    ) -> dict[ReviewPRKey, QueueActivity]:
        """Summarize all known rounds for the requested PRs using the unique key prefix."""
        activity = {}
        wait = _WAIT_SECONDS
        if bounds:
            wait = f"CASE WHEN started_at >= ? AND started_at < ? THEN {wait} END"
        with self._cursor() as cur:
            for offset in range(0, len(keys), 200):
                by_repo: dict[tuple[str, str, str], list[int]] = {}
                for platform, owner, repo, number in keys[offset : offset + 200]:
                    by_repo.setdefault((platform, owner, repo), []).append(number)
                predicates = []
                params: list[str | int | float] = list(bounds * 2) if bounds else []
                for repo_key, numbers in by_repo.items():
                    placeholders = ", ".join("?" for _ in numbers)
                    predicates.append(
                        f"(platform = ? AND owner = ? AND repo = ? AND pr_number IN ({placeholders}))"
                    )
                    params.extend((*repo_key, *numbers))
                where = " OR ".join(predicates)
                cur.execute(
                    "SELECT platform, owner, repo, pr_number, "  # noqa: S608
                    "MAX(CASE WHEN state = 'running' THEN 1 ELSE 0 END), "
                    "MAX(CASE WHEN state = 'queued' THEN 1 ELSE 0 END), "
                    "MAX(created_at), COUNT(" + wait + "), "
                    "AVG(" + wait + ") "
                    f"FROM {_REQUEST_HISTORY} AS history WHERE {where} "
                    "GROUP BY platform, owner, repo, pr_number",
                    tuple(params),
                )
                for p, o, r, n, running, queued, last, count, avg in cur.fetchall():
                    status: ReviewStatus = (
                        "In-Flight" if running else "Waiting" if queued else "Completed"
                    )
                    activity[p, o, r, n] = QueueActivity(
                        status,
                        float(last),
                        int(count),
                        float(avg) * 1000 if avg is not None else None,
                    )
        return activity

    def status_rows(
        self, platform: str, owner: str, repo: str, pr_numbers: list[int]
    ) -> list[StatusRow]:
        """Every round of these pull requests, archived ones included.

        Leaves out the stored error text and the saved review: the first is
        internal and the second is large.
        """
        from mira.auto_review.poster import REQUIRED_CHECK_INCOMPLETE

        if not pr_numbers:
            return []
        columns = ", ".join(
            name
            for name in StatusRow._fields
            if name not in ("check_incomplete_error", "seat_error", "waiting_for_room", "archived")
        )
        where = (
            "WHERE platform = ? AND owner = ? AND repo = ? "
            f"AND pr_number IN ({', '.join('?' for _ in pr_numbers)})"
        )
        params = (REQUIRED_CHECK_INCOMPLETE, platform, owner, repo, *pr_numbers)
        incomplete = "CASE WHEN error_message = ? THEN 1 ELSE 0 END"
        seat_error = (
            "CASE WHEN SUBSTR(error_message, 1, 20) = 'kory_seat_exhausted:' "
            "OR SUBSTR(error_message, 1, 15) = 'seat_exhausted:' THEN 'seat_exhausted' "
            "WHEN SUBSTR(error_message, 1, 13) = 'kory_timeout:' "
            "OR SUBSTR(error_message, 1, 8) = 'timeout:' THEN 'timeout' ELSE '' END"
        )
        waiting = (
            "CASE WHEN state = 'running' AND EXISTS (SELECT 1 FROM auto_review_work w "
            "WHERE w.request_id = auto_review_requests.id AND w.state = 'pending' "
            "AND w.room_wait_until > ?) THEN 1 ELSE 0 END"
        )
        with self._cursor() as cur:
            cur.execute(
                f"SELECT {columns}, {incomplete}, {seat_error}, {waiting}, 0 "  # noqa: S608
                f"FROM auto_review_requests {where} UNION ALL "
                f"SELECT {columns}, {incomplete}, {seat_error}, 0, 1 FROM auto_review_history {where}",
                (params[0], time.time(), *params[1:], *params),
            )
            return [StatusRow(*row) for row in cur.fetchall()]

    def status_findings(
        self, owner: str, repo: str, pr_numbers: list[int], *, platform: str = "github"
    ) -> list[StatusFinding]:
        """The required-decision findings of these pull requests."""
        if not pr_numbers:
            return []
        with self._cursor() as cur:
            cur.execute(
                f"SELECT {', '.join(StatusFinding._fields)} FROM auto_review_dispositions "  # noqa: S608
                "WHERE platform = ? AND owner = ? AND repo = ? "
                f"AND pr_number IN ({', '.join('?' for _ in pr_numbers)})",
                (platform, owner, repo, *pr_numbers),
            )
            return [StatusFinding(*row) for row in cur.fetchall()]

    def wait_samples(self, since: float, until: float) -> list[tuple[float, float]]:
        """Return start time and wait seconds of each round, without disabled repositories."""
        with self._cursor() as cur:
            cur.execute(
                f"SELECT started_at, {_WAIT_SECONDS} FROM {_REQUEST_HISTORY} AS history "
                "WHERE started_at >= ? AND started_at < ? AND NOT EXISTS ("
                "SELECT 1 FROM repository_controls rc WHERE rc.enabled = 0 "
                "AND rc.platform = LOWER(history.platform) AND rc.owner = LOWER(history.owner) "
                "AND rc.repo = LOWER(history.repo))",
                (since, until),
            )
            return [
                (float(start), float(wait)) for start, wait in cur.fetchall() if wait is not None
            ]

    def wait_slots(self, since: float, until: float) -> list[tuple[str, str, str, int, int, float]]:
        """Return quarter-hour start time, sample count and wait seconds per repo."""
        slot = (
            "CAST(started_at / 900 AS INTEGER)"
            if self._db._backend == "sqlite"
            else "FLOOR(started_at / 900)"
        )
        with self._cursor() as cur:
            cur.execute(
                f"SELECT platform, owner, repo, {slot}, COUNT({_WAIT_SECONDS}), "
                f"SUM({_WAIT_SECONDS}) FROM {_REQUEST_HISTORY} AS history "
                "WHERE started_at >= ? AND started_at < ? "
                "GROUP BY platform, owner, repo, 4",
                (since, until),
            )
            return [
                (p, o, r, int(start) * 900, int(count), float(total))
                for p, o, r, start, count, total in cur.fetchall()
                if count
            ]

    @contextmanager
    def _queue_transaction(self, owner: str, repo: str, pr_number: int) -> Iterator[Any]:
        """The shared server connection uses autocommit. Isolate multi-step reservations."""
        if self._db._backend == "sqlite":
            with self._cursor() as cur:
                yield cur
            return
        # Serialize competing deliveries before a duplicate-key insert can
        # acquire a shared lock. Supersession can affect several heads.
        key = f"review:{owner}/{repo}#{pr_number}"
        if self._db._backend == "mysql":
            from mira.db import mysql

            with (
                closing(mysql.connect(self._db._url)) as db,
                write_transaction(db),
                db.cursor() as cursor,
            ):
                cursor.lock_for_transaction(key)
                yield _PgCursor(cursor)
            return

        from mira.db.postgres import connect

        with closing(connect(self._db._url)) as conn, write_transaction(conn), conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (key,))
            yield _PgCursor(cur)

    def request_review(
        self,
        *,
        owner: str,
        repo: str,
        pr_number: int,
        head_sha: str,
        base_sha: str,
        installation_id: int,
        title: str,
        delivery_key: str,
        role: str,
        skill: str,
    ) -> tuple[AutoReviewRequest, bool]:
        """Reserve the delivery and the current run in the same transaction."""
        key = ("github", owner, repo, pr_number, head_sha, role)
        request_id = "ar_manual_" + uuid.uuid4().hex
        now = time.time()
        with self._queue_transaction(owner, repo, pr_number) as cur:
            cur.execute(
                "INSERT INTO review_deliveries (delivery_key, request_id) VALUES (?, ?) "
                "ON CONFLICT (delivery_key) DO NOTHING",
                (delivery_key, request_id),
            )
            lock = "" if self._db._backend == "sqlite" else " FOR UPDATE"
            cur.execute(
                "SELECT request_id FROM review_deliveries WHERE delivery_key = ?",
                (delivery_key,),
            )
            bound = cur.fetchone()[0]
            if bound != request_id:
                cur.execute(
                    f"SELECT {_REQUEST_COLUMNS} FROM {_REQUEST_HISTORY} AS history WHERE id = ?",
                    (bound,),
                )
                return AutoReviewRequest(*cur.fetchone()), False
            cur.execute(
                "SELECT id FROM auto_review_requests WHERE platform = ? AND owner = ? "
                "AND repo = ? AND pr_number = ? AND head_sha = ? AND role = ? "
                "AND state IN ('posted', 'skipped', 'superseded')" + lock,
                key,
            )
            if terminal := cur.fetchone():
                self._archive_request(cur, terminal[0])
            cur.execute(
                "INSERT INTO auto_review_requests (id, platform, owner, repo, pr_number, head_sha, "
                "role, base_sha, installation_id, title, skill, state, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?) "
                "ON CONFLICT (platform, owner, repo, pr_number, head_sha, role) DO NOTHING",
                (request_id, *key, base_sha, installation_id, title, skill, now, now),
            )
            cur.execute(
                f"SELECT {_REQUEST_COLUMNS} FROM auto_review_requests WHERE platform = ? AND owner = ? "
                "AND repo = ? AND pr_number = ? AND head_sha = ? AND role = ?" + lock,
                key,
            )
            row = AutoReviewRequest(*cur.fetchone())
            if row.id != request_id:
                cur.execute(
                    "UPDATE review_deliveries SET request_id = ? WHERE delivery_key = ?",
                    (row.id, delivery_key),
                )
                if row.state == "queued" and row.output_failed_at:
                    # Someone asked for this review, so its retry does not wait and has a
                    # new day, as a request for a review that already gave up has.
                    cur.execute(
                        "UPDATE auto_review_requests SET retry_at = ?, output_retry_since = ?, "
                        "updated_at = ? WHERE id = ? AND state = 'queued'",
                        (now, now, now, row.id),
                    )
            else:
                datadog.remember_origin(f"auto_review:{request_id}")
            return row, row.id == request_id

    @staticmethod
    def _archive_request(cur: Any, request_id: str) -> None:
        cur.execute(
            f"INSERT INTO auto_review_history ({_REQUEST_COLUMNS}) "  # noqa: S608
            f"SELECT {_REQUEST_COLUMNS} FROM auto_review_requests WHERE id = ?",
            (request_id,),
        )
        cur.execute("DELETE FROM auto_review_requests WHERE id = ?", (request_id,))

    def enqueue_head(
        self,
        *,
        owner: str,
        repo: str,
        pr_number: int,
        head_sha: str,
        base_sha: str,
        installation_id: int,
        title: str,
        previous_head_sha: str = "",
        event_at: float = 0.0,
        unless_final: bool = False,
        only_after: Collection[str] | None = None,
    ) -> bool:
        """Queue every automatic review of one GitHub commit. True when one is new.

        A first head queues an opinion and a gate. A head after a posted review
        of another head queues a gate and a Grok-only opinion. A posted role of
        this head does not count. All are queued in one transaction, so a failure
        leaves none on record and the head still counts as missed.

        ``only_after`` is for a caller that no webhook told about this head. It
        holds the heads on record before the caller read this one from GitHub.
        When another head has been recorded since, a newer push arrived and
        nothing is queued.
        """
        from mira.auto_review.config import jobs_for

        if unless_final and self.final_review("github", owner, repo, pr_number, head_sha):
            logger.info(
                "auto review: %s/%s#%s %s already has a posted 5/5 review; not queued",
                owner,
                repo,
                pr_number,
                head_sha,
            )
            return False
        prior = self.latest_posted_head("github", owner, repo, pr_number, exclude_sha=head_sha)
        inserted = []
        with self._queue_transaction(owner, repo, pr_number) as cur:
            if only_after is not None:
                cur.execute(
                    "SELECT head_sha FROM auto_review_requests WHERE platform = 'github' "
                    "AND owner = ? AND repo = ? AND pr_number = ? AND head_sha != ?",
                    (owner, repo, pr_number, head_sha),
                )
                if any(str(other) not in only_after for (other,) in cur.fetchall()):
                    return False
            for role, skill in jobs_for(prior is not None):
                inserted.append(
                    self._enqueue(
                        cur,
                        platform="github",
                        owner=owner,
                        repo=repo,
                        pr_number=pr_number,
                        head_sha=head_sha,
                        base_sha=base_sha,
                        installation_id=installation_id,
                        title=title,
                        role=role,
                        skill=skill,
                        now=time.time(),
                        # A head whose review was skipped without posting gets a
                        # fresh request on the next pull request event instead of
                        # staying unreviewed.
                        revive_unposted=True,
                        previous_head_sha=previous_head_sha,
                        event_at=event_at,
                    )
                )
        return any(inserted)

    def enqueue(
        self,
        *,
        platform: str,
        owner: str,
        repo: str,
        pr_number: int,
        head_sha: str,
        base_sha: str,
        installation_id: int,
        title: str = "",
        role: str = "opinion",
        skill: str = "",
        revive_unposted: bool = False,
        previous_head_sha: str = "",
        event_at: float = 0.0,
        unless_final: bool = False,
        legacy_gate_request_id: str = "",
    ) -> tuple[AutoReviewRequest, bool]:
        """Insert one row per head and role. A duplicate delivery returns that row.

        When the insert is new, other queued heads of this pull request and
        role are marked superseded. A running head stays until its replacement
        checks GitHub. Posted heads stay.

        ``revive_unposted`` is for pull request events. A head of this role
        that ended ``skipped`` without a posted review, with a code in
        ``RETRYABLE_SKIP_CODES``, is queued again as a fresh request with a
        new id, and counts as inserted. A head skipped for any other code
        stays skipped. A superseded head is revived only on a confirmed push
        back to that head.

        A late delivery for an older head is not revived when a newer head of
        this pull request and role exists. ``previous_head_sha`` is the head
        the event moved the pull request from (a push's ``before``), and
        ``event_at`` is when the pull request changed (its ``updated_at``).
        When ``previous_head_sha`` is the newest other head on record and
        ``event_at`` is after that row was created, the pull request was
        force-pushed back to this head, which is current, so it is revived. A
        redelivered older push carries its earlier time, so it fails the time
        check and the newer head keeps its place. Without ``event_at`` the
        guard stays closed.

        ``unless_final`` is for pull request events that are not a push. A
        head that already has a posted review showing ``Confidence: 5/5``,
        in any role, is final: nothing is queued or revived for it. This
        role's row is returned, or the final review's row when there is none.

        An operator who verified invalid output in the logs can revive one
        legacy gate request recorded as `review_failed`. Match its original
        ID so a repeated operator request cannot revive a subsequent run.
        """
        final = (
            self.final_review(platform, owner, repo, pr_number, head_sha) if unless_final else None
        )
        if final is not None:
            logger.info(
                "auto review: %s/%s#%s %s already has a posted 5/5 review; %s not queued",
                owner,
                repo,
                pr_number,
                head_sha,
                role,
            )
            existing = self.get_by_head(owner, repo, pr_number, head_sha, platform, role=role)
            return existing or final, False
        now = time.time()
        with self._queue_transaction(owner, repo, pr_number) as cur:
            inserted = self._enqueue(
                cur,
                platform=platform,
                owner=owner,
                repo=repo,
                pr_number=pr_number,
                head_sha=head_sha,
                base_sha=base_sha,
                installation_id=installation_id,
                title=title,
                role=role,
                skill=skill,
                now=now,
                revive_unposted=revive_unposted,
                previous_head_sha=previous_head_sha,
                event_at=event_at,
                legacy_gate_request_id=legacy_gate_request_id,
            )
        row = self.get_by_head(owner, repo, pr_number, head_sha, platform, role=role)
        if row is None:
            raise RuntimeError(f"auto review row missing after enqueue {owner}/{repo}#{pr_number}")
        return row, inserted

    def _enqueue(
        self,
        cur: Any,
        *,
        platform: str,
        owner: str,
        repo: str,
        pr_number: int,
        head_sha: str,
        base_sha: str,
        installation_id: int,
        title: str,
        role: str,
        skill: str,
        now: float,
        revive_unposted: bool,
        previous_head_sha: str,
        event_at: float,
        legacy_gate_request_id: str = "",
    ) -> bool:
        """``enqueue`` inside the caller's queue transaction. True when a row is new."""
        request_id = "ar_" + uuid.uuid4().hex
        datadog.remember_origin(f"auto_review:{request_id}")
        inserted = False

        def insert_current(verify_pending: int = 0, seat_retries: int = 0) -> bool:
            cur.execute(
                "INSERT INTO auto_review_requests (id, platform, owner, repo, pr_number, "  # noqa: S608
                "head_sha, base_sha, title, installation_id, state, created_at, updated_at, "
                "role, skill, verify_pending_post, seat_retry_count) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT (platform, owner, repo, pr_number, head_sha, role) DO NOTHING",
                (
                    request_id,
                    platform,
                    owner,
                    repo,
                    pr_number,
                    head_sha,
                    base_sha,
                    title,
                    installation_id,
                    now,
                    now,
                    role,
                    skill,
                    verify_pending,
                    seat_retries,
                ),
            )
            return cur.rowcount == 1

        if not legacy_gate_request_id:
            inserted = insert_current()
        restoration_key = _restored_head_key(platform, owner, repo, pr_number, role)
        if previous_head_sha and event_at:
            cur.execute("SELECT value FROM settings WHERE key = ?", (restoration_key,))
            if restoration := cur.fetchone():
                restored = json.loads(restoration[0])
                if previous_head_sha == restored["head"] and event_at > restored["event_at"]:
                    cur.execute("DELETE FROM settings WHERE key = ?", (restoration_key,))
        superseded_by_newer = False
        returned_to_head = False
        if not inserted and revive_unposted:
            # A late delivery for an older head must not take over from a
            # newer head of this pull request and role, whatever its state,
            # unless the event moved the pull request from the newest head.
            cur.execute(
                "SELECT newer.head_sha, newer.created_at FROM auto_review_requests AS old "  # noqa: S608
                "JOIN auto_review_requests AS newer "
                "ON newer.platform = old.platform AND newer.owner = old.owner "
                "AND newer.repo = old.repo AND newer.pr_number = old.pr_number "
                "AND newer.role = old.role AND newer.head_sha != old.head_sha "
                "AND newer.created_at > old.created_at "
                "WHERE old.platform = ? AND old.owner = ? AND old.repo = ? "
                "AND old.pr_number = ? AND old.head_sha = ? AND old.role = ? "
                "ORDER BY newer.created_at DESC, newer.id DESC LIMIT 1",
                (platform, owner, repo, pr_number, head_sha, role),
            )
            newest = cur.fetchone()
            # ``created_at`` is set only when a row is inserted or revived,
            # so it marks when that head became the newest one.
            returned_to_head = bool(
                newest is not None
                and previous_head_sha
                and str(newest[0]) == previous_head_sha
                and event_at > float(newest[1])
            )
            superseded_by_newer = newest is not None and not returned_to_head
        if not inserted and revive_unposted and not superseded_by_newer:
            retryable = (
                ("review_failed",) if legacy_gate_request_id else sorted(RETRYABLE_SKIP_CODES)
            )
            # A failed explicit rerun never makes an already posted role
            # eligible for another automatic review on an unchanged head.
            key = (platform, owner, repo, pr_number, head_sha, role)
            lock = "" if self._db._backend == "sqlite" else " FOR UPDATE"
            cur.execute(
                "SELECT id, verify_pending_post, seat_retry_count FROM auto_review_requests "  # noqa: S608
                "WHERE platform = ? AND owner = ? AND repo = ? AND pr_number = ? "
                "AND head_sha = ? AND role = ? "
                "AND posted_review_id = '' AND (? = '' OR (role = 'gate' AND id = ?)) "
                f"AND ((state = 'skipped' AND error_code IN ({', '.join('?' for _ in retryable)})) "
                "OR (? = 1 AND state = 'superseded')) "
                f"AND NOT EXISTS (SELECT 1 FROM {_REQUEST_HISTORY} AS prior "
                "WHERE prior.platform = ? AND prior.owner = ? AND prior.repo = ? "
                "AND prior.pr_number = ? AND prior.head_sha = ? AND prior.role = ? "
                "AND prior.state = 'posted')" + lock,
                (
                    *key,
                    legacy_gate_request_id,
                    legacy_gate_request_id,
                    *retryable,
                    int(returned_to_head and not legacy_gate_request_id),
                    *key,
                ),
            )
            if skipped := cur.fetchone():
                # Keep every ID already returned to an explicit caller.
                prior_id, verify_pending, seat_retries = skipped
                cur.execute(
                    "SELECT 1 FROM review_deliveries WHERE request_id = ? LIMIT 1", (prior_id,)
                )
                if returned_to_head or cur.fetchone():
                    self._archive_request(cur, prior_id)
                else:
                    cur.execute("DELETE FROM auto_review_requests WHERE id = ?", (prior_id,))
                inserted = insert_current(verify_pending, seat_retries)
                if inserted and legacy_gate_request_id:
                    # An administrator asked for this run, so a 5/5 on the
                    # head does not skip it. See ``_skip_if_final``.
                    cur.execute(
                        "INSERT INTO review_deliveries (delivery_key, request_id) "
                        "VALUES (?, ?) ON CONFLICT (delivery_key) DO NOTHING",
                        (f"legacy-gate:{legacy_gate_request_id}", request_id),
                    )
                logger.info(
                    "auto review: queued %s/%s#%s %s %s again after an unposted run",
                    owner,
                    repo,
                    pr_number,
                    head_sha,
                    role,
                )
        if returned_to_head and not inserted:
            # Enqueue can deduplicate an already-running head that became current again.
            # Keep that accepted transition even though no request row was replaced.
            cur.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?) "
                "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                (
                    restoration_key,
                    json.dumps(
                        {"head": head_sha, "former": previous_head_sha, "event_at": event_at}
                    ),
                ),
            )
        if inserted:
            cur.execute(
                "UPDATE auto_review_requests SET state = 'superseded', lease_owner = '', "  # noqa: S608
                "lease_expires_at = 0, error_code = ?, error_message = ?, "
                "finished_at = ?, updated_at = ? WHERE platform = ? AND owner = ? "
                "AND repo = ? AND pr_number = ? AND role = ? AND head_sha != ? "
                "AND state = 'queued' AND (? = '' OR created_at <= ?)",
                (
                    NEWER_HEAD_CODE,
                    head_sha,
                    now,
                    now,
                    platform,
                    owner,
                    repo,
                    pr_number,
                    role,
                    head_sha,
                    legacy_gate_request_id,
                    now,
                ),
            )
        return inserted

    def _skip_if_final(self, waiting: AutoReviewRequest) -> bool:
        """Skip a queued automatic review whose head is already final.

        Every posted review of the head, any role and any round, must be 5/5.
        A merge check that accepts a 5/5 can still wait on a Blocker from
        another review of that head, so one lower or unverified score keeps
        this review. A review someone asked for runs, including one that was
        already queued when they asked. So does one that finished and only
        waits to post or to repeat its decision check, because skipping it
        would drop its findings.
        """
        head = (
            waiting.platform,
            waiting.owner,
            waiting.repo,
            waiting.pr_number,
            waiting.head_sha,
        )
        if self.final_review(*head) is None:
            return False
        now = time.time()
        # ``request_review`` takes the same lock, so a request cannot join this
        # row between the check and the skip.
        with self._queue_transaction(waiting.owner, waiting.repo, waiting.pr_number) as cur:
            cur.execute(
                "SELECT 1 FROM review_deliveries WHERE request_id = ? LIMIT 1", (waiting.id,)
            )
            if cur.fetchone():
                return False
            cur.execute(
                f"SELECT MIN(posted_confidence) FROM {_REQUEST_HISTORY} AS history "  # noqa: S608
                "WHERE platform = ? AND owner = ? AND repo = ? AND pr_number = ? "
                "AND head_sha = ? AND state = 'posted'",
                head,
            )
            if cur.fetchone()[0] != FINAL_CONFIDENCE:
                return False
            cur.execute(
                "UPDATE auto_review_requests SET state = 'skipped', error_code = ?, "
                "error_message = ?, retry_at = 0, finished_at = ?, updated_at = ? "
                "WHERE id = ? AND state = 'queued' AND retry_result_json = '' "
                "AND verify_pending_post = 0",
                (FINAL_REVIEW_POSTED_CODE, FINAL_REVIEW_POSTED_MESSAGE, now, now, waiting.id),
            )
            skipped = cur.rowcount == 1
        if skipped:
            logger.info(
                "auto review: %s/%s#%s %s already has a posted 5/5 review; waiting %s skipped",
                waiting.owner,
                waiting.repo,
                waiting.pr_number,
                waiting.head_sha,
                waiting.role,
            )
            self._log_finished((waiting.id,))
        return skipped

    @contextmanager
    def _attempt_transaction(self) -> Iterator[Any]:
        """Commit the queue transition and its timing together."""
        if self._db._backend == "sqlite":
            with self._cursor() as cur:
                cur.execute("BEGIN IMMEDIATE")
                yield cur
            return
        from mira.db.postgres import connect

        with closing(connect(self._db._url)) as conn, write_transaction(conn), conn.cursor() as cur:
            yield _PgCursor(cur)

    @staticmethod
    def _start_attempt(cur: Any, prior: AutoReviewRequest, *, now: float) -> None:
        # A pre-upgrade retry has no previous attempt record. Its last queue
        # update is the earliest wait we can measure.
        was_retried = bool(
            prior.run_id
            or prior.interrupt_count
            or prior.seat_retry_count
            or prior.post_attempts
            or prior.output_retry_count
        )
        requested = prior.updated_at if was_retried else prior.created_at
        cur.execute(
            "INSERT INTO auto_review_attempts (run_id, request_id, requested_at, started_at) "
            "SELECT r.run_id, r.id, "
            "CASE WHEN ? = 'superseded' THEN r.started_at ELSE "
            "COALESCE((SELECT MAX(a.ended_at) FROM auto_review_attempts a "
            "WHERE a.request_id = r.id AND a.ended_at > 0), ?) END, r.started_at "
            "FROM auto_review_requests r WHERE r.id = ?",
            (prior.state, min(now, requested), prior.id),
        )

    @staticmethod
    def _end_attempts(cur: Any, now: float, reason: str, request_id: str | None = None) -> None:
        # Match the queue transition made in this transaction. An old worker
        # whose guarded update lost the lease cannot end its successor's attempt.
        predicate = "AND r.id = ?" if request_id is not None else ""
        params = (now, reason, now, request_id) if request_id is not None else (now, reason, now)
        cur.execute(
            "UPDATE auto_review_attempts SET ended_at = ?, end_reason = ? "  # noqa: S608
            "WHERE ended_at = 0 AND run_id IN (SELECT r.run_id FROM auto_review_requests r "
            "WHERE r.state != 'running' AND r.updated_at = ? " + predicate + ")",
            params,
        )

    def attempt_wait(self, run_id: str) -> float | None:
        with self._cursor() as cur:
            cur.execute(
                "SELECT started_at, requested_at FROM auto_review_attempts WHERE run_id = ?",
                (run_id,),
            )
            row = cur.fetchone()
        return max(0.0, float(row[0] - row[1])) if row is not None else None

    def claim_next(
        self,
        worker: str,
        *,
        lease_seconds: float,
        deadline_seconds: float,
        keep_gate: bool = False,
    ) -> AutoReviewRequest | None:
        """Move the newest queued head to running. Reviews have no global cap.

        Older heads stay queued. A head waiting out a posting backoff is not
        claimed before its ``retry_at``.
        ``deadline_seconds`` is the caller's budget. A negative budget claims
        nothing. The executor enforces the real deadline with ``wait_for``.

        A waiting automatic review of a final head is skipped on the way; see
        ``_skip_if_final``. ``keep_gate`` runs a waiting gate review anyway,
        for a service whose gate review also publishes the commit status.
        """
        if deadline_seconds < 0:
            return None
        while True:
            candidate = self._one(
                f"SELECT {_REQUEST_COLUMNS} FROM auto_review_requests AS queued "  # noqa: S608
                "WHERE queued.state = 'queued' AND queued.retry_at <= ? "
                "ORDER BY queued.created_at DESC, queued.id DESC LIMIT 1",
                (time.time(),),
            )
            if candidate is None:
                return None
            if self.output_retries_ended(candidate):
                self._skip_ended_retry(candidate)
                continue
            if keep_gate and candidate.role == "gate":
                break
            if not self._skip_if_final(candidate):
                break
        self._close_lost_calls(candidate.id)
        now = time.time()
        run_id = _new_run_id()
        with self._attempt_transaction() as cur:
            cur.execute(
                "UPDATE auto_review_requests SET state = 'running', lease_owner = ?, "
                "run_id = ?, lease_expires_at = ?, started_at = ?, updated_at = ?, "
                "output_failed_at = 0 WHERE id = ? AND state = 'queued' "
                # Another executor can have run it and queued it again with a later time.
                "AND run_id = ? AND retry_at <= ? "
                # The window of a retry can end after the check above.
                "AND (output_retry_count = 0 OR output_retry_since >= ? "
                "OR retry_result_json != '' OR verify_pending_post = 1)",
                (
                    worker,
                    run_id,
                    now + lease_seconds,
                    now,
                    now,
                    candidate.id,
                    candidate.run_id,
                    now,
                    now - OUTPUT_RETRY_WINDOW_SECONDS,
                ),
            )
            claimed = cur.rowcount == 1
            if claimed:
                self._start_attempt(cur, candidate, now=now)
        if not claimed:
            return None
        return self.get(candidate.id)

    def _skip_ended_retry(self, waiting: AutoReviewRequest) -> None:
        """Skip a retry that came too late, as after a long stop of the service.

        It did not run, so ``output_failed_at`` stays the time of the last failure. A
        review requested meanwhile has a new window and stays queued. So does one that
        another executor ran after ``waiting`` was read, which can hold a finished review.
        """
        now = time.time()
        code = waiting.error_code
        with self._cursor() as cur:
            cur.execute(
                "UPDATE auto_review_requests SET state = 'skipped', error_code = ?, "
                "error_message = ?, retry_at = 0, finished_at = ?, updated_at = ? "
                "WHERE id = ? AND state = 'queued' AND output_retry_since < ? "
                "AND run_id = ? AND retry_result_json = '' AND verify_pending_post = 0",
                (
                    code if code in RETRYABLE_SKIP_CODES else REVIEW_OUTPUT_INVALID_CODE,
                    waiting.error_message or "The time for retries ended.",
                    now,
                    now,
                    waiting.id,
                    now - OUTPUT_RETRY_WINDOW_SECONDS,
                    waiting.run_id,
                ),
            )
            skipped = cur.rowcount == 1
        if skipped:
            self._log_finished((waiting.id,))

    def _close_lost_calls(self, request_id: str) -> None:
        """Close a queued review's calls that nobody holds or no run can take over.

        The next run asks them again. An earlier run's session closes end here too,
        because the next run may continue the session. ``create_work`` stores no
        more of them, so no worker is offered one once the next run has started. This happens before the review runs,
        because a worker may take its calls from then on. It is a transaction of
        its own, so it locks calls before reviews, as ``answer_work`` does.
        """
        now = time.time()
        with self._cursor() as cur:
            cur.execute(
                "UPDATE auto_review_work SET state = 'expired' WHERE request_id = ? "
                "AND state = 'pending' AND (close = 1 OR open_key = '' "
                "OR claim_owner = '' OR claim_expires_at < ? OR deadline_at < ?) "
                "AND EXISTS (SELECT 1 FROM auto_review_requests r "
                "WHERE r.id = auto_review_work.request_id AND r.state = 'queued')",
                (request_id, now, now),
            )

    def heartbeat(self, request_id: str, worker: str, lease_seconds: float) -> bool:
        now = time.time()
        with self._cursor() as cur:
            cur.execute(
                "UPDATE auto_review_requests SET lease_expires_at = ?, updated_at = ? "
                "WHERE id = ? AND lease_owner = ? AND state = 'running'",
                (now + lease_seconds, now, request_id, worker),
            )
            return cur.rowcount == 1

    @property
    def _db_now(self) -> str:
        """Seconds since 1970 on the database's clock, which every instance shares."""
        if self._db._backend == "sqlite":
            return "((julianday('now') - 2440587.5) * 86400.0)"
        now = "NOW(6)" if self._db._backend == "mysql" else "clock_timestamp()"
        return f"EXTRACT(EPOCH FROM {now})"

    def register_runner(self, runner: str, release: str, started_at: float | None = None) -> float:
        """List this executor as live and return its start time.

        The first call takes the start time from the database. A later call
        passes that time back, so an executor whose row was removed keeps its
        place in the start order.
        """
        with self._cursor() as cur:
            cur.execute(
                f"DELETE FROM auto_review_runners WHERE seen_at < {self._db_now} - ?",  # noqa: S608
                (_RUNNER_KEPT_SECONDS,),
            )
            cur.execute(
                "INSERT INTO auto_review_runners (id, release_name, started_at, seen_at) "  # noqa: S608
                f"VALUES (?, ?, COALESCE(?, {self._db_now}), {self._db_now}) "
                "ON CONFLICT (id) DO UPDATE SET seen_at = excluded.seen_at",
                (runner, release, started_at),
            )
            cur.execute("SELECT started_at FROM auto_review_runners WHERE id = ?", (runner,))
            return float(cur.fetchone()[0])

    def runner_replaced(self, runner: str) -> bool:
        """True while a live executor of another release started after this one.

        Start order decides, not the version number, so a rollback that starts
        an older version takes over. The larger id breaks an equal start time.
        That order is total, so exactly one of two releases is the newer one.
        """
        with self._cursor() as cur:
            cur.execute(
                "SELECT 1 FROM auto_review_runners AS mine "  # noqa: S608
                "JOIN auto_review_runners AS newer ON newer.release_name <> mine.release_name "
                "AND (newer.started_at > mine.started_at "
                "OR (newer.started_at = mine.started_at AND newer.id > mine.id)) "
                f"WHERE mine.id = ? AND newer.seen_at >= {self._db_now} - ? LIMIT 1",
                (runner, RUNNER_LIVE_SECONDS),
            )
            return cur.fetchone() is not None

    def remove_runner(self, runner: str) -> None:
        with self._cursor() as cur:
            cur.execute("DELETE FROM auto_review_runners WHERE id = ?", (runner,))

    def forgive_shutdown(self, worker: str) -> list[tuple[str, float]]:
        """Give each unposted review of a stopping executor one interruption back.

        The requeue that follows counts one, whoever makes it: this executor,
        or the lease sweep when it had no time left. The total stays the same.
        Returns each review's id and start time.
        """
        where = (
            "WHERE state = 'running' AND posted_review_id IN ('', 'pending') AND lease_owner = ?"
        )
        with self._cursor() as cur:
            cur.execute(
                f"SELECT id, started_at FROM auto_review_requests {where}",  # noqa: S608
                (worker,),
            )
            rows = [(str(request_id), float(started)) for request_id, started in cur.fetchall()]
            cur.execute(
                "UPDATE auto_review_requests SET interrupt_count = interrupt_count - 1 "  # noqa: S608
                + where,
                (worker,),
            )
        return rows

    def _ensure_work_columns(self, cur: Any) -> None:
        """Add seat claim and failure metadata to existing databases."""
        columns = (
            ("claim_owner", "claim_owner TEXT NOT NULL DEFAULT ''"),
            ("claim_expires_at", "claim_expires_at DOUBLE PRECISION NOT NULL DEFAULT 0"),
            ("failure_reason", "failure_reason TEXT NOT NULL DEFAULT ''"),
            ("model_resolution_json", "model_resolution_json TEXT NOT NULL DEFAULT ''"),
            ("claim_id", "claim_id TEXT NOT NULL DEFAULT ''"),
            ("room_wait_until", "room_wait_until DOUBLE PRECISION NOT NULL DEFAULT 0"),
            ("hand_backs", "hand_backs INTEGER NOT NULL DEFAULT 0"),
            ("usage_json", "usage_json TEXT NOT NULL DEFAULT ''"),
            ("stage", "stage TEXT NOT NULL DEFAULT ''"),
            # Names the question of an accepted answer, for the request's next run.
            ("replay_key", "replay_key TEXT NOT NULL DEFAULT ''"),
            # Names the question of a call until a run has used its answer.
            ("open_key", "open_key TEXT NOT NULL DEFAULT ''"),
        )
        if self._db._backend == "sqlite":
            cur.execute("PRAGMA table_info(auto_review_work)")
            names = {row[1] for row in cur.fetchall()}
            for name, column in columns:
                if name not in names:
                    cur.execute(
                        "ALTER TABLE auto_review_work ADD COLUMN " + column  # noqa: S608
                    )
            return
        for _name, column in columns:
            cur.execute(
                "ALTER TABLE auto_review_work ADD COLUMN IF NOT EXISTS " + column  # noqa: S608
            )

    def _ensure_worker_columns(self, cur: Any) -> None:
        """Say which workstation a worker runs on and when it last had room."""
        columns = (
            ("workstation", "workstation TEXT NOT NULL DEFAULT ''"),
            ("open_at", "open_at DOUBLE PRECISION NOT NULL DEFAULT 0"),
        )
        names: set[str] = set()
        exists = "IF NOT EXISTS "
        if self._db._backend == "sqlite":
            cur.execute("PRAGMA table_info(auto_review_workers)")
            names, exists = {row[1] for row in cur.fetchall()}, ""
        for name, column in columns:
            if name not in names:
                cur.execute(
                    f"ALTER TABLE auto_review_workers ADD COLUMN {exists}{column}"  # noqa: S608
                )

    def _ensure_interrupt_count(self, cur: Any) -> None:
        """Add the interruption counter on a database created before it existed."""
        if self._db._backend == "sqlite":
            cur.execute("PRAGMA table_info(auto_review_requests)")
            names = {row[1] for row in cur.fetchall()}
            if "interrupt_count" in names:
                return
            cur.execute(
                "ALTER TABLE auto_review_requests ADD COLUMN interrupt_count "
                "INTEGER NOT NULL DEFAULT 0"
            )
            return
        cur.execute(
            "ALTER TABLE auto_review_requests ADD COLUMN IF NOT EXISTS "
            "interrupt_count INTEGER NOT NULL DEFAULT 0"
        )

    def _ensure_role(self, cur: Any) -> None:
        """Add the review role on a database created before it existed.

        The default is opinion. The unique key includes the role.
        """
        column = "role TEXT NOT NULL DEFAULT 'opinion'"
        if self._db._backend == "sqlite":
            cur.execute("PRAGMA table_info(auto_review_requests)")
            names = {row[1] for row in cur.fetchall()}
            if "role" in names:
                return
            cur.execute(
                "ALTER TABLE auto_review_requests ADD COLUMN " + column  # noqa: S608
            )
            return
        cur.execute(
            "ALTER TABLE auto_review_requests ADD COLUMN IF NOT EXISTS " + column  # noqa: S608
        )

    def _ensure_skill(self, cur: Any) -> None:
        """Add the router skill on a database created before it existed."""
        column = "skill TEXT NOT NULL DEFAULT ''"
        if self._db._backend == "sqlite":
            cur.execute("PRAGMA table_info(auto_review_requests)")
            names = {row[1] for row in cur.fetchall()}
            if "skill" in names:
                return
            cur.execute(
                "ALTER TABLE auto_review_requests ADD COLUMN " + column  # noqa: S608
            )
            return
        cur.execute(
            "ALTER TABLE auto_review_requests ADD COLUMN IF NOT EXISTS " + column  # noqa: S608
        )

    def _ensure_reviewer_routing(self, cur: Any) -> None:
        column = "reviewer_routing_json TEXT NOT NULL DEFAULT ''"
        if self._db._backend == "sqlite":
            cur.execute("PRAGMA table_info(auto_review_requests)")
            if any(row[1] == "reviewer_routing_json" for row in cur.fetchall()):
                return
            cur.execute("ALTER TABLE auto_review_requests ADD COLUMN " + column)  # noqa: S608
            return
        cur.execute(
            "ALTER TABLE auto_review_requests ADD COLUMN IF NOT EXISTS " + column  # noqa: S608
        )

    def _ensure_retry_columns(self, cur: Any) -> None:
        """Add retry and recovery columns to an existing database."""
        columns = (
            ("post_attempts", "post_attempts INTEGER NOT NULL DEFAULT 0"),
            ("post_retry_since", "post_retry_since DOUBLE PRECISION NOT NULL DEFAULT 0"),
            ("retry_at", "retry_at DOUBLE PRECISION NOT NULL DEFAULT 0"),
            ("retry_result_json", "retry_result_json TEXT NOT NULL DEFAULT ''"),
            ("posted_confidence", "posted_confidence INTEGER NOT NULL DEFAULT 0"),
            ("seat_retry_count", "seat_retry_count INTEGER NOT NULL DEFAULT 0"),
            ("verify_pending_post", "verify_pending_post INTEGER NOT NULL DEFAULT 0"),
            ("required_check_incomplete", "required_check_incomplete INTEGER NOT NULL DEFAULT 0"),
        )
        newer = (
            ("run_id", "run_id TEXT NOT NULL DEFAULT ''"),
            ("output_retry_count", "output_retry_count INTEGER NOT NULL DEFAULT 0"),
            ("output_retry_since", "output_retry_since DOUBLE PRECISION NOT NULL DEFAULT 0"),
            ("output_failed_at", "output_failed_at DOUBLE PRECISION NOT NULL DEFAULT 0"),
        )
        for table, added in (
            ("auto_review_requests", (*columns, *newer)),
            ("auto_review_history", newer),
        ):
            names: set[str] = set()
            exists = "IF NOT EXISTS "
            if self._db._backend == "sqlite":
                cur.execute(f"PRAGMA table_info({table})")
                names, exists = {row[1] for row in cur.fetchall()}, ""
            for name, column in added:
                if name not in names:
                    cur.execute(f"ALTER TABLE {table} ADD COLUMN {exists}{column}")  # noqa: S608

    def _ensure_head_role_unique(self, cur: Any) -> None:
        """Keep the deployed queue key and migrate rows from the intermediate schema."""
        if self._db._backend == "sqlite":
            cur.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'table' "
                "AND name = 'auto_review_requests'"
            )
            row = cur.fetchone()
            sql = " ".join((row[0] or "").split()) if row else ""
            if f"UNIQUE ({_HEAD_ROLE_KEY})" not in sql:
                self._rebuild_sqlite_requests(cur)
            return
        if self._db._backend == "mysql":
            if self._mysql_archive_column_exists(cur):
                self._restore_mysql_queue_key()
            return
        keys = self._postgres_queue_keys(cur)
        if any("archive_id" in definition for _, definition in keys) or not any(
            definition == f"UNIQUE ({_HEAD_ROLE_KEY})" for _, definition in keys
        ):
            self._restore_postgres_queue_key()

    @staticmethod
    def _archive_intermediate_rows(cur: Any) -> None:
        cur.execute(
            f"INSERT INTO auto_review_history ({_REQUEST_COLUMNS}) "  # noqa: S608
            f"SELECT {_REQUEST_COLUMNS} FROM auto_review_requests WHERE archive_id <> ''"
        )
        cur.execute("DELETE FROM auto_review_requests WHERE archive_id <> ''")

    @staticmethod
    def _postgres_queue_keys(cur: Any) -> list[tuple[str, str]]:
        cur.execute(
            "SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint "
            "WHERE conrelid = 'auto_review_requests'::regclass AND contype = 'u'"
        )
        return [
            (name, definition) for name, definition in cur.fetchall() if "head_sha" in definition
        ]

    def _restore_postgres_queue_key(self) -> None:
        from psycopg import sql

        from mira.db.postgres import connect

        with closing(connect(self._db._url)) as conn, write_transaction(conn), conn.cursor() as cur:
            cur.execute("LOCK TABLE auto_review_requests IN ACCESS EXCLUSIVE MODE")
            keys = self._postgres_queue_keys(cur)
            expected = f"UNIQUE ({_HEAD_ROLE_KEY})"
            has_archive_key = any("archive_id" in definition for _, definition in keys)
            if has_archive_key:
                self._archive_intermediate_rows(cur)
            changes = [
                sql.SQL("DROP CONSTRAINT {}").format(sql.Identifier(name))
                for name, definition in keys
                if definition != expected
            ]
            if not any(definition == expected for _, definition in keys):
                changes.append(sql.SQL("ADD " + expected))
            if has_archive_key:
                changes.append(sql.SQL("DROP COLUMN archive_id"))
            if changes:
                cur.execute(
                    sql.SQL("ALTER TABLE auto_review_requests ") + sql.SQL(", ").join(changes)
                )

    @staticmethod
    def _mysql_archive_column_exists(cur: Any) -> bool:
        cur.execute(
            "SELECT 1 FROM information_schema.columns WHERE table_schema = DATABASE() "
            "AND table_name = 'auto_review_requests' AND column_name = 'archive_id'"
        )
        return bool(cur.fetchone())

    def _restore_mysql_queue_key(self) -> None:
        from mira.db import mysql

        with (
            closing(mysql.connect(self._db._url)) as conn,
            write_transaction(conn),
            conn.cursor() as cur,
        ):
            cur.lock_for_transaction("auto_review_requests:restore_key")
            if not self._mysql_archive_column_exists(cur):
                return
            self._archive_intermediate_rows(cur)
            # MySQL commits the row move before DDL. If either statement fails,
            # a retry sees the old column and no rows left to move.
            with conn.raw.cursor() as native:
                native.execute(
                    "ALTER TABLE auto_review_requests MODIFY mira_uk_1 BINARY(32) AS "
                    "(UNHEX(SHA2(JSON_ARRAY(platform, owner, repo, pr_number, head_sha, role), 256))) "
                    "STORED NOT NULL INVISIBLE"
                )
                native.execute("ALTER TABLE auto_review_requests DROP COLUMN archive_id")

    def _rebuild_sqlite_requests(self, cur: Any) -> None:
        """Copy current runs onto the correct key and retain any intermediate history."""
        cur.execute("PRAGMA table_info(auto_review_requests)")
        if any(row[1] == "archive_id" for row in cur.fetchall()):
            self._archive_intermediate_rows(cur)
        cur.execute("ALTER TABLE auto_review_requests RENAME TO auto_review_requests_old")
        cur.execute(
            f"CREATE TABLE auto_review_requests ({_REQUEST_SCHEMA}, UNIQUE ({_HEAD_ROLE_KEY}))"  # noqa: S608
        )
        cur.execute(
            f"INSERT INTO auto_review_requests ({_REQUEST_COLUMNS}) "  # noqa: S608
            f"SELECT {_REQUEST_COLUMNS} FROM auto_review_requests_old"
        )
        cur.execute("DROP TABLE auto_review_requests_old")
        cur.execute(
            "CREATE INDEX IF NOT EXISTS auto_review_requests_state_idx "
            "ON auto_review_requests (state, created_at)"
        )

    def _skip_interrupted(
        self, cur: Any, extra_where: str, params: tuple, now: float
    ) -> tuple[str, ...]:
        """Skip running heads at the interruption cap. Returns the ids to log as finished."""
        where = (
            "WHERE state = 'running' AND posted_review_id IN ('', 'pending') "
            "AND interrupt_count + 1 >= ? " + extra_where
        )
        cur.execute(
            f"SELECT id FROM auto_review_requests {where}",  # noqa: S608
            (MAX_INTERRUPTIONS, *params),
        )
        ids = []
        for (request_id,) in cur.fetchall():
            # The same condition again, so a second instance skips no row twice.
            cur.execute(
                "UPDATE auto_review_requests SET state = 'skipped', posted_review_id = '', "  # noqa: S608
                "error_code = ?, error_message = ?, interrupt_count = interrupt_count + 1, "
                "lease_owner = '', lease_expires_at = 0, finished_at = ?, updated_at = ? "
                f"{where} AND id = ?",
                (
                    INTERRUPT_CAP_CODE,
                    INTERRUPT_CAP_MESSAGE,
                    now,
                    now,
                    MAX_INTERRUPTIONS,
                    *params,
                    request_id,
                ),
            )
            if cur.rowcount == 1:
                ids.append(str(request_id))
                self._end_attempts(cur, now, INTERRUPT_CAP_CODE, request_id)
        if ids:
            logger.warning(
                "auto review: skipped %d head(s) after %d interruptions (%s)",
                len(ids),
                MAX_INTERRUPTIONS,
                INTERRUPT_CAP_CODE,
            )
        return tuple(ids)

    def _log_finished(self, request_ids: tuple[str, ...], *, publish_usage: bool = True) -> None:
        """Write one ``review_finished`` line per row that just ended.

        Call it after the change is committed. A failure here never reaches the caller.
        """
        try:
            for request_id in request_ids:
                with self._cursor() as cur:
                    cur.execute(
                        "SELECT role, state, created_at, started_at, finished_at "  # noqa: S608
                        f"FROM {_REQUEST_HISTORY} AS history WHERE id = ?",
                        (request_id,),
                    )
                    row = cur.fetchone()
                if row:
                    role, state, created, started, finished = row
                    queue_metrics.review_finished(
                        role=str(role),
                        outcome=str(state),
                        queued_at=float(created),
                        started_at=float(started),
                        finished_at=float(finished),
                    )
                    if publish_usage:
                        self.publish_usage(request_id, role=str(role), outcome=str(state))
        except Exception:
            logger.debug("review_finished line skipped", exc_info=True)

    def add_usage(self, request_id: str, usage: ReviewUsage) -> None:
        """Add one attempt's model use to its review. Never raises."""
        try:
            with self._cursor() as cur:
                cur.execute(
                    "SELECT usage_json FROM auto_review_usage WHERE request_id = ?", (request_id,)
                )
                row = cur.fetchone()
                total = ReviewUsage.loads(row[0]) if row else ReviewUsage()
                total.add(usage)
                cur.execute(
                    "INSERT INTO auto_review_usage (request_id, usage_json) VALUES (?, ?) "
                    "ON CONFLICT (request_id) DO UPDATE SET usage_json = excluded.usage_json",
                    (request_id, total.dumps()),
                )
        except Exception:
            logger.warning("review usage not saved request=%s", request_id, exc_info=True)

    def publish_usage(self, request_id: str, *, role: str, outcome: str) -> None:
        """Write what an ended review used, once. A review that called no model writes none."""
        try:
            with self._cursor() as cur:
                cur.execute(
                    "SELECT usage_json FROM auto_review_usage WHERE request_id = ?", (request_id,)
                )
                row = cur.fetchone()
                cur.execute("DELETE FROM auto_review_usage WHERE request_id = ?", (request_id,))
                mine = row is not None and cur.rowcount == 1
            if mine:
                queue_metrics.review_usage(ReviewUsage.loads(row[0]), role=role, outcome=outcome)
        except Exception:
            logger.warning("review usage not published request=%s", request_id, exc_info=True)

    def claim_queue_minute(self, holder: str, now: float) -> bool:
        """True for the one instance that logs the review line this clock minute.

        The row's ``expires_at`` is the start of the next minute and only moves
        forward, so instances with slightly different clocks still take turns.
        """
        next_minute = (now // 60 + 1) * 60
        with self._cursor() as cur:
            cur.execute(
                "UPDATE auto_review_publication_locks SET holder = ?, expires_at = ? "
                "WHERE lock_key = ? AND expires_at <= ?",
                (holder, next_minute, _QUEUE_MINUTE_KEY, now),
            )
            if cur.rowcount == 1:
                return True
            cur.execute(
                "INSERT INTO auto_review_publication_locks (lock_key, holder, expires_at) "
                "VALUES (?, ?, ?) ON CONFLICT (lock_key) DO NOTHING",
                (_QUEUE_MINUTE_KEY, holder, next_minute),
            )
            return cur.rowcount == 1

    def queue_snapshot(self, now: float) -> QueueSnapshot:
        """The review line right now: unfinished reviews and calls no worker holds.

        A review's age counts from ``created_at``, which a retry or a restart
        never changes. Both reads start from the unfinished reviews through
        ``auto_review_requests_state_idx``, so their cost follows the line's
        length and not the stored history.
        """
        with self._cursor() as cur:
            cur.execute(
                "SELECT state, COUNT(*), MIN(created_at) FROM auto_review_requests "
                "WHERE state IN ('queued', 'running') GROUP BY state"
            )
            reviews = {str(state): (int(n), float(first)) for state, n, first in cur.fetchall()}
            # The calls ``claim_work`` could hand out, without the conversation
            # closes, which are not model calls.
            cur.execute(
                "SELECT COUNT(*), MIN(w.created_at) FROM auto_review_requests r "
                "JOIN auto_review_work w ON w.request_id = r.id "
                "WHERE r.state = 'running' AND w.state = 'pending' AND w.close = 0 "
                "AND w.deadline_at >= ? AND (w.claim_owner = '' OR w.claim_expires_at < ?)",
                (now, now),
            )
            calls, first_call = cur.fetchone()
        first_review = min((first for _, first in reviews.values()), default=now)
        return QueueSnapshot(
            queued_reviews=reviews.get("queued", (0, now))[0],
            running_reviews=reviews.get("running", (0, now))[0],
            oldest_review_age_seconds=max(0.0, now - first_review),
            waiting_calls=int(calls),
            oldest_call_wait_seconds=max(0.0, now - float(first_call)) if calls else 0.0,
        )

    def requeue_unposted(self, request_id: str, *, lease_owner: str | None = None) -> bool:
        """Put one interrupted running head back on the queue.

        A superseded head stays superseded. A posting reservation waits for
        the expired-lease sweep so the in-flight write can settle. The third interruption
        marks the head skipped with ``interrupted_retry_cap`` instead.
        Returns True when the row moved back to ``queued``.
        """
        now = time.time()
        with self._attempt_transaction() as cur:
            skipped = self._skip_interrupted(
                cur,
                "AND posted_review_id = '' AND id = ? AND lease_owner = COALESCE(?, lease_owner)",
                (request_id, lease_owner),
                now,
            )
            cur.execute(
                "UPDATE auto_review_requests SET state = 'queued', error_code = '', "
                "error_message = '', interrupt_count = interrupt_count + 1, "
                "lease_owner = '', lease_expires_at = 0, started_at = 0, finished_at = 0, "
                "updated_at = ? WHERE id = ? AND state = 'running' AND posted_review_id = '' "
                "AND interrupt_count + 1 < ? AND lease_owner = COALESCE(?, lease_owner)",
                (now, request_id, MAX_INTERRUPTIONS, lease_owner),
            )
            requeued = cur.rowcount == 1
            if requeued:
                self._end_attempts(cur, now, "shutdown", request_id)
        self._log_finished(skipped)
        return requeued

    def interrupt_expired(self, now: float | None = None, *, grace_seconds: float = 0) -> int:
        """Requeue running heads whose lease lapsed and that have not posted.

        A lease that lapsed inside ``grace_seconds`` stays with its owner so
        a replacement process does not take it during shutdown. A head that
        started posting must verify the outcome with GitHub before posting
        again. A head already interrupted twice is skipped instead of queued.
        Returns how many heads were queued again.
        """
        now = time.time() if now is None else now
        cutoff = now - max(0.0, grace_seconds)
        with self._cursor() as cur:
            cur.execute(
                "SELECT 1 FROM auto_review_requests WHERE state = 'running' "
                "AND posted_review_id IN ('', 'pending') AND lease_expires_at < ? LIMIT 1",
                (cutoff,),
            )
            if cur.fetchone() is None:
                return 0
        with self._attempt_transaction() as cur:
            skipped = self._skip_interrupted(cur, "AND lease_expires_at < ?", (cutoff,), now)
            cur.execute(
                "UPDATE auto_review_requests SET state = 'queued', "
                "verify_pending_post = CASE WHEN posted_review_id = 'pending' "
                "THEN 1 ELSE verify_pending_post END, posted_review_id = '', error_code = '', "
                "error_message = '', interrupt_count = interrupt_count + 1, "
                "lease_owner = '', lease_expires_at = 0, started_at = 0, finished_at = 0, "
                "updated_at = ? WHERE state = 'running' AND posted_review_id IN ('', 'pending') "
                "AND interrupt_count + 1 < ? AND lease_expires_at < ?",
                (now, MAX_INTERRUPTIONS, cutoff),
            )
            requeued = int(cur.rowcount)
            if requeued:
                self._end_attempts(cur, now, "lease_expired")
        self._log_finished(skipped)
        return requeued

    def supersede_predecessors(self, current: AutoReviewRequest) -> None:
        """Stop older runs of this role after GitHub confirms the replacement head.

        This leaves durable decision findings available to the replacement review.
        A specific-head request or a GitHub write that might have landed still
        has a reader. Keep its lease and let its existing recovery path settle it.
        """
        now = time.time()
        stopped = []
        with self._queue_transaction(current.owner, current.repo, current.pr_number) as cur:
            state, run = self._lock_run(cur, current.id)
            if state != "running" or run != current.run_id:
                return
            cur.execute(
                "SELECT value FROM settings WHERE key = ?",
                (
                    _restored_head_key(
                        current.platform,
                        current.owner,
                        current.repo,
                        current.pr_number,
                        current.role,
                    ),
                ),
            )
            if restoration := cur.fetchone():
                restored = json.loads(restoration[0])
                # Any overlapping head from before the force-push may have
                # read GitHub while it was current.
                if (
                    restored["head"] != current.head_sha
                    and restored["event_at"] > current.created_at
                ):
                    return
            where = (
                "platform = ? AND owner = ? AND repo = ? AND pr_number = ? AND role = ? "
                "AND created_at < ? AND state = 'running' AND posted_review_id = '' "
                "AND verify_pending_post = 0 AND retry_result_json = '' "
                "AND NOT EXISTS (SELECT 1 FROM review_deliveries d "
                "WHERE d.request_id = auto_review_requests.id)"
            )
            key = (
                current.platform,
                current.owner,
                current.repo,
                current.pr_number,
                current.role,
                current.created_at,
            )
            cur.execute(f"SELECT id FROM auto_review_requests WHERE {where}", key)
            for (request_id,) in cur.fetchall():
                cur.execute(
                    "UPDATE auto_review_requests SET state = 'superseded', lease_owner = '', "
                    "lease_expires_at = 0, error_code = ?, error_message = ?, "
                    f"finished_at = ?, updated_at = ? WHERE id = ? AND {where}",
                    (NEWER_HEAD_CODE, current.head_sha, now, now, request_id, *key),
                )
                if cur.rowcount == 1:
                    stopped.append(str(request_id))
                    self._end_attempts(cur, now, "superseded", request_id)
        # The canceled runner flushes its usage in its own cleanup.
        self._log_finished(tuple(stopped), publish_usage=False)

    def advance(self, request_id: str, head_sha: str) -> AutoReviewRequest | None:
        """Atomically transfer the active lease to an already-enqueued newer head.

        That head can be an older commit that is current again. Its earlier retries
        after an unreadable answer do not count.
        """
        request = self.get(request_id)
        if request is None:
            return None
        now = time.time()
        run_id = _new_run_id()
        lock = "" if self._db._backend == "sqlite" else " FOR UPDATE"
        with self._queue_transaction(request.owner, request.repo, request.pr_number) as cur:
            cur.execute(
                f"SELECT {_REQUEST_COLUMNS} FROM auto_review_requests WHERE id = ?{lock}",
                (request_id,),
            )
            row = cur.fetchone()
            if not row:
                return None
            old = AutoReviewRequest(*row)
            if old.state != "running" or old.posted_review_id:
                return None
            cur.execute(
                f"SELECT {_REQUEST_COLUMNS} FROM auto_review_requests "
                "WHERE platform = ? AND owner = ? AND repo = ? AND pr_number = ? "
                f"AND head_sha = ? AND role = ? AND state IN ('queued', 'superseded'){lock}",
                (old.platform, old.owner, old.repo, old.pr_number, head_sha, old.role),
            )
            target_row = cur.fetchone()
            if target_row is None:
                return None
            target = AutoReviewRequest(*target_row)
            if self._db._backend == "mysql":
                # MySQL refuses a subquery on the table being updated (error
                # 1093); a self-join states the same "no other queued head".
                cur.execute(
                    "UPDATE auto_review_requests AS target "
                    "LEFT JOIN auto_review_requests AS waiting "
                    "ON waiting.platform = target.platform AND waiting.owner = target.owner "
                    "AND waiting.repo = target.repo AND waiting.pr_number = target.pr_number "
                    "AND waiting.role = target.role AND waiting.head_sha != target.head_sha "
                    "AND waiting.state = 'queued' "
                    "SET target.state = 'running', target.lease_owner = ?, target.run_id = ?, "
                    "target.lease_expires_at = ?, target.started_at = ?, target.updated_at = ?, "
                    "target.finished_at = 0, target.error_code = '', target.error_message = '', "
                    "target.output_retry_count = 0, target.output_retry_since = 0, "
                    "target.output_failed_at = 0 "
                    "WHERE target.platform = ? AND target.owner = ? AND target.repo = ? "
                    "AND target.pr_number = ? AND target.head_sha = ? AND target.role = ? "
                    "AND target.state IN ('queued', 'superseded') AND waiting.id IS NULL",
                    (
                        old.lease_owner,
                        run_id,
                        old.lease_expires_at,
                        now,
                        now,
                        old.platform,
                        old.owner,
                        old.repo,
                        old.pr_number,
                        head_sha,
                        old.role,
                    ),
                )
            else:
                cur.execute(
                    "UPDATE auto_review_requests SET state = 'running', lease_owner = ?, "  # noqa: S608
                    "run_id = ?, lease_expires_at = ?, started_at = ?, updated_at = ?, "
                    "finished_at = 0, error_code = '', error_message = '', "
                    "output_retry_count = 0, output_retry_since = 0, output_failed_at = 0 "
                    "WHERE platform = ? AND owner = ? AND repo = ? AND pr_number = ? "
                    "AND head_sha = ? AND role = ? AND state IN ('queued', 'superseded') "
                    "AND NOT EXISTS (SELECT 1 FROM auto_review_requests AS waiting "
                    "WHERE waiting.platform = auto_review_requests.platform "
                    "AND waiting.owner = auto_review_requests.owner "
                    "AND waiting.repo = auto_review_requests.repo "
                    "AND waiting.pr_number = auto_review_requests.pr_number "
                    "AND waiting.role = auto_review_requests.role "
                    "AND waiting.head_sha != auto_review_requests.head_sha "
                    "AND waiting.state = 'queued')",
                    (
                        old.lease_owner,
                        run_id,
                        old.lease_expires_at,
                        now,
                        now,
                        old.platform,
                        old.owner,
                        old.repo,
                        old.pr_number,
                        head_sha,
                        old.role,
                    ),
                )
            if cur.rowcount != 1:
                return None
            cur.execute(
                "UPDATE auto_review_requests SET state = 'superseded', lease_owner = '', "
                "lease_expires_at = 0, error_code = ?, error_message = ?, "
                "finished_at = ?, updated_at = ? WHERE id = ?",
                (NEWER_HEAD_CODE, head_sha, now, now, request_id),
            )
            self._start_attempt(cur, target, now=now)
            self._end_attempts(cur, now, "superseded", request_id)
        self._log_finished((request_id,), publish_usage=False)
        return self.get_by_head(
            old.owner, old.repo, old.pr_number, head_sha, old.platform, role=old.role
        )

    def supersede_queued_except(
        self, req: AutoReviewRequest, live_head_sha: str, *, checked_at: float
    ) -> None:
        """Discard delayed webhook heads after a live GitHub head check."""
        now = time.time()
        with self._cursor() as cur:
            cur.execute(
                "UPDATE auto_review_requests SET state = 'superseded', lease_owner = '', "  # noqa: S608
                "lease_expires_at = 0, error_code = ?, error_message = ?, "
                "finished_at = ?, updated_at = ? "
                "WHERE platform = ? AND owner = ? AND repo = ? AND pr_number = ? "
                "AND role = ? AND state = 'queued' AND head_sha != ? AND created_at <= ?",
                (
                    NEWER_HEAD_CODE,
                    live_head_sha,
                    now,
                    now,
                    req.platform,
                    req.owner,
                    req.repo,
                    req.pr_number,
                    req.role,
                    live_head_sha,
                    checked_at,
                ),
            )

    def supersede_running(self, req: AutoReviewRequest, replacement: str = "") -> None:
        """Release a retry's lease when GitHub already reports a newer head."""
        now = time.time()
        with self._attempt_transaction() as cur:
            cur.execute(
                "UPDATE auto_review_requests SET state = 'superseded', lease_owner = '', "
                "lease_expires_at = 0, error_code = ?, error_message = ?, "
                "finished_at = ?, updated_at = ? "
                "WHERE id = ? AND state = 'running' AND lease_owner = ? AND posted_review_id = ''",
                (
                    NEWER_HEAD_CODE if replacement else "",
                    replacement,
                    now,
                    now,
                    req.id,
                    req.lease_owner,
                ),
            )
            stopped = cur.rowcount == 1
            if stopped:
                self._end_attempts(cur, now, "superseded", req.id)
        if stopped:
            self._log_finished((req.id,), publish_usage=False)

    def retry_seat_failure(self, req: AutoReviewRequest, reason: str) -> None:
        """Defer a failed seat attempt under its current lease, or record exhaustion."""
        if req.seat_retry_count >= len(SEAT_RETRY_DELAYS):
            self.mark_skipped(
                req.id,
                SEAT_RETRY_EXHAUSTED_CODE,
                reason,
                lease_owner=req.lease_owner,
                unposted_only=True,
            )
            return
        now = time.time()
        with self._attempt_transaction() as cur:
            cur.execute(
                "UPDATE auto_review_requests SET state = 'queued', "
                "seat_retry_count = seat_retry_count + 1, error_code = ?, error_message = ?, "
                "lease_owner = '', lease_expires_at = 0, started_at = 0, finished_at = 0, "
                "retry_result_json = '', verify_pending_post = 0, "
                "post_attempts = 0, post_retry_since = 0, "
                "retry_at = ?, updated_at = ? WHERE id = ? AND state = 'running' "
                "AND posted_review_id = '' AND lease_owner = ? AND seat_retry_count = ?",
                (
                    PROVIDER_ERROR_CODE,
                    reason[:1000],
                    now + SEAT_RETRY_DELAYS[req.seat_retry_count],
                    now,
                    req.id,
                    req.lease_owner,
                    req.seat_retry_count,
                ),
            )
            if cur.rowcount == 1:
                self._end_attempts(cur, now, PROVIDER_ERROR_CODE, req.id)

    def output_retries_ended(self, req: AutoReviewRequest) -> bool:
        """True when a queued retry came too late to run.

        A head with a finished review, or one that may be posted, is not a new attempt.
        """
        return bool(
            req.output_retry_count
            and not req.retry_result_json
            and not req.verify_pending_post
            and req.output_retry_since < time.time() - OUTPUT_RETRY_WINDOW_SECONDS
        )

    def retry_invalid_output(
        self, req: AutoReviewRequest, reason: str, *, code: str = REVIEW_OUTPUT_INVALID_CODE
    ) -> bool:
        """Queue a gate review again after an answer that could not be read.

        Later failures of the same review that can clear by themselves use this
        schedule too, so an outage does not end the retries early. ``code`` names this
        failure and must be in ``RETRYABLE_SKIP_CODES``. False when the window has
        ended and the head is skipped, or when ``req`` is not the current run.
        ``verify_pending_post`` stays, because only the next post checks GitHub for a
        review that an earlier run may have posted.
        """
        now = time.time()
        since = req.output_retry_since or now
        delay = OUTPUT_RETRY_DELAYS[min(req.output_retry_count, len(OUTPUT_RETRY_DELAYS) - 1)]
        if now + delay > since + OUTPUT_RETRY_WINDOW_SECONDS:
            self.mark_skipped(
                req.id,
                code,
                reason,
                lease_owner=req.lease_owner,
                unposted_only=True,
                run_id=req.run_id,
            )
            return False
        with self._attempt_transaction() as cur:
            cur.execute(
                "UPDATE auto_review_requests SET state = 'queued', "
                "output_retry_count = output_retry_count + 1, output_retry_since = ?, "
                "output_failed_at = ?, "
                "error_code = ?, error_message = ?, "
                "lease_owner = '', lease_expires_at = 0, started_at = 0, finished_at = 0, "
                "retry_result_json = '', post_attempts = 0, post_retry_since = 0, "
                "retry_at = ?, updated_at = ? WHERE id = ? AND state = 'running' "
                "AND posted_review_id = '' AND lease_owner = ? AND run_id = ?",
                (
                    since,
                    now,
                    code,
                    reason[:1000],
                    now + delay,
                    now,
                    req.id,
                    req.lease_owner,
                    req.run_id,
                ),
            )
            queued = cur.rowcount == 1
            if queued:
                self._end_attempts(cur, now, code, req.id)
        if queued:
            logger.warning(
                "auto review retry after %s request=%s head=%s retry=%d retry_in=%.0fs",
                code,
                req.id,
                req.head_sha,
                req.output_retry_count + 1,
                delay,
            )
        return queued

    def defer_recovery(
        self, request_id: str, *, retry_at: float, code: str, message: str, lease_owner: str
    ) -> bool:
        """Queue a recovering head again when GitHub could not be read.

        The saved review and the pending-post check stay as they are, so the
        next attempt still verifies the GitHub outcome before any write. The
        attempt counts toward the transient post retry window.
        """
        now = time.time()
        with self._attempt_transaction() as cur:
            cur.execute(
                "UPDATE auto_review_requests SET state = 'queued', "
                "error_code = ?, error_message = ?, lease_owner = '', lease_expires_at = 0, "
                "started_at = 0, finished_at = 0, updated_at = ?, "
                "post_attempts = post_attempts + 1, "
                "post_retry_since = CASE WHEN post_retry_since > 0 "
                "THEN post_retry_since ELSE ? END, retry_at = ? "
                "WHERE id = ? AND state = 'running' AND posted_review_id = '' "
                "AND lease_owner = ?",
                (code, message[:1000], now, now, retry_at, request_id, lease_owner),
            )
            deferred = cur.rowcount == 1
            if deferred:
                self._end_attempts(cur, now, code, request_id)
            return deferred

    def expire_pending_lease(self, request_id: str, lease_owner: str) -> bool:
        """Let the expired-lease sweep verify a reservation its worker has left.

        Call only after the worker's heartbeat has stopped and no write is in
        flight. The row stays running with its ``pending`` reservation.
        """
        now = time.time()
        with self._cursor() as cur:
            cur.execute(
                "UPDATE auto_review_requests SET lease_expires_at = ?, updated_at = ? "
                "WHERE id = ? AND state = 'running' AND posted_review_id = 'pending' "
                "AND lease_owner = ? AND lease_expires_at > ?",
                (now, now, request_id, lease_owner, now),
            )
            return cur.rowcount == 1

    def cancel_post(self, request_id: str, *, lease_owner: str | None = None) -> None:
        """Release the reservation when GitHub reports a newer head before writing."""
        with self._cursor() as cur:
            cur.execute(
                "UPDATE auto_review_requests SET posted_review_id = '' "
                "WHERE id = ? AND state = 'running' AND posted_review_id = 'pending' "
                "AND lease_owner = COALESCE(?, lease_owner)",
                (request_id, lease_owner),
            )

    def begin_post(
        self, request_id: str, *, result_json: str = "", lease_owner: str | None = None
    ) -> bool:
        """True when this running head may post. A second caller loses."""
        now = time.time()
        with self._cursor() as cur:
            if self._db._backend == "mysql":
                # Self-join instead of a same-table subquery (MySQL error 1093).
                cur.execute(
                    "UPDATE auto_review_requests AS target "
                    "LEFT JOIN auto_review_requests AS newer "
                    "ON newer.platform = target.platform AND newer.owner = target.owner "
                    "AND newer.repo = target.repo AND newer.pr_number = target.pr_number "
                    "AND newer.role = target.role AND newer.state = 'queued' "
                    "SET target.posted_review_id = 'pending', target.updated_at = ?, "
                    "target.retry_result_json = ? "
                    "WHERE target.id = ? AND target.state = 'running' "
                    "AND target.lease_owner = COALESCE(?, target.lease_owner) "
                    "AND target.posted_review_id = '' AND newer.id IS NULL",
                    (now, result_json, request_id, lease_owner),
                )
                return cur.rowcount == 1
            cur.execute(
                "UPDATE auto_review_requests SET posted_review_id = 'pending', updated_at = ?, "  # noqa: S608
                "retry_result_json = ? "
                "WHERE id = ? AND state = 'running' AND posted_review_id = '' "
                "AND lease_owner = COALESCE(?, lease_owner) "
                "AND NOT EXISTS (SELECT 1 FROM auto_review_requests AS newer "
                "WHERE newer.platform = auto_review_requests.platform "
                "AND newer.owner = auto_review_requests.owner "
                "AND newer.repo = auto_review_requests.repo "
                "AND newer.pr_number = auto_review_requests.pr_number "
                "AND newer.role = auto_review_requests.role AND newer.state = 'queued')",
                (now, result_json, request_id, lease_owner),
            )
            return cur.rowcount == 1

    def mark_posted(
        self,
        request_id: str,
        review_id: int,
        routing: dict[str, Any] | None = None,
        confidence: int = 0,
        *,
        lease_owner: str | None = None,
        required_check_incomplete: bool = False,
    ) -> bool:
        now = time.time()
        with self._attempt_transaction() as cur:
            cur.execute(
                "UPDATE auto_review_requests SET state = 'posted', posted_review_id = ?, "
                "error_code = '', error_message = '', lease_owner = '', lease_expires_at = 0, "
                "finished_at = ?, updated_at = ?, reviewer_routing_json = ?, "
                "retry_at = 0, retry_result_json = '', verify_pending_post = 0, posted_confidence = ?, "
                "required_check_incomplete = ? "
                "WHERE id = ? AND state = 'running' AND posted_review_id = 'pending' "
                "AND lease_owner = COALESCE(?, lease_owner)",
                (
                    str(review_id),
                    now,
                    now,
                    json.dumps(routing) if routing else "",
                    int(confidence),
                    int(required_check_incomplete),
                    request_id,
                    lease_owner,
                ),
            )
            posted = cur.rowcount == 1
            if posted:
                self._end_attempts(cur, now, "posted", request_id)
        if posted:
            self._log_finished((request_id,))
        return posted

    def mark_skipped(
        self,
        request_id: str,
        code: str,
        message: str,
        *,
        lease_owner: str | None = None,
        unposted_only: bool = False,
        run_id: str | None = None,
    ) -> bool:
        """Terminal skip. Does not overwrite superseded or posted heads.

        ``run_id`` limits it to that run, for a caller that may have lost the review.
        """
        now = time.time()
        with self._attempt_transaction() as cur:
            cur.execute(
                "UPDATE auto_review_requests SET state = 'skipped', posted_review_id = '', "
                "error_code = ?, error_message = ?, lease_owner = '', lease_expires_at = 0, "
                "retry_at = 0, retry_result_json = '', "
                "finished_at = ?, updated_at = ? WHERE id = ? AND state = 'running' "
                "AND lease_owner = COALESCE(?, lease_owner) AND run_id = COALESCE(?, run_id) "
                "AND (? = 0 OR posted_review_id = '')",
                (
                    code,
                    message[:1000],
                    now,
                    now,
                    request_id,
                    lease_owner,
                    run_id,
                    int(unposted_only),
                ),
            )
            skipped = cur.rowcount == 1
            if skipped:
                self._end_attempts(cur, now, code or "skipped", request_id)
        if skipped:
            self._log_finished((request_id,))
        return skipped

    def defer_post(
        self,
        request_id: str,
        *,
        retry_at: float,
        result_json: str,
        code: str,
        message: str,
        lease_owner: str | None = None,
    ) -> bool:
        """Queue a head whose GitHub write failed transiently, for a later retry.

        Only a running head holding the ``pending`` reservation moves. The
        reservation is released, so the retry does not stop as
        ``post_reservation_unknown``. The interruption count is unchanged:
        a GitHub outage is not this head stopping the service. The first
        deferral starts the retry window.
        """
        now = time.time()
        with self._attempt_transaction() as cur:
            cur.execute(
                "UPDATE auto_review_requests SET state = 'queued', posted_review_id = '', "
                "error_code = ?, error_message = ?, lease_owner = '', lease_expires_at = 0, "
                "started_at = 0, finished_at = 0, updated_at = ?, "
                "post_attempts = post_attempts + 1, "
                "post_retry_since = CASE WHEN post_retry_since > 0 "
                "THEN post_retry_since ELSE ? END, "
                "retry_at = ?, retry_result_json = ? "
                "WHERE id = ? AND state = 'running' AND posted_review_id = 'pending' "
                "AND lease_owner = COALESCE(?, lease_owner)",
                (code, message[:1000], now, now, retry_at, result_json, request_id, lease_owner),
            )
            deferred = cur.rowcount == 1
            if deferred:
                self._end_attempts(cur, now, code, request_id)
            return deferred

    def create_work(
        self,
        request_id: str,
        *,
        prompt: str,
        model: str,
        timeout_seconds: int,
        conversation_id: str = "",
        close: bool = False,
        priority: str = "review",
        open_key: str = "",
        run_id: str = "",
        stage: str = "",
    ) -> str:
        """Queue one seat call. A body the relay would refuse is stored as failed.

        ``open_key`` names its question, so the request's next run can take it over.
        With ``run_id``, stores nothing and returns "" once that run lost the review.
        """
        work_id = "aw_" + uuid.uuid4().hex
        now = time.time()
        work = AutoReviewWork(
            id=work_id,
            request_id=request_id,
            state="pending",
            prompt=prompt,
            model=model,
            timeout_seconds=timeout_seconds,
            conversation_id=conversation_id,
            close=1 if close else 0,
            priority=priority or "review",
            created_at=now,
            deadline_at=now + timeout_seconds,
            text="",
            actual_model="",
            error_code="",
            conversation_json="",
            failure_reason="",
            model_resolution_json="",
            stage=stage,
        )
        if work.oversized():
            work.state, work.prompt, work.error_code = "failed", "", PROMPT_TOO_LARGE_CODE
        with self._cursor() as cur:
            if not request_id:
                cur.execute(
                    "DELETE FROM auto_review_work WHERE request_id = '' AND ("
                    "(state <> 'answered' AND deadline_at < ?) OR deadline_at < ?)",
                    (now - WORK_LEASE_SECONDS, now - LATE_ANSWER_KEEP_SECONDS),
                )
            if run_id:
                state, active_run = self._lock_run(cur, request_id)
                if active_run != run_id or (
                    state != "running" and not (close and state == "superseded")
                ):
                    return ""
            cur.execute(
                f"INSERT INTO auto_review_work ({_WORK_COLUMNS}, open_key) VALUES "
                "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (*astuple(work), open_key),
            )
        return work_id

    def delete_standalone_work(self, work_id: str) -> None:
        with self._cursor() as cur:
            cur.execute("DELETE FROM auto_review_work WHERE id = ? AND request_id = ''", (work_id,))

    def take_late_answer(self, prompt: str, model: str) -> AutoReviewWork | None:
        """Claim and delete a standalone answer that arrived after its caller left.

        A decision write stops waiting before a slow worker answers. Its call
        stays open until its own deadline, so the answer is kept. The next
        caller with the same prompt and model takes it instead of asking again.
        The prompt carries both statements, so an edited record never matches.
        """
        with self._cursor() as cur:
            cur.execute(
                f"SELECT {_WORK_COLUMNS} FROM auto_review_work WHERE request_id = '' "
                "AND state = 'answered' AND close = 0 AND deadline_at < ? "
                "AND model = ? AND prompt = ? ORDER BY created_at DESC, id LIMIT 1",
                (time.time() - LATE_ANSWER_GRACE_SECONDS, model, prompt),
            )
            row = cur.fetchone()
            if row is None:
                return None
            work = AutoReviewWork(*row)
            cur.execute(
                "DELETE FROM auto_review_work WHERE id = ? AND request_id = '' "
                "AND state = 'answered'",
                (work.id,),
            )
            return work if cur.rowcount == 1 else None

    def work_for_request(self, request_id: str) -> list[AutoReviewWork]:
        """Seat calls for one head, oldest first."""
        with self._cursor() as cur:
            cur.execute(
                f"SELECT {_WORK_COLUMNS} FROM auto_review_work WHERE request_id = ? "
                "ORDER BY created_at, id",
                (request_id,),
            )
            rows = cur.fetchall()
        return [AutoReviewWork(*row) for row in rows]

    def _lock_run(self, cur: Any, request_id: str) -> tuple[str, str]:
        """The state and newest run of a review, which no claim changes until commit.

        Lock calls first and the review last, as ``answer_work`` does.
        """
        lock = "" if self._db._backend == "sqlite" else " FOR UPDATE"
        cur.execute(
            f"SELECT state, run_id FROM auto_review_requests WHERE id = ?{lock}",  # noqa: S608
            (request_id,),
        )
        row = cur.fetchone()
        return (str(row[0]), str(row[1])) if row else ("", "")

    def _lock_call(self, cur: Any, work_id: str) -> str:
        """Lock one call and return its review's id."""
        lock = "" if self._db._backend == "sqlite" else " FOR UPDATE"
        cur.execute(
            f"SELECT request_id FROM auto_review_work WHERE id = ?{lock}",  # noqa: S608
            (work_id,),
        )
        row = cur.fetchone()
        return str(row[0]) if row else ""

    def keep_answer(self, work_id: str, key: str, run_id: str) -> None:
        """Let the next run of this request use an answer the review accepted.

        The call stops being open in the same step, so an interruption leaves
        the next run either the open call or the saved answer. Only the newest
        run can do this, also while the review waits for the next one.
        """
        with self._cursor() as cur:
            _state, newest = self._lock_run(cur, self._lock_call(cur, work_id))
            if newest != run_id:
                return
            cur.execute(
                "UPDATE auto_review_work SET replay_key = ?, open_key = '' "
                "WHERE id = ? AND request_id <> '' AND state = 'answered' AND close = 0",
                (key, work_id),
            )

    def kept_answers(self, request_id: str) -> list[tuple[str, str, str]]:
        """(key, text, model) of each answer this request may use again, oldest first."""
        with self._cursor() as cur:
            cur.execute(
                "SELECT replay_key, text, actual_model FROM auto_review_work "
                "WHERE request_id = ? AND request_id <> '' AND state = 'answered' "
                "AND close = 0 AND replay_key <> '' ORDER BY created_at, id",
                (request_id,),
            )
            return [(str(key), str(text), str(model)) for key, text, model in cur.fetchall()]

    def open_calls(
        self, request_id: str
    ) -> tuple[list[tuple[str, str, str, bool, bool]], list[str]]:
        """What an interrupted run of this request asked and never used.

        First the calls to take over, oldest first: (key, work id, conversation
        id, whether that conversation had an earlier turn, whether a worker was
        given a close of it). A worker still answers each one, or its answer came
        after the run ended. Then the keys of the calls that nobody answers any
        more, which ``claim_next`` closed.
        """
        with self._cursor() as cur:
            cur.execute(
                "SELECT open_key, id, conversation_id, state FROM auto_review_work "
                "WHERE request_id = ? AND request_id <> '' AND close = 0 "
                "ORDER BY created_at, id",
                (request_id,),
            )
            rows = [tuple(str(value) for value in row) for row in cur.fetchall()]
            # A worker acts on a close it was given, also after the row has expired.
            cur.execute(
                "SELECT DISTINCT conversation_id FROM auto_review_work "
                "WHERE request_id = ? AND close = 1 AND claim_id <> ''",
                (request_id,),
            )
            closed = {str(row[0]) for row in cur.fetchall()}
        live: list[tuple[str, str, str, bool, bool]] = []
        lost: list[str] = []
        answered: set[str] = set()  # conversations with an answered turn so far
        for key, work_id, conversation, state in rows:
            if key and state in ("pending", "answered"):
                live.append(
                    (key, work_id, conversation, conversation in answered, conversation in closed)
                )
            elif key and state in ("expired", "failed"):
                lost.append(key)
            if conversation and state == "answered":
                answered.add(conversation)
        return live, lost

    def set_open_key(self, work_id: str, open_key: str, run_id: str) -> None:
        """Name the question a later run can take this call over for. "" is none.

        Only the newest run can. It ends an open call only while it has the
        review, and can open the call again while the review waits.
        """
        with self._cursor() as cur:
            state, newest = self._lock_run(cur, self._lock_call(cur, work_id))
            if newest != run_id or (not open_key and state != "running"):
                return
            cur.execute(
                "UPDATE auto_review_work SET open_key = ? WHERE id = ? AND replay_key = ''",
                (open_key, work_id),
            )

    def drop_calls(self, request_id: str, run_id: str, work_ids: list[str]) -> bool:
        """End calls this run did not take over. False when it lost the review.

        No later run takes them over, answered or not. While the review waits or
        a newer run has it, the calls stay, because that run can need them.
        """
        with self._cursor() as cur:
            owned = [
                work_id
                for work_id in sorted(work_ids)
                if self._lock_call(cur, work_id) == request_id
            ]
            state, newest = self._lock_run(cur, request_id)
            if newest != run_id or state == "queued":
                return False
            for work_id in owned:
                cur.execute(
                    "UPDATE auto_review_work SET state = 'expired' "
                    "WHERE id = ? AND state = 'pending'",
                    (work_id,),
                )
                cur.execute(
                    "UPDATE auto_review_work SET open_key = '' WHERE id = ? AND state = 'answered'",
                    (work_id,),
                )
            return state == "running"

    def release_worker(self, worker: str) -> None:
        """Give up the calls and reviews of a worker that has stopped for good."""
        with self._cursor() as cur:
            cur.execute(
                "UPDATE auto_review_work SET claim_owner = '', claim_expires_at = 0, "
                "claim_id = ? WHERE state = 'pending' AND claim_owner = ?",
                (_released_claim(), worker),
            )
            cur.execute("DELETE FROM auto_review_workers WHERE id = ?", (worker,))

    def get_work(self, work_id: str) -> AutoReviewWork | None:
        with self._cursor() as cur:
            cur.execute(
                f"SELECT {_WORK_COLUMNS} FROM auto_review_work WHERE id = ?",
                (work_id,),
            )
            row = cur.fetchone()
        return AutoReviewWork(*row) if row else None

    def superseded_work(self, worker: str, active: tuple[str, ...]) -> list[str]:
        """Return held calls the worker can cancel, in a header-sized batch."""
        if not active:
            return []
        with self._cursor() as cur:
            cur.execute(
                "SELECT w.id FROM auto_review_work w "
                f"JOIN {_REQUEST_HISTORY} r ON r.id = w.request_id "
                "WHERE w.claim_owner = ? AND w.close = 0 "
                "AND r.state = 'superseded' AND r.error_code = ? "
                f"AND w.id IN ({','.join('?' for _ in active)}) LIMIT 32",
                (worker or LEGACY_WORKER, NEWER_HEAD_CODE, *active),
            )
            return [str(work_id) for (work_id,) in cur.fetchall()]

    def next_pending(self, exclude: tuple[str, ...] = ()) -> AutoReviewWork | None:
        """Oldest claimable seat call."""
        exclusions = ""
        if exclude:
            exclusions = "AND id NOT IN (" + ",".join("?" for _ in exclude) + ") "
        with self._cursor() as cur:
            cur.execute(
                f"SELECT {_WORK_COLUMNS} FROM auto_review_work WHERE state = 'pending' "
                f"AND deadline_at >= ? AND {_WORK_CLAIMABLE}"
                + exclusions
                + "ORDER BY created_at, id LIMIT 1",
                (time.time(), *exclude),
            )
            row = cur.fetchone()
        return AutoReviewWork(*row) if row else None

    def end_import_turn(self, turn: str) -> None:
        """Let an overdue import go first again, unless a newer import took the turn."""
        with self._cursor() as cur:
            cur.execute(
                "UPDATE settings SET value = '' WHERE key = ? AND value = ?",
                (IMPORT_TURN_SETTING, turn),
            )

    def claim_work(
        self,
        worker: str,
        exclude: tuple[str, ...] = (),
        *,
        lease_seconds: float = WORK_LEASE_SECONDS,
        now: float | None = None,
        claim: bool = True,
        only_conversations: tuple[str, ...] | None = None,
        pool: ReviewPool | None = None,
    ) -> AutoReviewWork | None:
        """Claim the next seat call this worker may run, or return None.

        The first worker to claim a call owns it until it answers or its
        lease lapses. A poll renews the caller's leases on the ids in
        ``exclude``, so a worker that keeps polling keeps its calls. A call
        this worker already owns but does not list is offered to it again,
        which covers a worker that lost its in-flight list.

        The first worker to claim any call of a head also gets that head's
        later calls while it keeps polling, because a kept conversation lives
        in that worker's router process. Once it has not polled for one lease
        the head is open to any worker. ``claim=False`` only renews the leases
        in ``exclude``; it does not count as polling for head affinity.

        ``only_conversations`` is set by a worker with no room for another
        review process. It is offered closes, standalone calls and the next
        turns of those conversations. Every other call stays unclaimed.

        ``pool`` applies the worker pool's rules: a review that no live worker
        has goes to the workstation the pool chooses, so this worker may be
        offered nothing while calls wait. Without it, whoever asks first gets
        the call. A personal workstation's leases are renewed only for reviews
        it may still run; the others are released.

        A kept conversation lives on the workstation that ran its last turn. Its
        next turn fails here as ``lost_context`` when another worker would get
        it, and the review opens a new conversation with the whole transcript.

        A call too large for the relay fails here, and the next one is offered.
        """
        worker = worker or LEGACY_WORKER
        current = time.time() if now is None else now
        exclusions = ""
        if exclude:
            exclusions = "AND id NOT IN (" + ",".join("?" for _ in exclude) + ") "
        held = only_conversations or ()
        if only_conversations is not None:
            exclusions += "AND (request_id = '' OR close = 1"
            if held:
                exclusions += " OR conversation_id IN (" + ",".join("?" for _ in held) + ")"
            exclusions += ") "
        if pool is not None and pool.personal and exclude:
            self.release_barred(worker, pool, exclude)
        with self._cursor() as cur:
            # Only a claiming poll keeps head affinity. A paused worker that
            # only renews its calls in flight lets its heads open after a lease.
            if claim:
                # The pool chooses only workers that would take a new review now.
                open_at = current if only_conversations is None else 0
                workstation = pool.workstation_id if pool else ""
                cur.execute(
                    "INSERT INTO auto_review_workers (id, seen_at, workstation, open_at) "
                    "VALUES (?, ?, ?, ?) ON CONFLICT (id) DO UPDATE SET "
                    "seen_at = excluded.seen_at, workstation = excluded.workstation, "
                    "open_at = excluded.open_at",
                    (worker, current, workstation, open_at),
                )
            else:
                # It takes nothing new, so the pool must not wait for it.
                cur.execute("UPDATE auto_review_workers SET open_at = 0 WHERE id = ?", (worker,))
            if exclude:
                cur.execute(
                    "UPDATE auto_review_work SET claim_expires_at = ? "  # noqa: S608
                    "WHERE state = 'pending' AND claim_owner = ? AND id IN ("
                    + ",".join("?" for _ in exclude)
                    + ")",
                    (current + lease_seconds, worker, *exclude),
                )
        placed: dict[str, bool] = {}
        candidates: Iterator[str] | None = None
        handed_back: tuple[Any, ...] = ()
        if claim and pool is not None:
            # Read between the two transactions: the pool reads the registry,
            # which must never wait on this store's connection.
            try:
                placed = self._placed_here(worker, pool, current, lease_seconds, exclude)
            except Exception:
                if pool.personal:
                    raise
                # A registry outage must not stop the dedicated pool's reviews.
                logger.warning("worker pool unavailable; offering the oldest call", exc_info=True)
                pool = None
            else:
                if not placed:
                    return None
                candidates = iter(placed)
                if pool.workstation_id:
                    # Read with the row, so a call handed back since is not taken.
                    exclusions += (
                        "AND NOT EXISTS (SELECT 1 FROM auto_review_handbacks h "
                        "WHERE h.request_id = auto_review_work.request_id "
                        "AND h.workstation = ? AND h.handed_back_at >= ?) "
                    )
                    handed_back = (pool.workstation_id, pool.skip_since())
        with self._cursor() as cur:
            skipped: list[str] = []
            # Failed oversized calls leave the queue, so they use no attempt.
            while claim and len(skipped) < _CLAIM_ATTEMPTS:
                skip, named = "", tuple(skipped)
                if candidates is not None:
                    # One id at a time in queue order: the queue has no length limit.
                    candidate = next(candidates, None)
                    if candidate is None:
                        return None
                    skip, named = "AND id = ? ", (candidate,)
                elif skipped:
                    skip = "AND id NOT IN (" + ",".join("?" for _ in skipped) + ") "
                cur.execute(
                    f"SELECT {_WORK_COLUMNS} FROM auto_review_work WHERE state = 'pending' "  # noqa: S608
                    f"AND deadline_at >= ? AND {_WORK_CLAIMABLE}"
                    "AND (claim_owner = '' OR claim_owner = ? OR claim_expires_at < ?) "
                    "AND NOT EXISTS (SELECT 1 FROM auto_review_seat_owners o "
                    "JOIN auto_review_workers w ON w.id = o.worker "
                    "WHERE o.request_id = auto_review_work.request_id AND o.worker <> ? "
                    "AND w.seen_at >= ?) " + exclusions + skip + _WORK_QUEUE_ORDER + " LIMIT 1",
                    (
                        current,
                        worker,
                        current,
                        worker,
                        current - lease_seconds,
                        *exclude,
                        *held,
                        *handed_back,
                        *named,
                    ),
                )
                row = cur.fetchone()
                if row is None:
                    if candidates is not None:
                        continue
                    return None
                work = AutoReviewWork(*row)
                if work.oversized():
                    # Queued by a release without the size check in ``create_work``.
                    cur.execute(
                        "UPDATE auto_review_work SET state = 'failed', prompt = '', "
                        "error_code = ? WHERE id = ? AND state = 'pending'",
                        (PROMPT_TOO_LARGE_CODE, work.id),
                    )
                    if cur.rowcount != 1:
                        skipped.append(work.id)
                    continue
                if self._conversation_moved(cur, work, worker):
                    cur.execute(
                        "UPDATE auto_review_work SET state = 'failed', error_code = ? "
                        "WHERE id = ? AND state = 'pending' AND claim_id = ?",
                        (LOST_CONTEXT_CODE, work.id, work.claim_id),
                    )
                    if cur.rowcount != 1:
                        skipped.append(work.id)
                    continue
                # The conditional write is the claim. A racing worker's write
                # changes no row, and that worker moves to the next call.
                # A standalone call (a conflict judgment) must be claimed inside
                # its admission window, ``timeout_seconds`` from creation. A
                # claim made in that window gives the worker the full
                # ``timeout_seconds`` from the claim to answer, so time spent
                # queued never eats into the model turn. A takeover after the
                # admission window keeps the deadline it has, which bounds
                # every call at twice its timeout.
                # A review call whose deadline was moved waited for room or was
                # handed back. It gets its full time too, unless this claim
                # takes it over from a worker that had it. The deadline is set
                # first: MySQL reads columns assigned earlier as already changed.
                # A changed claim id means the call was claimed or handed back
                # since it was read.
                claim_id = "ac_" + uuid.uuid4().hex
                cur.execute(
                    "UPDATE auto_review_work SET "
                    "deadline_at = CASE WHEN request_id = '' "
                    "AND created_at + timeout_seconds >= ? "
                    "AND deadline_at < ? + timeout_seconds "
                    "THEN ? + timeout_seconds "
                    "WHEN request_id <> '' AND claim_owner = '' "
                    "AND deadline_at > created_at + timeout_seconds AND hand_backs <= ? "
                    "THEN ? + timeout_seconds ELSE deadline_at END, "
                    "claim_owner = ?, claim_expires_at = ?, claim_id = ?, room_wait_until = 0 "
                    "WHERE id = ? AND state = 'pending' AND claim_id = ? "
                    "AND (claim_owner = '' OR claim_owner = ? OR claim_expires_at < ?)",
                    (
                        current,
                        current,
                        current,
                        MAX_FULL_HAND_BACKS,
                        current,
                        worker,
                        current + lease_seconds,
                        claim_id,
                        work.id,
                        work.claim_id,
                        worker,
                        current,
                    ),
                )
                if cur.rowcount != 1:
                    skipped.append(work.id)
                    continue
                first_claim = not work.claim_id
                work.claim_id = claim_id
                if work.request_id and not work.is_close:
                    cur.execute(
                        "INSERT INTO auto_review_seat_owners (request_id, worker) VALUES (?, ?) "
                        "ON CONFLICT (request_id) DO UPDATE SET worker = excluded.worker",
                        (work.request_id, worker),
                    )
                break
            else:
                return None
        if first_claim and work.request_id and not work.is_close:
            queue_metrics.review_call_claimed(time.time() - work.created_at)
        if pool is not None and placed[work.id]:
            pool.started(work.request_id)
        return work

    def _conversation_moved(self, cur: Any, work: AutoReviewWork, worker: str) -> bool:
        """Whether this turn's conversation lives on another worker's machine.

        Shared-token workers can share one relay, so a turn that moves between
        two of them is still sent, and its reply says whether the context was lost.
        """
        if not work.conversation_id or work.is_close or not work.request_id:
            return False
        cur.execute(
            "SELECT claim_owner FROM auto_review_work WHERE request_id = ? "
            "AND conversation_id = ? AND state = 'answered' AND close = 0 "
            "ORDER BY created_at DESC, id DESC LIMIT 1",
            (work.request_id, work.conversation_id),
        )
        row = cur.fetchone()
        last = str(row[0]) if row else ""
        return (
            bool(last)
            and last != worker
            and _WORKSTATION_WORKER
            in (
                last[: len(_WORKSTATION_WORKER)],
                worker[: len(_WORKSTATION_WORKER)],
            )
        )

    def _placed_here(
        self,
        worker: str,
        pool: ReviewPool,
        current: float,
        lease_seconds: float,
        exclude: tuple[str, ...],
    ) -> dict[str, bool]:
        """The waiting calls the pool gives this worker, and which start a review here."""
        alive = current - lease_seconds
        with self._cursor() as cur:
            cur.execute(
                "SELECT auto_review_work.id, auto_review_work.request_id, "  # noqa: S608
                "auto_review_work.close, auto_review_work.model, "
                f"SUBSTR(auto_review_work.prompt, 1, {_PROMPT_HEAD}), "
                "q.platform, q.owner, q.repo, a.author, w.id "
                "FROM auto_review_work "
                "LEFT JOIN auto_review_requests q ON q.id = auto_review_work.request_id "
                "LEFT JOIN auto_review_authors a ON a.request_id = auto_review_work.request_id "
                "LEFT JOIN auto_review_seat_owners o ON o.request_id = auto_review_work.request_id "
                "LEFT JOIN auto_review_workers w ON w.id = o.worker AND w.seen_at >= ? "
                "WHERE auto_review_work.state = 'pending' AND auto_review_work.deadline_at >= ? "
                "AND (auto_review_work.claim_owner = '' OR auto_review_work.claim_owner = ? "
                "OR auto_review_work.claim_expires_at < ?) "
                "AND (w.id IS NULL OR w.id = ?) "
                f"AND {_WORK_CLAIMABLE}" + _WORK_QUEUE_ORDER,
                (alive, current, worker, current, worker),
            )
            calls = [row for row in cur.fetchall() if row[0] not in exclude]
            if not calls:
                return {}
            # Only an unaffiliated review needs the pool-wide ranking. A
            # continuation still loads its own box to check eligibility and room.
            if any(
                request_id and not close and mine is None
                for _, request_id, close, *_, mine in calls
            ):
                cur.execute(
                    "SELECT DISTINCT workstation FROM auto_review_workers WHERE open_at >= ?",
                    (alive,),
                )
                open_workstations = {str(row[0]) for row in cur.fetchall()}
                cur.execute(
                    "SELECT request_id, workstation, handed_back_at FROM auto_review_handbacks"
                )
                handbacks = cur.fetchall()
            else:
                open_workstations, handbacks = set(), []
        pool.load(open_workstations, handbacks)
        here: dict[str, bool] = {}
        barred: set[str] = set()
        waiting: list[str] = []
        for work_id, request_id, close, model, prompt, platform, owner, repo, author, mine in calls:
            repository = f"{owner}/{repo}" if platform == "github" else ""
            if not request_id:
                if not pool.personal:
                    here[work_id] = False
            elif mine is not None:
                if pool.may_continue(repository, author or ""):
                    here[work_id] = False
                else:
                    barred.add(request_id)
            elif close:
                # Its worker is gone, and the conversation with it.
                if not pool.personal:
                    here[work_id] = False
            else:
                prompt = prompt or ""
                if len(prompt) >= _PROMPT_HEAD and router_line_cut(prompt):
                    full = self.get_work(work_id)
                    prompt = full.prompt if full else prompt
                models = prompt_models(prompt, model)
                choice = pool.place(request_id, repository, author or "", models)
                if choice is None:
                    if pool.waits_for_room(repository, author or "", models):
                        waiting.append(work_id)
                elif choice.box.id == pool.workstation_id:
                    here[work_id] = True
        if waiting:
            # The dedicated pool is up and only room is missing, so the wait is
            # no outage. Without these polls the call times out as before.
            with self._cursor() as cur:
                for start in range(0, len(waiting), _IDS_PER_STATEMENT):
                    ids = waiting[start : start + _IDS_PER_STATEMENT]
                    cur.execute(
                        "UPDATE auto_review_work SET "  # noqa: S608
                        "deadline_at = ? + timeout_seconds, room_wait_until = ? "
                        "WHERE state = 'pending' AND claim_owner = '' AND hand_backs < ? "
                        "AND id IN (" + ",".join("?" for _ in ids) + ")",
                        (current, current + lease_seconds, MAX_FULL_HAND_BACKS, *ids),
                    )
        if barred:
            # This box may no longer run these reviews, so another one gets them.
            with self._cursor() as cur:
                for request_id in barred:
                    cur.execute(
                        "DELETE FROM auto_review_seat_owners WHERE request_id = ? AND worker = ?",
                        (request_id, worker),
                    )
        return here

    def set_author(self, request_id: str, author: str) -> None:
        """Save who opened the pull request, which its author's own box may not review."""
        with self._cursor() as cur:
            cur.execute(
                "INSERT INTO auto_review_authors (request_id, author) VALUES (?, ?) "
                "ON CONFLICT (request_id) DO UPDATE SET author = excluded.author",
                (request_id, author),
            )

    def release_barred(self, worker: str, pool: ReviewPool, work_ids: tuple[str, ...]) -> bool:
        """Release this worker's calls whose review its box may no longer run.

        True when there was one. Their reviews are open to other workers.
        """
        held: list[Any] = []
        with self._cursor() as cur:
            for start in range(0, len(work_ids), _IDS_PER_STATEMENT):
                ids = work_ids[start : start + _IDS_PER_STATEMENT]
                cur.execute(
                    "SELECT w.id, w.request_id, w.claim_id, q.platform, q.owner, q.repo, "  # noqa: S608
                    "a.author FROM auto_review_work w "
                    "LEFT JOIN auto_review_requests q ON q.id = w.request_id "
                    "LEFT JOIN auto_review_authors a ON a.request_id = w.request_id "
                    "WHERE w.state = 'pending' AND w.close = 0 AND w.claim_owner = ? "
                    "AND w.id IN (" + ",".join("?" for _ in ids) + ")",
                    (worker, *ids),
                )
                held.extend(cur.fetchall())
        if not held:
            return False
        pool.load()
        barred = [
            (work_id, request_id, claim_id)
            for work_id, request_id, claim_id, platform, owner, repo, author in held
            if not pool.may_continue(
                f"{owner}/{repo}" if platform == "github" else "", author or ""
            )
        ]
        released = False
        with self._cursor() as cur:
            for work_id, request_id, claim_id in barred:
                # Only the claim that was checked. A newer one passed the rules.
                cur.execute(
                    "UPDATE auto_review_work SET claim_owner = '', claim_expires_at = 0, "
                    "claim_id = ? WHERE id = ? AND state = 'pending' AND claim_owner = ? "
                    "AND claim_id = ?",
                    (_released_claim(), work_id, worker, claim_id),
                )
                if cur.rowcount != 1:
                    continue
                released = True
                cur.execute(
                    "DELETE FROM auto_review_seat_owners WHERE request_id = ? AND worker = ?",
                    (request_id, worker),
                )
        return released

    def hand_back_work(
        self,
        work_id: str,
        worker: str,
        claim_id: str,
        workstation: str,
        *,
        now: float | None = None,
    ) -> str:
        """Put a review call this claim holds back in the queue. Returns its review id.

        The call gets its full time again, up to ``MAX_FULL_HAND_BACKS`` times,
        and the review is open to any other worker. The same transaction records
        that ``workstation`` gave it up. It counts as neither a failure nor an
        interruption. "" means this claim is not a live one on a waiting call.
        """
        current = time.time() if now is None else now
        with self._cursor() as cur:
            cur.execute(
                "UPDATE auto_review_work SET deadline_at = CASE WHEN hand_backs < ? "
                "THEN ? + timeout_seconds ELSE deadline_at END, hand_backs = hand_backs + 1, "
                "claim_owner = '', claim_expires_at = 0, claim_id = ? "
                "WHERE id = ? AND state = 'pending' AND claim_owner = ? AND claim_id = ? "
                "AND claim_expires_at >= ? AND deadline_at >= ? "
                f"AND request_id <> '' AND close = 0 AND {_WORK_ANSWERABLE}",
                (
                    MAX_FULL_HAND_BACKS,
                    current,
                    _released_claim(),
                    work_id,
                    worker,
                    claim_id,
                    current,
                    current,
                ),
            )
            if cur.rowcount != 1:
                return ""
            cur.execute("SELECT request_id FROM auto_review_work WHERE id = ?", (work_id,))
            request_id = str(cur.fetchone()[0])
            cur.execute(
                "DELETE FROM auto_review_seat_owners WHERE request_id = ? AND worker = ?",
                (request_id, worker),
            )
            cur.execute(
                "INSERT INTO auto_review_handbacks (request_id, workstation, handed_back_at) "
                "VALUES (?, ?, ?) ON CONFLICT (request_id, workstation) DO UPDATE SET "
                "handed_back_at = excluded.handed_back_at",
                (request_id, workstation, current),
            )
            cur.execute(
                "DELETE FROM auto_review_handbacks WHERE handed_back_at < ?",
                (current - _HAND_BACKS_KEPT_SECONDS,),
            )
        return request_id

    def work_claim(self, work_id: str) -> tuple[str, float] | None:
        """The call's claim owner and lease end, for logs and tests."""
        with self._cursor() as cur:
            cur.execute(
                "SELECT claim_owner, claim_expires_at FROM auto_review_work WHERE id = ?",
                (work_id,),
            )
            row = cur.fetchone()
        return (str(row[0]), float(row[1])) if row else None

    def answer_work(
        self,
        work_id: str,
        *,
        text: str = "",
        actual_model: str = "",
        error_code: str = "",
        failure_reason: object = None,
        conversation: dict[str, Any] | None = None,
        resolution: dict[str, Any] | None = None,
        usage: dict[str, int] | None = None,
        state: str = "",
        worker: str = "",
        claim_id: str | None = None,
    ) -> bool:
        """Record one answer if the item is still pending and in time.

        A review that a restart put back in the queue still takes the answer,
        for its next run. An ended review only takes cleanup acknowledgments.

        "In time" is the deadline the claim set: for a standalone call, the
        claim time plus ``timeout_seconds``. A claimed call takes an answer only
        from the worker that holds the claim. A worker whose lease lapsed and
        was taken over is refused, and so is a second answer to the same call.
        A failed call releases its head, so the retry can go to any worker.
        ``claim_id`` accepts only an answer from that claim, so a result of an
        earlier claim by the same workstation is refused. None skips that check.
        """
        worker = worker or LEGACY_WORKER
        new_state = "failed" if error_code else "answered"
        reason = validated_failure_reason(failure_reason) if error_code else ""
        payload = ""
        if conversation is not None:
            payload = json.dumps(conversation)
        elif state:
            payload = json.dumps({"state": state})
        now_ok = time.time()
        with self._cursor() as cur:
            cur.execute(
                "UPDATE auto_review_work SET state = ?, text = ?, actual_model = ?, "
                "error_code = ?, conversation_json = ?, failure_reason = ?, model_resolution_json = ?, "
                "usage_json = ? WHERE id = ? AND state = 'pending' "
                "AND deadline_at >= ? AND ((claim_owner = '' AND ? = 0) OR claim_owner = ?) "
                "AND (? = 0 OR (claim_id = ? AND claim_id <> '')) "
                f"AND {_WORK_ANSWERABLE}",
                (
                    new_state,
                    text,
                    actual_model,
                    error_code,
                    payload,
                    reason,
                    json.dumps(resolution) if resolution else "",
                    json.dumps(usage) if usage else "",
                    work_id,
                    now_ok,
                    int(claim_id is not None),
                    worker,
                    int(claim_id is not None),
                    claim_id or "",
                ),
            )
            accepted = cur.rowcount == 1
            if accepted and error_code:
                cur.execute(
                    "DELETE FROM auto_review_seat_owners WHERE worker = ? AND request_id = "
                    "(SELECT request_id FROM auto_review_work WHERE id = ? AND close = 0)",
                    (worker, work_id),
                )
            return accepted

    def time_out_work(self, work_id: str) -> bool:
        with self._cursor() as cur:
            cur.execute(
                "UPDATE auto_review_work SET state = 'failed', error_code = 'timeout' "
                "WHERE id = ? AND state = 'pending'",
                (work_id,),
            )
            return cur.rowcount == 1

    def expire_work(self, work_id: str) -> None:
        with self._cursor() as cur:
            cur.execute(
                "UPDATE auto_review_work SET state = 'expired' WHERE id = ? AND state = 'pending'",
                (work_id,),
            )

    # ── required-decision dispositions ──────────────────────

    def record_disposition(
        self,
        *,
        owner: str,
        repo: str,
        pr_number: int,
        head_sha: str,
        base_sha: str,
        role: str,
        finding_key: str,
        status: str,
        platform: str = "github",
        comment_id: int = 0,
        review_id: int = 0,
        installation_id: int = 0,
        earlier_decision_id: str = "",
        body: str = "",
        finding_json: str = "",
        gate_blockers: int = 0,
        gate_warnings: int = 0,
    ) -> bool:
        """Record one required finding. A second record of it changes nothing."""
        now = time.time()
        with self._cursor() as cur:
            cur.execute(
                "INSERT INTO auto_review_dispositions "  # noqa: S608
                f"({_DISPOSITION_COLUMNS}) VALUES "
                "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', '', ?, ?, ?, ?, 0, 0, 0, 0, ?, ?) "
                f"ON CONFLICT ({_DISPOSITION_KEY}) DO NOTHING",
                (
                    "ard_" + uuid.uuid4().hex[:16],
                    platform,
                    owner,
                    repo,
                    int(pr_number),
                    head_sha,
                    base_sha,
                    role,
                    finding_key,
                    int(comment_id),
                    int(review_id),
                    int(installation_id),
                    status,
                    earlier_decision_id,
                    body,
                    finding_json,
                    int(gate_blockers),
                    int(gate_warnings),
                    now,
                    now,
                ),
            )
            return cur.rowcount == 1

    def _dispositions(self, where: str, params: tuple, tail: str = "") -> list[Disposition]:
        with self._cursor() as cur:
            cur.execute(
                f"SELECT {_DISPOSITION_COLUMNS} FROM auto_review_dispositions "  # noqa: S608
                f"WHERE {where} {tail or 'ORDER BY created_at, id'}",
                params,
            )
            rows = cur.fetchall()
        return [Disposition(*row) for row in rows]

    def get_disposition(self, disposition_id: str) -> Disposition | None:
        rows = self._dispositions("id = ?", (disposition_id,))
        return rows[0] if rows else None

    def dispositions_for_head(
        self, owner: str, repo: str, pr_number: int, head_sha: str, *, platform: str = "github"
    ) -> list[Disposition]:
        return self._dispositions(
            "platform = ? AND owner = ? AND repo = ? AND pr_number = ? AND head_sha = ?",
            (platform, owner, repo, int(pr_number), head_sha),
        )

    def dispositions_for_pull(
        self, owner: str, repo: str, pr_number: int, *, platform: str = "github"
    ) -> list[Disposition]:
        """Every required finding recorded on one pull request, oldest first."""
        return self._dispositions(
            "platform = ? AND owner = ? AND repo = ? AND pr_number = ?",
            (platform, owner, repo, int(pr_number)),
        )

    def disposition_by_comment(
        self, owner: str, repo: str, pr_number: int, comment_id: int, *, platform: str = "github"
    ) -> Disposition | None:
        if not comment_id:
            return None
        rows = self._dispositions(
            "platform = ? AND owner = ? AND repo = ? AND pr_number = ? AND comment_id = ?",
            (platform, owner, repo, int(pr_number), int(comment_id)),
        )
        return rows[0] if rows else None

    def dispositions_by_key(
        self, owner: str, repo: str, pr_number: int, finding_key: str, *, platform: str = "github"
    ) -> list[Disposition]:
        """Every record of one finding id on a pull request, newest head first."""
        return self._dispositions(
            "platform = ? AND owner = ? AND repo = ? AND pr_number = ? AND finding_key = ?",
            (platform, owner, repo, int(pr_number), finding_key),
            "ORDER BY created_at DESC, role, id",
        )

    def resolve_finding(
        self,
        owner: str,
        repo: str,
        pr_number: int,
        head_sha: str,
        finding_key: str,
        decision_id: str,
        reason: str,
        *,
        platform: str = "github",
        finding_json: str | None = None,
    ) -> int:
        """Settle one finding on one head, every role's record of it. Returns rows moved."""
        with self._cursor() as cur:
            cur.execute(
                "UPDATE auto_review_dispositions SET status = 'resolved_by_decision', "
                "decision_id = ?, reason = ?, updated_at = ?, finding_json = COALESCE(?, finding_json) "
                "WHERE platform = ? AND owner = ? AND repo = ? AND pr_number = ? AND head_sha = ? "
                "AND finding_key = ? AND status <> 'resolved_by_decision'",
                (
                    decision_id,
                    reason[:2000],
                    time.time(),
                    finding_json,
                    platform,
                    owner,
                    repo,
                    int(pr_number),
                    head_sha,
                    finding_key,
                ),
            )
            return int(cur.rowcount)

    def mark_comment_synced(self, disposition_id: str) -> None:
        self._mark(disposition_id, "comment_synced = 1")

    def unmark_published(self, disposition_id: str) -> None:
        """GitHub does not show this resolution: count it unpublished again."""
        with self._cursor() as cur:
            cur.execute(
                "UPDATE auto_review_dispositions SET comment_synced = 0, status_synced = 0, "
                "updated_at = ? WHERE id = ?",
                (time.time(), disposition_id),
            )

    def mark_status_synced(self, disposition_id: str) -> None:
        self._mark(disposition_id, "status_synced = 1")

    def _mark(self, disposition_id: str, assignment: str) -> None:
        with self._cursor() as cur:
            cur.execute(
                f"UPDATE auto_review_dispositions SET {assignment}, "  # noqa: S608
                "publish_attempts = 0, publish_retry_at = 0, updated_at = ? WHERE id = ?",
                (time.time(), disposition_id),
            )

    def defer_publication(self, disposition_id: str, base: float, cap: float) -> None:
        """Schedule the sweep's next try, backing off with each failure."""
        row = self.get_disposition(disposition_id)
        if row is None:
            return
        delay = min(cap, base * 2 ** int(row.publish_attempts))
        now = time.time()
        with self._cursor() as cur:
            cur.execute(
                "UPDATE auto_review_dispositions SET publish_attempts = publish_attempts + 1, "
                "publish_retry_at = ?, updated_at = ? WHERE id = ?",
                (now + delay, now, disposition_id),
            )

    def unpublished_resolutions(
        self, now: float | None = None, limit: int = 20
    ) -> list[Disposition]:
        """Resolved findings whose badge or gate status is not on GitHub yet, now due."""
        return self._dispositions(
            "platform = 'github' AND status = 'resolved_by_decision' AND publish_retry_at <= ? "
            "AND (comment_synced = 0 OR (role = 'gate' AND status_synced = 0))",
            (time.time() if now is None else now,),
            f"ORDER BY publish_retry_at, id LIMIT {int(limit)}",
        )

    # ── publication locks ─────────────────────────────────────────────

    def acquire_publication_lock(self, lock_key: str, holder: str, seconds: float) -> bool:
        """Hold ``lock_key`` for ``seconds``. A lapsed lock may be taken over."""
        now = time.time()
        with self._cursor() as cur:
            cur.execute(
                "INSERT INTO auto_review_publication_locks (lock_key, holder, expires_at) "
                "VALUES (?, ?, ?) ON CONFLICT (lock_key) DO NOTHING",
                (lock_key, holder, now + seconds),
            )
            if cur.rowcount == 1:
                return True
            cur.execute(
                "UPDATE auto_review_publication_locks SET holder = ?, expires_at = ? "
                "WHERE lock_key = ? AND (expires_at < ? OR holder = ?)",
                (holder, now + seconds, lock_key, now, holder),
            )
            return cur.rowcount == 1

    def renew_publication_lock(self, lock_key: str, holder: str, seconds: float) -> bool:
        """Extend a lock ``holder`` still holds. False once another writer has taken it
        or it was released, even if this holder's lease lapsed in between."""
        with self._cursor() as cur:
            cur.execute(
                "UPDATE auto_review_publication_locks SET expires_at = ? "
                "WHERE lock_key = ? AND holder = ?",
                (time.time() + seconds, lock_key, holder),
            )
            return cur.rowcount == 1

    def mark_publication_dirty(self, lock_key: str) -> None:
        """Ask the next holder of ``lock_key`` to re-apply everything it publishes.

        Each mark gets a new token and is due at once, so a repair that read an
        older mark never clears this one.
        """
        with self._cursor() as cur:
            cur.execute(
                "INSERT INTO auto_review_publication_locks (lock_key, holder, expires_at) "
                "VALUES (?, ?, 0) ON CONFLICT (lock_key) DO UPDATE SET "
                "holder = excluded.holder, expires_at = excluded.expires_at",
                ("verify:" + lock_key, "mark_" + uuid.uuid4().hex[:16]),
            )

    def publication_dirty_token(self, lock_key: str) -> str:
        """The current mark's token, or "" when the head is not marked."""
        with self._cursor() as cur:
            cur.execute(
                "SELECT holder FROM auto_review_publication_locks WHERE lock_key = ?",
                ("verify:" + lock_key,),
            )
            row = cur.fetchone()
        return str(row[0]) if row else ""

    def clear_publication_dirty(self, lock_key: str, token: str) -> bool:
        """Clear the mark only if it is still the one the confirmed repair read."""
        with self._cursor() as cur:
            cur.execute(
                "DELETE FROM auto_review_publication_locks WHERE lock_key = ? AND holder = ?",
                ("verify:" + lock_key, token),
            )
            return cur.rowcount == 1

    def defer_publication_dirty(self, lock_key: str, token: str, seconds: float) -> None:
        """Keep the mark after a failed repair, due again after ``seconds``."""
        with self._cursor() as cur:
            cur.execute(
                "UPDATE auto_review_publication_locks SET expires_at = ? "
                "WHERE lock_key = ? AND holder = ?",
                (time.time() + seconds, "verify:" + lock_key, token),
            )

    def dirty_publications(self, now: float | None = None, limit: int = 20) -> list[str]:
        """Marked heads whose repair is due."""
        with self._cursor() as cur:
            cur.execute(
                "SELECT lock_key FROM auto_review_publication_locks "  # noqa: S608
                "WHERE lock_key LIKE ? AND expires_at <= ? "
                f"ORDER BY expires_at, lock_key LIMIT {int(limit)}",
                ("verify:%", time.time() if now is None else now),
            )
            rows = cur.fetchall()
        return [str(row[0])[len("verify:") :] for row in rows]

    def release_publication_lock(self, lock_key: str, holder: str) -> None:
        with self._cursor() as cur:
            cur.execute(
                "DELETE FROM auto_review_publication_locks WHERE lock_key = ? AND holder = ?",
                (lock_key, holder),
            )

    # ── GitHub checks ─────────────────────────────────────────────────

    def commits_for_checks(
        self, since: float, final_states: tuple[str, ...], *, unfinished: bool, now: float
    ) -> list[ReviewedCommit]:
        """GitHub commits whose check may be out of date.

        A pull request counts when one of its reviews or findings changed after
        ``since``, or a failed check write on it is due again. ``unfinished``
        adds each pull request with a live review or a check that is not final.
        Of those pull requests, a commit is returned when it changed after
        ``since`` itself, is live, or has a check that is not final.
        """
        open_check = f"posted_state NOT IN ({', '.join('?' for _ in final_states)})"
        with self._cursor() as cur:
            wanted: set[tuple[str, str, int]] = set()
            cur.execute(
                "SELECT DISTINCT owner, repo, pr_number FROM auto_review_requests "
                "WHERE platform = 'github' AND (updated_at >= ? "
                "OR (? = 1 AND state IN ('queued', 'running')))",
                (since, int(unfinished)),
            )
            wanted.update((o, r, int(n)) for o, r, n in cur.fetchall())
            cur.execute(
                "SELECT DISTINCT owner, repo, pr_number FROM auto_review_dispositions "
                "WHERE platform = 'github' AND updated_at >= ?",
                (since,),
            )
            wanted.update((o, r, int(n)) for o, r, n in cur.fetchall())
            cur.execute(
                "SELECT DISTINCT r.owner, r.repo, r.pr_number FROM auto_review_checks AS c "  # noqa: S608
                "JOIN auto_review_requests AS r ON r.owner = c.owner AND r.repo = c.repo "
                f"AND r.head_sha = c.head_sha WHERE r.platform = 'github' AND c.{open_check} "
                "AND c.retry_at <= ? AND (? = 1 OR c.attempts > 0)",
                (*final_states, now, int(unfinished)),
            )
            wanted.update((o, r, int(n)) for o, r, n in cur.fetchall())

            by_repo: dict[tuple[str, str], list[int]] = {}
            for owner, repo, number in wanted:
                by_repo.setdefault((owner, repo), []).append(number)
            found: list[ReviewedCommit] = []
            for (owner, repo), numbers in by_repo.items():
                heads: set[str] = set()
                for offset in range(0, len(numbers), _IDS_PER_STATEMENT):
                    chunk = numbers[offset : offset + _IDS_PER_STATEMENT]
                    marks = ", ".join("?" for _ in chunk)
                    here = f"owner = ? AND repo = ? AND pr_number IN ({marks})"
                    cur.execute(
                        "SELECT head_sha FROM auto_review_requests "  # noqa: S608
                        f"WHERE platform = 'github' AND {here} "
                        "AND (updated_at >= ? OR state IN ('queued', 'running')) "
                        "UNION SELECT head_sha FROM auto_review_dispositions "
                        f"WHERE platform = 'github' AND {here} AND updated_at >= ? "
                        "UNION SELECT c.head_sha FROM auto_review_checks AS c "
                        "JOIN auto_review_requests AS r ON r.owner = c.owner "
                        "AND r.repo = c.repo AND r.head_sha = c.head_sha "
                        "WHERE r.platform = 'github' AND r.owner = ? AND r.repo = ? "
                        f"AND r.pr_number IN ({marks}) AND c.{open_check}",
                        (
                            *(owner, repo, *chunk, since),
                            *(owner, repo, *chunk, since),
                            *(owner, repo, *chunk, *final_states),
                        ),
                    )
                    heads.update(str(row[0]) for row in cur.fetchall())
                found += self._reviewed_commits(cur, owner, repo, sorted(heads))
        return found

    @staticmethod
    def _reviewed_commits(
        cur: Any, owner: str, repo: str, heads: list[str]
    ) -> list[ReviewedCommit]:
        rounds: dict[str, list[tuple[int, int, int, float]]] = {}
        settled: dict[str, float] = {}
        for offset in range(0, len(heads), _IDS_PER_STATEMENT):
            chunk = heads[offset : offset + _IDS_PER_STATEMENT]
            marks = ", ".join("?" for _ in chunk)
            cur.execute(
                "SELECT head_sha, pr_number, MAX(installation_id), "  # noqa: S608
                "MAX(CASE WHEN state IN ('queued', 'running') THEN 1 ELSE 0 END), "
                "MAX(updated_at) FROM auto_review_requests WHERE platform = 'github' "
                f"AND owner = ? AND repo = ? AND head_sha IN ({marks}) "
                "GROUP BY head_sha, pr_number",
                (owner, repo, *chunk),
            )
            for sha, number, installation, live, updated in cur.fetchall():
                rounds.setdefault(str(sha), []).append(
                    (int(number), int(installation), int(live), float(updated))
                )
            cur.execute(
                "SELECT head_sha, MAX(updated_at) FROM auto_review_dispositions "  # noqa: S608
                f"WHERE platform = 'github' AND owner = ? AND repo = ? AND head_sha IN ({marks}) GROUP BY head_sha",
                (owner, repo, *chunk),
            )
            settled.update((str(sha), float(updated)) for sha, updated in cur.fetchall())
        return [
            ReviewedCommit(
                owner,
                repo,
                sha,
                tuple(sorted(row[0] for row in rows)),
                max(row[1] for row in rows),
                any(row[2] for row in rows),
                max(settled.get(sha, 0.0), *(row[3] for row in rows)),
            )
            for sha, rows in rounds.items()
        ]

    def stored_checks(self, owner: str, repo: str, heads: list[str]) -> dict[str, StoredCheck]:
        found: dict[str, StoredCheck] = {}
        with self._cursor() as cur:
            for offset in range(0, len(heads), _IDS_PER_STATEMENT):
                chunk = heads[offset : offset + _IDS_PER_STATEMENT]
                cur.execute(
                    f"SELECT head_sha, {', '.join(StoredCheck._fields)} "  # noqa: S608
                    "FROM auto_review_checks WHERE owner = ? AND repo = ? "
                    f"AND head_sha IN ({', '.join('?' for _ in chunk)})",
                    (owner, repo, *chunk),
                )
                found.update((str(row[0]), StoredCheck(*row[1:])) for row in cur.fetchall())
        return found

    def begin_check(self, owner: str, repo: str, head_sha: str) -> None:
        """Forget what the check shows, before a write whose outcome may be lost."""
        with self._cursor() as cur:
            cur.execute(
                "INSERT INTO auto_review_checks (owner, repo, head_sha, updated_at) "
                "VALUES (?, ?, ?, ?) ON CONFLICT (owner, repo, head_sha) DO UPDATE SET "
                "posted_state = '', posted_digest = '', updated_at = excluded.updated_at",
                (owner, repo, head_sha, time.time()),
            )

    def record_check(
        self, owner: str, repo: str, head_sha: str, check_run_id: int, state: str, digest: str
    ) -> None:
        """Store what GitHub confirmed the check shows."""
        with self._cursor() as cur:
            cur.execute(
                "UPDATE auto_review_checks SET check_run_id = ?, posted_state = ?, "
                "posted_digest = ?, attempts = 0, retry_at = 0, updated_at = ? "
                "WHERE owner = ? AND repo = ? AND head_sha = ?",
                (check_run_id, state, digest, time.time(), owner, repo, head_sha),
            )

    def defer_check(
        self, owner: str, repo: str, head_sha: str, attempts: int, retry_at: float
    ) -> None:
        """Try a failed check write again at ``retry_at``."""
        with self._cursor() as cur:
            cur.execute(
                "UPDATE auto_review_checks SET attempts = ?, retry_at = ?, updated_at = ? "
                "WHERE owner = ? AND repo = ? AND head_sha = ?",
                (attempts, retry_at, time.time(), owner, repo, head_sha),
            )
