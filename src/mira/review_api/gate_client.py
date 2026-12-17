"""Client for ``mira review-gate``: one server-run review, one verdict.

The gate submits a local snapshot with ``execution_mode: "server"``, polls the
job to a terminal state, and turns it into an exit code:

* ``0``: the review succeeded with no Blocker finding. Contradicted approved
  decisions are printed as notes and never block.
* ``1``: the review succeeded with at least one Blocker finding.
* ``2``: the gate could not decide: bad input, an HTTP error, a failed or
  interrupted job, a timeout, or a deduplicated job reviewing another base.

The server does every model call, so the caller needs no seat and no relay.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httpx

PASS, BLOCK, ERROR = 0, 1, 2
TERMINAL = ("succeeded", "failed", "interrupted")
_REPO = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/[A-Za-z0-9._-]{1,100}$")
_SHA = re.compile(r"^[0-9a-f]{40}$")


class GateError(Exception):
    """The gate cannot give a verdict. ``job`` is the last view, when there is one."""

    def __init__(self, message: str, job: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.job = job


@dataclass
class GateRequest:
    server: str
    token: str
    repo: str
    base_sha: str
    head_sha: str
    diff: str
    role: str = "gate"
    timeout: float = 1800.0
    poll_seconds: float = 2.0

    def check(self) -> None:
        if not self.server.startswith(("http://", "https://")):
            raise GateError("--server must be an http(s) URL")
        if not self.token:
            raise GateError("a review token is required (--token or KORY_SOURCE_REVIEW_TOKEN)")
        if not _REPO.match(self.repo):
            raise GateError("--repo must be owner/name")
        for name, sha in (("--base-sha", self.base_sha), ("--head-sha", self.head_sha)):
            if not _SHA.match(sha):
                raise GateError(f"{name} must be 40 lowercase hex characters")
        if not self.diff.strip():
            raise GateError("the diff on stdin is empty")


def _error_text(response: httpx.Response) -> str:
    try:
        error = response.json().get("error") or {}
    except Exception:
        error = {}
    code = error.get("code") or "http_error"
    message = error.get("message") or response.text[:200]
    return f"HTTP {response.status_code} {code}: {message}"


def _job_body(response: httpx.Response, last: dict[str, Any] | None = None) -> dict[str, Any]:
    """The job view in a response, or ``GateError`` when it is not one."""
    try:
        body = response.json()
    except ValueError as exc:
        raise GateError(f"HTTP {response.status_code}: the response is not JSON", last) from exc
    if not isinstance(body, dict) or not isinstance(body.get("id"), str) or not body["id"]:
        raise GateError(f"HTTP {response.status_code}: the response is not a review job", last)
    return body


def run_gate(
    request: GateRequest,
    *,
    client: httpx.Client | None = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Submit, poll to a terminal state, and return the final job view."""
    request.check()
    server = request.server.rstrip("/")
    headers = {"Authorization": f"Bearer {request.token}"}
    owned = client is None
    http = client or httpx.Client(timeout=httpx.Timeout(60.0, connect=10.0))
    try:
        try:
            response = http.post(
                f"{server}/api/reviews",
                headers=headers,
                json={
                    "repo": request.repo,
                    "base_sha": request.base_sha,
                    "head_sha": request.head_sha,
                    "diff": request.diff,
                    "role": request.role,
                    "execution_mode": "server",
                },
            )
        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            raise GateError(f"could not reach {server}: {exc}") from exc
        if response.status_code != 202:
            raise GateError("submit failed: " + _error_text(response))
        job = _job_body(response)
        if job.get("deduplicated") and job.get("role") not in (None, request.role):
            raise GateError(
                f"an active review of this head runs role {job.get('role')}, "
                f"not {request.role}; wait for it to finish and run the gate again",
                job,
            )
        if job.get("deduplicated") and job.get("base_sha") not in (None, request.base_sha):
            raise GateError(
                f"an active review of this head uses base {job.get('base_sha')}, "
                f"not {request.base_sha}; wait for it to finish and run the gate again",
                job,
            )
        deadline = clock() + request.timeout
        while job.get("state") not in TERMINAL:
            if clock() >= deadline:
                raise GateError(
                    f"review {job.get('id')} did not finish within {request.timeout:g} seconds",
                    job,
                )
            sleep(request.poll_seconds)
            try:
                response = http.get(f"{server}/api/reviews/{job['id']}", headers=headers)
            except (httpx.HTTPError, httpx.InvalidURL) as exc:
                raise GateError(f"could not reach {server}: {exc}", job) from exc
            if response.status_code != 200:
                raise GateError("status check failed: " + _error_text(response), job)
            job = _job_body(response, job)
        return job
    finally:
        if owned:
            http.close()


