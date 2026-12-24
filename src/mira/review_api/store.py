"""Durable review-API jobs, kept apart from webhook review history.

The table is created idempotently at startup on the application database,
the same mechanism ``AppDatabase`` uses for its own tables. It is additive:
no existing table or migration is touched. The column types work on both
SQLite and PostgreSQL.

Lifecycle: ``queued`` → ``running`` → ``succeeded`` | ``failed`` |
``interrupted``. A claim is one conditional ``UPDATE``. A requester job's
claim also enforces the running cap, counted over requester jobs only. A
server job (``execution_mode = 'server'``) runs its model calls inside this
service and has no queue or running limit. A running job holds a lease that its worker renews;
a job whose lease lapses becomes ``interrupted`` and is never re-run,
because its model calls may already have been paid for.

Each model call a running job makes is a ``review_api_work`` row. The
submitting client answers a requester job's rows; a server job's rows are
answered by the service itself and only record the call. Work is ``pending`` until it is
``answered``, ``failed``, or ``expired``. Every transition out of
``pending`` is one conditional ``UPDATE``, so an answer, a timeout, and an
expiry cannot both win. The row is the source of truth: any instance that
shares the database can accept the answer.
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from mira.dashboard.db import AppDatabase
from mira.tracing import datadog

SCHEMA = """
CREATE TABLE IF NOT EXISTS review_api_jobs (
    id TEXT PRIMARY KEY,
    principal TEXT NOT NULL,
    platform TEXT NOT NULL DEFAULT 'github',
    owner TEXT NOT NULL,
    repo TEXT NOT NULL,
    pr_number INTEGER NOT NULL,
    requested_head_sha TEXT NOT NULL,
    reviewed_head_sha TEXT NOT NULL DEFAULT '',
    base_sha TEXT NOT NULL DEFAULT '',
    merge_base_sha TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL,
    stage TEXT NOT NULL,
    error_code TEXT NOT NULL DEFAULT '',
    error_message TEXT NOT NULL DEFAULT '',
    result_json TEXT NOT NULL DEFAULT '',
    model_calls_json TEXT NOT NULL DEFAULT '[]',
    lease_owner TEXT NOT NULL DEFAULT '',
    lease_expires_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    deadline_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    created_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    started_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    updated_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    finished_at DOUBLE PRECISION NOT NULL DEFAULT 0,
    role TEXT NOT NULL DEFAULT 'opinion',
    snapshot_diff TEXT NOT NULL DEFAULT '',
    execution_mode TEXT NOT NULL DEFAULT 'requester'
);
CREATE INDEX IF NOT EXISTS review_api_jobs_state_idx ON review_api_jobs (state, created_at);
CREATE TABLE IF NOT EXISTS review_api_work (
    id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL,
    state TEXT NOT NULL,
    prompt TEXT NOT NULL,
    model TEXT NOT NULL,
    timeout_seconds INTEGER NOT NULL,
    created_at DOUBLE PRECISION NOT NULL,
    deadline_at DOUBLE PRECISION NOT NULL,
    text TEXT NOT NULL DEFAULT '',
    actual_model TEXT NOT NULL DEFAULT '',
    error_code TEXT NOT NULL DEFAULT '',
    model_resolution_json TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS review_api_work_job_idx ON review_api_work (job_id, state);
"""

ACTIVE_STATES = ("queued", "running")
EXECUTION_MODES = ("requester", "server")
TERMINAL_STATES = ("succeeded", "failed", "interrupted")
WORK_ERRORS = ("seat_exhausted", "workstation_outage", "model_mismatch", "timeout")

_WORK_COLUMNS = (
    "id, job_id, state, prompt, model, timeout_seconds, created_at, deadline_at, text, "
    "actual_model, error_code, model_resolution_json"
)

_COLUMNS = (
    "id, principal, platform, owner, repo, pr_number, requested_head_sha, reviewed_head_sha, "
    "base_sha, merge_base_sha, state, stage, error_code, error_message, result_json, "
    "model_calls_json, lease_owner, lease_expires_at, deadline_at, created_at, started_at, "
    "updated_at, finished_at, role, snapshot_diff, execution_mode"
)


@dataclass
class ReviewJob:
    id: str
    principal: str
    platform: str
    owner: str
    repo: str
    pr_number: int
    requested_head_sha: str
    reviewed_head_sha: str
    base_sha: str
    merge_base_sha: str
    state: str
    stage: str
    error_code: str
    error_message: str
    result_json: str
    model_calls_json: str
    lease_owner: str
    lease_expires_at: float
    deadline_at: float
    created_at: float
    started_at: float
    updated_at: float
    finished_at: float
    role: str
    snapshot_diff: str
    execution_mode: str = "requester"

    @property
    def result(self) -> dict[str, Any] | None:
        return json.loads(self.result_json) if self.result_json else None

    @property
    def model_calls(self) -> list[dict[str, Any]]:
        return json.loads(self.model_calls_json or "[]")


@dataclass
class ReviewWork:
    id: str
    job_id: str
    state: str
    prompt: str
    model: str
    timeout_seconds: int
    created_at: float
    deadline_at: float
    text: str
    actual_model: str
    error_code: str
    model_resolution_json: str


class ReviewJobStore:
    def __init__(self, db: AppDatabase) -> None:
        self._db = db
        with self._cursor() as cur:
            for statement in SCHEMA.split(";"):
                if statement.strip():
                    cur.execute(statement)
            self._ensure_job_columns(cur)
            self._ensure_work_columns(cur)

    def _ensure_work_columns(self, cur: Any) -> None:
        if self._db._backend == "sqlite":
            cur.execute("PRAGMA table_info(review_api_work)")
            if any(row[1] == "model_resolution_json" for row in cur.fetchall()):
                return
            cur.execute(
                "ALTER TABLE review_api_work ADD COLUMN model_resolution_json TEXT NOT NULL DEFAULT ''"
            )
        else:
            cur.execute(
                "ALTER TABLE review_api_work ADD COLUMN IF NOT EXISTS "
                "model_resolution_json TEXT NOT NULL DEFAULT ''"
            )

    def _ensure_job_columns(self, cur: Any) -> None:
        """Add columns introduced after the table was first created.

        Every column appends. ``role`` defaults to opinion. ``snapshot_diff``
        stays empty for a pull-request job. ``execution_mode`` defaults to
        requester, so every older job keeps its meaning.
        """
        columns = (
            "role TEXT NOT NULL DEFAULT 'opinion'",
            "snapshot_diff TEXT NOT NULL DEFAULT ''",
            "execution_mode TEXT NOT NULL DEFAULT 'requester'",
        )
        for column in columns:
            name = column.split(" ", 1)[0]
            if self._db._backend == "sqlite":
                cur.execute("PRAGMA table_info(review_api_jobs)")
                names = {row[1] for row in cur.fetchall()}
                if name in names:
                    continue
                cur.execute("ALTER TABLE review_api_jobs ADD COLUMN " + column)  # noqa: S608
                continue
            cur.execute(
                "ALTER TABLE review_api_jobs ADD COLUMN IF NOT EXISTS " + column  # noqa: S608
            )

    @property
    def backend(self) -> str:
        return self._db._backend

    @contextmanager
    def _cursor(self) -> Iterator[Any]:
        """Cursor that commits on success. ``?`` placeholders on both backends."""
        if self._db._backend == "sqlite":
            conn = self._db._sqlite_conn
            assert conn is not None
            # Every store on this connection must hold the same lock: a transaction
            # belongs to the connection, not to the store that opened it.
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

    def _one(self, sql: str, params: tuple = ()) -> ReviewJob | None:
        with self._cursor() as cur:
            cur.execute(sql, params)
            row = cur.fetchone()
        return ReviewJob(*row) if row else None

    def _many(self, sql: str, params: tuple = ()) -> list[ReviewJob]:
        with self._cursor() as cur:
            cur.execute(sql, params)
            rows = cur.fetchall()
        return [ReviewJob(*r) for r in rows]

    def get(self, job_id: str) -> ReviewJob | None:
        return self._one(f"SELECT {_COLUMNS} FROM review_api_jobs WHERE id = ?", (job_id,))

    def find_active(
        self,
        principal: str,
        owner: str,
        repo: str,
        pr_number: int,
        head_sha: str,
        execution_mode: str = "requester",
    ) -> ReviewJob | None:
        return self._one(
            f"SELECT {_COLUMNS} FROM review_api_jobs WHERE principal = ? AND owner = ? "
            "AND repo = ? AND pr_number = ? AND requested_head_sha = ? "
            "AND execution_mode = ? "
            "AND state IN ('queued', 'running') ORDER BY created_at LIMIT 1",
            (principal, owner, repo, pr_number, head_sha, execution_mode),
        )

    def create(
        self,
        *,
        principal: str,
        owner: str,
        repo: str,
        pr_number: int,
        head_sha: str,
        base_sha: str,
        max_queued: int,
        role: str = "opinion",
        snapshot_diff: str = "",
        execution_mode: str = "requester",
    ) -> ReviewJob | None:
        """Insert a queued job, or return ``None`` when the queue is full.

        Only requester jobs count against ``max_queued``, and only a requester
        job can be refused for it. A server job is always accepted.
        """
        assert execution_mode in EXECUTION_MODES
        job_id = "rev_" + uuid.uuid4().hex
        datadog.remember_origin(f"review_api:{job_id}")
        now = time.time()
        params: tuple[Any, ...] = (
            job_id,
            principal,
            owner,
            repo,
            pr_number,
            head_sha,
            base_sha,
            now,
            now,
            role,
            snapshot_diff,
            execution_mode,
        )
        insert = (
            "INSERT INTO review_api_jobs (id, principal, platform, owner, repo, pr_number, "
            "requested_head_sha, base_sha, state, stage, created_at, updated_at, role, "
            "snapshot_diff, execution_mode) "
            "SELECT ?, ?, 'github', ?, ?, ?, ?, ?, 'queued', 'queued', ?, ?, ?, ?, ? "
        )
        with self._cursor() as cur:
            if execution_mode == "server":
                cur.execute(insert, params)
            else:
                cur.execute(
                    insert + "WHERE (SELECT COUNT(*) FROM review_api_jobs "  # noqa: S608
                    "WHERE state = 'queued' AND execution_mode = 'requester') < ?",
                    (*params, max_queued),
                )
            inserted = cur.rowcount == 1
        return self.get(job_id) if inserted else None

    def claim_next(
        self,
        worker: str,
        *,
        lease_seconds: float,
        deadline_seconds: float,
        max_running: int,
        execution_mode: str = "requester",
    ) -> ReviewJob | None:
        """Atomically move the oldest queued job of one mode to running.

        A requester job is claimed only while fewer than ``max_running``
        requester jobs run. A server job has no running limit.
        """
        assert execution_mode in EXECUTION_MODES
        candidate = self._one(
            f"SELECT {_COLUMNS} FROM review_api_jobs WHERE state = 'queued' "
            "AND execution_mode = ? ORDER BY created_at LIMIT 1",
            (execution_mode,),
        )
        if candidate is None:
            return None
        now = time.time()
        update = (
            "UPDATE review_api_jobs SET state = 'running', stage = 'capturing', "
            "lease_owner = ?, lease_expires_at = ?, deadline_at = ?, started_at = ?, "
            "updated_at = ? WHERE id = ? AND state = 'queued' "
        )
        params: tuple[Any, ...] = (
            worker,
            now + lease_seconds,
            now + deadline_seconds,
            now,
            now,
            candidate.id,
        )
        if execution_mode == "requester":
            # MySQL refuses a subquery on the table being updated (error 1093);
            # it reads the count through a derived table instead.
            running = (
                "(SELECT n FROM (SELECT COUNT(*) AS n FROM review_api_jobs "
                "WHERE state = 'running' AND execution_mode = 'requester') AS running_jobs)"
                if self._db._backend == "mysql"
                else "(SELECT COUNT(*) FROM review_api_jobs "
                "WHERE state = 'running' AND execution_mode = 'requester')"
            )
            update += f"AND {running} < ?"
            params = (*params, max_running)
        with self._cursor() as cur:
            cur.execute(update, params)  # noqa: S608
            claimed = cur.rowcount == 1
        return self.get(candidate.id) if claimed else None

    def heartbeat(self, job_id: str, worker: str, lease_seconds: float) -> bool:
        now = time.time()
        with self._cursor() as cur:
            cur.execute(
                "UPDATE review_api_jobs SET lease_expires_at = ?, updated_at = ? "
                "WHERE id = ? AND lease_owner = ? AND state = 'running'",
                (now + lease_seconds, now, job_id, worker),
            )
            return cur.rowcount == 1

    def set_stage(self, job_id: str, worker: str, stage: str, **fields: str) -> None:
        allowed = {"reviewed_head_sha", "base_sha", "merge_base_sha"}
        assignments = ["stage = ?", "updated_at = ?"]
        params: list[Any] = [stage, time.time()]
        for key, value in fields.items():
            if key not in allowed:
                raise ValueError(key)
            assignments.append(f"{key} = ?")
            params.append(value)
        with self._cursor() as cur:
            cur.execute(
                f"UPDATE review_api_jobs SET {', '.join(assignments)} "
                "WHERE id = ? AND lease_owner = ? AND state = 'running'",
                (*params, job_id, worker),
            )

    def finish(
        self,
        job_id: str,
        worker: str,
        *,
        state: str,
        error_code: str = "",
        error_message: str = "",
        result: dict[str, Any] | None = None,
        model_calls: list[dict[str, Any]] | None = None,
    ) -> bool:
        """Write the terminal state and result in one statement.

        A job reaches ``succeeded`` only together with its stored result.
        Returns ``False`` when this worker no longer holds the job.
        """
        assert state in TERMINAL_STATES
        now = time.time()
        with self._cursor() as cur:
            cur.execute(
                "UPDATE review_api_jobs SET state = ?, stage = 'done', error_code = ?, "
                "error_message = ?, result_json = ?, model_calls_json = ?, lease_owner = '', "
                "lease_expires_at = 0, finished_at = ?, updated_at = ? "
                "WHERE id = ? AND lease_owner = ? AND state = 'running'",
                (
                    state,
                    error_code,
                    error_message[:1000],
                    json.dumps(result) if result is not None else "",
                    json.dumps(model_calls or []),
                    now,
                    now,
                    job_id,
                    worker,
                ),
            )
            finished = cur.rowcount == 1
        self.expire_work(job_id)
        return finished

    def interrupt_expired(self, now: float | None = None) -> int:
        """Mark running jobs whose lease lapsed as interrupted. Never re-queues."""
        now = time.time() if now is None else now
        with self._cursor() as cur:
            cur.execute(
                "UPDATE review_api_jobs SET state = 'interrupted', stage = 'done', "
                "error_code = 'executor_interrupted', "
                "error_message = 'The worker running this review stopped before it finished. "
                "Submit again to start a new review.', lease_owner = '', lease_expires_at = 0, "
                "finished_at = ?, updated_at = ? WHERE state = 'running' AND lease_expires_at < ?",
                (now, now, now),
            )
            interrupted = cur.rowcount
        self.expire_work()
        return interrupted

    def running_count(self, execution_mode: str | None = None) -> int:
        with self._cursor() as cur:
            if execution_mode is None:
                cur.execute("SELECT COUNT(*) FROM review_api_jobs WHERE state = 'running'")
            else:
                cur.execute(
                    "SELECT COUNT(*) FROM review_api_jobs WHERE state = 'running' "
                    "AND execution_mode = ?",
                    (execution_mode,),
                )
            row = cur.fetchone()
        return int(row[0]) if row else 0

    # ── requester work ────────────────────────────────────────────

    def create_work(self, job_id: str, prompt: str, model: str, timeout_seconds: int) -> str:
        work_id = "wrk_" + uuid.uuid4().hex
        now = time.time()
        with self._cursor() as cur:
            cur.execute(
                f"INSERT INTO review_api_work ({_WORK_COLUMNS}) "
                "VALUES (?, ?, 'pending', ?, ?, ?, ?, ?, '', '', '', '')",
                (work_id, job_id, prompt, model, timeout_seconds, now, now + timeout_seconds),
            )
        return work_id

    def get_work(self, work_id: str) -> ReviewWork | None:
        with self._cursor() as cur:
            cur.execute(f"SELECT {_WORK_COLUMNS} FROM review_api_work WHERE id = ?", (work_id,))
            row = cur.fetchone()
        return ReviewWork(*row) if row else None

    def pending_work(self, job_id: str) -> list[ReviewWork]:
        with self._cursor() as cur:
            cur.execute(
                f"SELECT {_WORK_COLUMNS} FROM review_api_work WHERE job_id = ? "
                "AND state = 'pending' AND deadline_at >= ? ORDER BY created_at, id",
                (job_id, time.time()),
            )
            rows = cur.fetchall()
        return [ReviewWork(*r) for r in rows]

    def answer_work(
        self,
        job_id: str,
        work_id: str,
        *,
        text: str = "",
        actual_model: str = "",
        error_code: str = "",
        resolution: dict[str, Any] | None = None,
    ) -> bool:
        """Record the requester's answer if the item is still pending and in time.

        The job must still be running. Returns ``False`` otherwise.
        """
        assert not error_code or error_code in WORK_ERRORS
        state = "failed" if error_code else "answered"
        with self._cursor() as cur:
            cur.execute(
                "UPDATE review_api_work SET state = ?, text = ?, actual_model = ?, "
                "error_code = ?, model_resolution_json = ? WHERE id = ? AND job_id = ? AND state = 'pending' "
                "AND deadline_at >= ? AND EXISTS (SELECT 1 FROM review_api_jobs j "
                "WHERE j.id = review_api_work.job_id AND j.state = 'running')",
                (
                    state,
                    text,
                    actual_model,
                    error_code,
                    json.dumps(resolution) if resolution else "",
                    work_id,
                    job_id,
                    time.time(),
                ),
            )
            return cur.rowcount == 1

    def settle_work(
        self,
        work_id: str,
        *,
        text: str = "",
        actual_model: str = "",
        error_code: str = "",
        resolution: dict[str, Any] | None = None,
    ) -> bool:
        """Record the service's own answer to a server job's call.

        Any failure state is kept as reported; ``False`` if the item already
        left pending.
        """
        state = "failed" if error_code else "answered"
        with self._cursor() as cur:
            cur.execute(
                "UPDATE review_api_work SET state = ?, text = ?, actual_model = ?, "
                "error_code = ?, model_resolution_json = ? WHERE id = ? AND state = 'pending'",
                (
                    state,
                    text,
                    actual_model,
                    error_code[:100],
                    json.dumps(resolution) if resolution else "",
                    work_id,
                ),
            )
            return cur.rowcount == 1

    def time_out_work(self, work_id: str) -> bool:
        """Mark an unanswered item failed with ``timeout``. ``False`` if it already left pending."""
        with self._cursor() as cur:
            cur.execute(
                "UPDATE review_api_work SET state = 'failed', error_code = 'timeout' "
                "WHERE id = ? AND state = 'pending'",
                (work_id,),
            )
            return cur.rowcount == 1

    def expire_work(self, job_id: str | None = None, work_id: str | None = None) -> int:
        """Expire pending items: one item, one job's items, or every item whose
        job is no longer running."""
        with self._cursor() as cur:
            if work_id is not None:
                cur.execute(
                    "UPDATE review_api_work SET state = 'expired' "
                    "WHERE id = ? AND state = 'pending'",
                    (work_id,),
                )
            elif job_id is not None:
                cur.execute(
                    "UPDATE review_api_work SET state = 'expired' "
                    "WHERE job_id = ? AND state = 'pending'",
                    (job_id,),
                )
            else:
                cur.execute(
                    "UPDATE review_api_work SET state = 'expired' WHERE state = 'pending' "
                    "AND NOT EXISTS (SELECT 1 FROM review_api_jobs j "
                    "WHERE j.id = review_api_work.job_id AND j.state = 'running')"
                )
            return cur.rowcount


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