def verdict(job: dict[str, Any]) -> int:
    """``1`` for a real Blocker finding or an unresolved required decision.

    A required finding resolved by a decision on this head no longer counts;
    any other Blocker still does. A registry contradiction hit alone never
    blocks.
    """
    if job.get("state") != "succeeded" or job.get("findings") is None:
        return ERROR
    blockers = [
        f
        for f in job["findings"]
        if f.get("severity") == "blocker" and f.get("disposition") != "resolved_by_decision"
    ]
    required = [
        r for r in job.get("required_decisions") or [] if r.get("status") != "resolved_by_decision"
    ]
    return BLOCK if blockers or required else PASS


def read_job(
    server: str,
    token: str,
    job_id: str,
    head_sha: str,
    *,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Read one finished job again, with dispositions as they stand now.

    The job must have reviewed ``head_sha`` exactly; a resolution never
    carries to another head.
    """
    owned = client is None
    http = client or httpx.Client(timeout=httpx.Timeout(60.0, connect=10.0))
    try:
        try:
            response = http.get(
                f"{server.rstrip('/')}/api/reviews/{job_id}",
                headers={"Authorization": f"Bearer {token}"},
            )
        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            raise GateError(f"could not reach {server}: {exc}") from exc
        if response.status_code != 200:
            raise GateError("status check failed: " + _error_text(response))
        job = _job_body(response)
    finally:
        if owned:
            http.close()
    if job.get("reviewed_head_sha") != head_sha:
        raise GateError(f"review {job_id} did not review head {head_sha}", job)
    return job


def job_error(job: dict[str, Any]) -> str:
    error = job.get("error") or {}
    code = error.get("code") or job.get("state") or "unknown"
    return f"review {job.get('id')} {job.get('state')}: {code}: {error.get('message') or ''}"


def decision_notes(job: dict[str, Any]) -> list[str]:
    check = job.get("decision_check")
    if not check:
        return []
    if check.get("status") != "ran":
        return ["The decision check did not run. This is not a pass."]
    notes = []
    for hit in check.get("hits") or []:
        where = f" ({hit['path']}:{hit.get('line') or 1})" if hit.get("path") else ""
        notes.append(
            f"{hit.get('relation') or 'contradicts'} {hit.get('approved_id') or ''}: "
            f"{hit.get('new_clause') or ''} | approved: {hit.get('existing_clause') or ''}{where}"
        )
    return notes


def format_text(job: dict[str, Any] | None, code: int, error: str = "") -> str:
    label = {PASS: "PASS", BLOCK: "BLOCK"}.get(code, "ERROR")
    lines = [f"Kory Source review gate: {label}"]
    if error:
        lines.append(error)
    if job is None:
        return "\n".join(lines)
    if job.get("id"):
        lines.append(f"Review {job['id']}: {job.get('state')}")
    findings = job.get("findings") or []
    if findings:
        lines.append(f"Findings ({len(findings)}):")
        for f in findings:
            where = f"{f['path']}:{f.get('line')}" if f.get("path") else "pull request"
            lines.append(f"  [{f.get('severity')}] {where} {f.get('title')}")
    elif job.get("findings") is not None:
        lines.append("No findings.")
    required = job.get("required_decisions") or []
    if required:
        lines.append(f"Required decisions ({len(required)}):")
        for r in required:
            where = f"{r['path']}:{r.get('line')}" if r.get("path") else "pull request"
            settled = f" {r['decision_id']}" if r.get("decision_id") else ""
            lines.append(f"  [{r.get('status')}{settled}] {where} {r.get('title')}")
    notes = decision_notes(job)
    if notes:
        lines.append("Decision notes (never block):")
        lines.extend(f"  {note}" for note in notes)
    if job.get("report_url"):
        lines.append(f"Report: {job['report_url']}")
    return "\n".join(lines)
