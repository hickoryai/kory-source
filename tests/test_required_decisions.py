"""A finding that needs a person's decision blocks the merge.

Every fixture is synthetic. The reviewer seat is mocked.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
import yaml
from github import GithubException

from mira.auto_review.poster import (
    ReviewPostDeferred,
    post_if_current,
    publish_gate_status,
    render_secondary_review,
)
from mira.auto_review.result_codec import dump_result, load_result
from mira.auto_review.runner import build_trial_engine, execute_request
from mira.auto_review.store import SEAT_RETRY_EXHAUSTED_CODE, AutoReviewStore
from mira.config import LLMConfig, MiraConfig
from mira.core.attention import attention_as_notes
from mira.core.repository_checks import RULE_PACK_PATH
from mira.core.review_finish import finish_review
from mira.dashboard.db import AppDatabase
from mira.llm.kory import RouterTransportError
from mira.llm.provider import LLMProvider
from mira.llm.response_parser import LLMComment, LLMReviewResponse, convert_to_review_comments
from mira.models import (
    KeyIssue,
    PRInfo,
    ReviewComment,
    ReviewResult,
    Severity,
    WalkthroughConfidenceScore,
    WalkthroughResult,
)
from mira.platforms.github import webhook
from mira.providers.formatting import format_comment_body
from mira.providers.github import GitHubProvider
from mira.registry import required_decisions as rd
from mira.registry.access import AccessDenied
from mira.registry.review_decisions import (
    UNCHECKED,
    _check_verdicts,
    _load_package,
    _Unchecked,
    format_decisions,
    required_comments,
    without_decision_pass,
)
from mira.review_api import gate_client
from mira.review_api.snapshot import FrozenSnapshot, PullMeta
from mira.review_publish import PublishOptions, render_review
from tests.screening_steps import ACCESS_RULE, LARGE, SMALL
from tests.server_db import BACKENDS, app_database
from tests.test_repository_checks import PACK

OWNER, REPO, NUMBER = "example-org", "example-repo", 12
HEAD = "a" * 40
HEAD_NEXT = "b" * 40
BASE = "c" * 40
DECISION = "dec_0000feedbeef"
STATEMENT = "Exports keep the legacy column order until the owner approves a change."

DIFF = """\
diff --git a/app/export.py b/app/export.py
index 1111111..2222222 100644
--- a/app/export.py
+++ b/app/export.py
@@ -10,3 +10,4 @@
 context
 context
+new_column_order = True
 context
diff --git a/app/other.py b/app/other.py
index 3333333..4444444 100644
--- a/app/other.py
+++ b/app/other.py
@@ -50,2 +50,3 @@
 context
+added = 1
 context
"""

DELETIONS_ONLY = """\
diff --git a/app/gone.py b/app/gone.py
deleted file mode 100644
index 1111111..0000000
--- a/app/gone.py
+++ /dev/null
@@ -1,2 +0,0 @@
-one
-two
"""

# What a merge gate reads as "does not block": a line opening with the
# HUMAN ATTENTION label, a legacy decision-row title, or the FYI marker anywhere.
_EXEMPT_LINE = re.compile(
    r"^(?:\*\*)?(?:HUMAN ATTENTION:|Contradicts a human decision|"
    r"Extrapolates without a human approval|Contradicts what a human said)",
)
_BLOCKER_BADGE = "\U0001f6d1 Blocker — must fix before merge"


def _gate_counts_it(body: str) -> bool:
    """A synthetic stand-in for a consumer that counts real Blocker badges."""
    lines = body.splitlines()
    badge = next(
        (line.strip() for line in lines if line.strip().startswith(("\U0001f6d1", "\u26a0"))),
        "",
    )
    exempt = "FYI — for the author" in body or any(_EXEMPT_LINE.match(line) for line in lines)
    return badge.startswith("\U0001f6d1") and not exempt


def _finding(
    *,
    path: str = "app/export.py",
    line: int = 12,
    body: str = "The export order change needs the owner's ruling before merge.",
    severity: Severity = Severity.WARNING,
    required: bool = True,
    title: str = "Owner must rule on the export column order",
    confidence: float = 0.7,
    decision_id: str = "",
) -> ReviewComment:
    return ReviewComment(
        path=path,
        line=line,
        end_line=None,
        severity=severity,
        category="other",
        title=title,
        body=body,
        confidence=confidence,
        decision_required=required,
        decision_id=decision_id,
    )


def _result(*comments: ReviewComment, score: int = 5) -> ReviewResult:
    return ReviewResult(
        comments=list(comments),
        summary="Synthetic summary.",
        walkthrough=WalkthroughResult(
            summary="Synthetic walkthrough.",
            confidence_score=WalkthroughConfidenceScore(score=score, label="Safe", reason="ok"),
        ),
    )


def _pr() -> PRInfo:
    return PRInfo(
        title="Synthetic change",
        description="",
        base_branch="main",
        head_branch="feature",
        url=f"https://github.com/{OWNER}/{REPO}/pull/{NUMBER}",
        number=NUMBER,
        owner=OWNER,
        repo=REPO,
        head_sha=HEAD,
        base_sha=BASE,
    )


# ── T1 to T5, T10: the finding is a Blocker and is posted where a gate sees it ──


def test_t1_required_finding_without_a_decision_row_blocks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = _result(_finding())
    kept, _issues = attention_as_notes(result.comments, [])
    result.comments = kept
    finished = finish_review(result, DIFF)
    [comment] = finished.inline_comments
    assert comment.severity == Severity.BLOCKER
    assert comment.confidence == 0.7
    assert finished.confidence <= 2
    [row] = rd.dispositions(result, HEAD)
    assert row["status"] == rd.STATUS_NEEDS_OWNER
    assert row["head_sha"] == HEAD
    job = {
        "state": "succeeded",
        "findings": [{"severity": "blocker", "path": "app/export.py", "line": 12, "title": "x"}],
        "required_decisions": [row],
    }
    assert gate_client.verdict(job) == gate_client.BLOCK
    assert "Required decisions (1):" in gate_client.format_text(job, gate_client.BLOCK)
    # Even if the severity were lost, an unresolved required decision blocks.
    assert gate_client.verdict({**job, "findings": []}) == gate_client.BLOCK


async def test_t1_gate_status_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MIRA_GITHUB_COMMIT_STATUS", "1")
    posted: list[tuple[str, str]] = []

    class _Provider:
        async def post_commit_status(self, pr, sha, state, description, context, url):
            posted.append((state, description))

    result = _result(_finding())
    finish_review(result, DIFF)
    assert await publish_gate_status(_Provider(), _pr(), result, HEAD)
    assert posted == [("failure", "1 blocker(s), 0 warning(s)")]


def test_t2_contradicted_row_takes_the_same_path() -> None:
    payload = {
        "mode": "review",
        "registry": "ok",
        "head": HEAD,
        "rows": [
            {
                "verdict": "contradicted-without-approval",
                "decision_id": DECISION,
                "behavior": "The export now writes columns in a new order.",
                "file_anchor": "app/export.py:12",
                "approval": "none",
                "chosen_by": {"kind": "agent"},
                "screening": ACCESS_RULE,
            },
            {
                "verdict": "contradicted-without-approval",
                "decision_id": "dec_approved",
                "behavior": "Something a person approved.",
                "approval": "human",
            },
        ],
    }
    [comment] = required_comments(payload)
    assert comment.decision_required
    assert comment.decision_id == DECISION
    assert comment.severity == Severity.BLOCKER
    assert (comment.path, comment.line) == ("app/export.py", 12)
    result = _result(comment)
    finished = finish_review(result, DIFF)
    assert finished.confidence <= 2
    [row] = rd.dispositions(result, HEAD)
    assert row["status"] == rd.STATUS_OPEN
    assert row["earlier_decision_id"] == DECISION
    assert _gate_counts_it(format_comment_body(finished.inline_comments[0], "kory-source"))


@pytest.mark.parametrize(
    "body",
    [
        "HUMAN ATTENTION: the owner must pick the export order.",
        "**HUMAN ATTENTION:** the owner must pick the export order.",
        "Contradicts a human decision\nFYI — for the author\nThe owner must pick the order.",
        "HUMAN ATTENTION: choose a cap for the export size.",
    ],
)
@pytest.mark.parametrize("draft", [Severity.NITPICK, Severity.SUGGESTION, Severity.WARNING])
def test_t3_exempt_wording_or_a_lower_badge_is_still_a_blocker(body: str, draft: Severity) -> None:
    comment = _finding(body=body, severity=draft)
    issue = KeyIssue(issue="Owner must rule on the order.", path="app/export.py", line=12)
    kept, issues = attention_as_notes([comment], [issue])
    [settled] = kept
    assert settled.severity == Severity.BLOCKER
    assert issues == [issue]
    text = format_comment_body(settled, bot_name="kory-source")
    assert _BLOCKER_BADGE in text
    assert rd.REQUIRED_LINE in text
    assert "For information, does not block" not in text
    assert _gate_counts_it(text)
    # The same holds when the label reaches the formatter unsettled.
    assert _gate_counts_it(format_comment_body(comment, bot_name="kory-source"))


@pytest.mark.parametrize("switch, decisions_block", [("off", False), ("off", True), ("on", False)])
def test_t3_the_parser_keeps_a_required_finding_outside_the_diff(
    switch: str, decisions_block: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KORY_SOURCE_DECISION_CHECKS", switch)
    response = LLMReviewResponse(
        comments=[
            LLMComment(
                path="docs/policy.md",
                line=0,
                severity="nitpick",
                title="Owner must rule",
                body="HUMAN ATTENTION: owner must rule.",
                existing_code="not in any hunk",
                decision_required=True,
            ),
            LLMComment(path="docs/policy.md", line=3, title="ordinary", body="x"),
        ]
    )
    comments = convert_to_review_comments(
        response, valid_paths={"app/export.py"}, decisions_block=decisions_block
    )
    if switch == "off" and not decisions_block:
        assert comments == []
        return
    [comment] = comments
    assert comment.decision_required
    assert comment.severity == Severity.BLOCKER
    assert (comment.path, comment.line) == ("docs/policy.md", 1)


def test_t4_no_valid_anchor_is_posted_inline_naming_its_place() -> None:
    near = _finding(path="app/export.py", line=40)
    elsewhere = _finding(path="docs/policy.md", line=3, title="Rule on the policy text")
    result = _result(near, elsewhere)
    rendered = render_review(result, DIFF, PublishOptions(commit_sha=HEAD))
    assert len(rendered.inline) == 2
    first, second = (item.comment for item in rendered.inline)
    assert (first.path, first.line) == ("app/export.py", 13)
    assert "`app/export.py:40`" in first.body
    assert (second.path, second.line) == ("app/export.py", 10)
    assert "`docs/policy.md:3`" in second.body
    assert "could not anchor" not in rendered.body
    for item in rendered.inline:
        assert _gate_counts_it(item.body)
    # Finishing again changes nothing.
    again = render_review(result, DIFF, PublishOptions(commit_sha=HEAD))
    assert [i.comment for i in again.inline] == [i.comment for i in rendered.inline]


def test_t4_a_diff_with_no_changed_line_keeps_it_in_the_body() -> None:
    """The named gap: nothing to anchor on, so the finding stays in the body."""
    result = _result(_finding(path="app/gone.py", line=1))
    rendered = render_review(result, DELETIONS_ONLY, PublishOptions(commit_sha=HEAD))
    assert rendered.inline == ()
    assert _BLOCKER_BADGE in rendered.body
    assert rd.REQUIRED_LINE in rendered.body


def test_t5_notes_and_ordinary_findings_are_unchanged() -> None:
    note = _finding(required=False, body="HUMAN ATTENTION: the owner may want to know.")
    ordinary = _finding(required=False, body="Fix the off-by-one.", severity=Severity.WARNING)
    limit = _finding(required=False, body="HUMAN ATTENTION: add a cap on rows.")
    kept, _ = attention_as_notes([note, ordinary, limit], [])
    assert [c.severity for c in kept] == [Severity.NITPICK, Severity.WARNING]
    text = format_comment_body(kept[0], bot_name="kory-source")
    assert "For information, does not block" in text
    assert rd.REQUIRED_LINE not in text
    assert rd.dispositions(_result(*kept), HEAD) == []


def test_t10_synthetic_unchecked_decision_note_now_blocks() -> None:
    """A synthetic copy of a gate note that once posted as 'does not block'."""
    finding = _finding(
        path="service/tools/source.py",
        line=389,
        severity=Severity.NITPICK,
        body=(
            "HUMAN ATTENTION: this changes which repositories the tool may read. "
            "The owner has not ruled on that scope; ask before merging."
        ),
        title="Owner must rule on the tool's repository scope",
    )
    diff = DIFF.replace("app/other.py", "service/tools/source.py").replace(
        "@@ -50,2 +50,3 @@", "@@ -388,2 +388,3 @@"
    )
    result = _result(finding)
    result.decisions_section = UNCHECKED
    kept, _ = attention_as_notes(result.comments, [])
    result.comments = kept
    rendered = render_review(result, diff, PublishOptions(commit_sha=HEAD))
    [item] = rendered.inline
    assert item.comment.severity == Severity.BLOCKER
    assert (item.comment.path, item.comment.line) == ("service/tools/source.py", 389)
    assert "For information, does not block" not in item.body
    assert _gate_counts_it(item.body)
    assert UNCHECKED in rendered.body
    assert [r["status"] for r in rd.dispositions(result, HEAD)] == [rd.STATUS_NEEDS_OWNER]


# ── T6 to T9, T11: dispositions, citations and the gate status ──


@pytest.fixture(params=BACKENDS)
def db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> Iterator[AppDatabase]:
    monkeypatch.setenv("MIRA_INDEX_DIR", str(tmp_path))
    with app_database(request.param, "") as database:
        yield database


class _GitHub:
    """A provider that records what it would write. ``fail`` names calls that raise."""

    def __init__(self) -> None:
        self.replies: list[tuple[int, str]] = []
        self.pr_comments: list[str] = []
        self.edits: dict[int, str] = {}
        self.reviews: dict[int, str] = {}
        self.statuses: list[tuple[str, str, str]] = []
        self.fail: set[str] = set()
        self.last_review_id = 0
        self.files = {
            ".claude/skills/investigate/SKILL.md": "# Investigate\n\n## Review mode\n\nRules.\n",
            ".claude/skills/review-pr/references/decisions.md": "Decision rules.\n",
        }
        self.file_refs: list[str] = []

    async def post_review(self, pr_info, rendered) -> list[int]:
        self.last_review_id = 900
        self.rendered = rendered
        self.reviews[900] = rendered.body
        return [100 + i for i in range(rendered.comment_count)]

    async def post_comment(self, pr_info, body) -> None:
        self.pr_comments.append(body)

    async def get_review_body(self, pr_info, review_id) -> str:
        return self.reviews[review_id]

    async def find_review_comment_id(self, pr_info, review_id, finding_key, head_sha):
        return None

    async def update_review(self, pr_info, review_id, body) -> None:
        if "update_review" in self.fail:
            raise RuntimeError("GitHub 502")
        self.reviews[review_id] = body

    async def find_review_with_marker(self, pr_info, marker):
        return None

    async def reply_to_review_comment(self, pr_info, comment_id, body) -> None:
        self.replies.append((comment_id, body))

    async def update_review_comment(self, pr_info, comment_id, body) -> None:
        if "update_review_comment" in self.fail:
            raise RuntimeError("GitHub 502")
        self.edits[comment_id] = body

    async def get_file_content(self, pr_info, path, ref) -> str:
        self.file_refs.append(ref)
        return self.files[path]

    async def post_commit_status(self, pr, sha, state, description, context, url) -> None:
        if "post_commit_status" in self.fail:
            raise RuntimeError("GitHub 502")
        self.statuses.append((sha, state, description))


class _Seat:
    """A mocked citation judge that normally reads the frozen explanation."""

    def __init__(
        self, rows: list[dict[str, Any]], head: str = HEAD, *, read_explanation: bool = True
    ) -> None:
        self.payload = {"mode": "review", "registry": "ok", "head": head, "rows": rows}
        self.read_explanation = read_explanation
        self.prompts: list[str] = []

    async def complete_agentic(self, messages, tools):
        self.prompts.append("\n".join(message["content"] for message in messages))
        if self.read_explanation and messages[-1]["role"] == "user":
            facts = json.loads(messages[-1]["content"])
            return {
                "tool_calls": [
                    {
                        "id": "explain",
                        "function": {
                            "name": "explain_pr_decisions",
                            "arguments": json.dumps(
                                {
                                    "repo": facts["repo"],
                                    "pr_number": facts["pr_number"],
                                    "expected_head_sha": facts["head"],
                                }
                            ),
                        },
                    }
                ]
            }
        return {
            "tool_calls": [
                {
                    "id": "1",
                    "function": {
                        "name": "submit_decisions",
                        "arguments": json.dumps(self.payload),
                    },
                }
            ]
        }


def _approved(
    decision_id: str = DECISION, clause: str = "Exports keep the legacy column order"
) -> dict:
    return {
        "decision_id": decision_id,
        "verdict": "changed-with-approval",
        "approval": "human",
        "human_clause": clause,
        "open_part": "",
    }


class _Registry:
    db = None
    clock = staticmethod(lambda: 0)

    def __init__(self, record: dict[str, Any] | None) -> None:
        self.record = record

    def get_visible(self, object_id, access):
        if self.record is None or object_id != self.record["id"]:
            raise LookupError(object_id)
        return dict(self.record)


def _record(**extra: Any) -> dict[str, Any]:
    return {
        "id": DECISION,
        "kind": "decision",
        "status": "recorded",
        "author_kind": "human",
        "authority_tier": "explicit_human",
        "title": "Export column order",
        "summary": STATEMENT,
        "body": "",
        **extra,
    }


@pytest.fixture(autouse=True)
def _plain_wording(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("mira.registry.wording.present", lambda db, payload, *a: payload)


async def _post(
    store: AutoReviewStore, provider: _GitHub, result: ReviewResult, head: str = HEAD
) -> int | None:
    row, _ = store.enqueue(
        platform="github",
        owner=OWNER,
        repo=REPO,
        pr_number=NUMBER,
        head_sha=head,
        base_sha=BASE,
        installation_id=1,
        role="gate",
        skill="review-gate",
    )
    job = store.claim_next("worker", lease_seconds=30, deadline_seconds=30)
    assert job is not None and job.id == row.id
    pr = _pr()
    pr.head_sha = head
    return await post_if_current(store, job.id, provider, pr, result, head, diff_text=DIFF)


def _two_required_and_a_blocker() -> ReviewResult:
    return _result(
        _finding(),
        _finding(path="app/other.py", line=51, title="Owner must rule on the added flag"),
        ReviewComment(
            path="app/other.py",
            line=51,
            end_line=None,
            severity=Severity.BLOCKER,
            category="bug",
            title="Null dereference",
            body="Fix it.",
            confidence=0.9,
        ),
    )


@pytest.mark.parametrize(
    ("required", "failed_attempts", "violation", "statuses_enabled", "status"),
    [
        (
            True,
            6,
            False,
            True,
            ("error", "Required review check incomplete: no verdict after retries"),
        ),
        (True, 6, False, False, None),
        (True, 0, True, True, ("failure", "1 blocker(s), 0 warning(s)")),
        (False, 6, False, True, ("success", "No blockers")),
        (True, 0, False, True, ("success", "No blockers")),
        (True, 3, False, True, ("success", "No blockers")),
        (True, 0, False, False, None),
    ],
)
@pytest.mark.usefixtures("clean_decision_review")
async def test_repository_check_outcome_reaches_the_github_gate(
    db, monkeypatch, required, failed_attempts, violation, statuses_enabled, status
):
    from tests.test_review_api import FakeSeat

    monkeypatch.setenv("MIRA_GITHUB_COMMIT_STATUS", "1" if statuses_enabled else "0")
    monkeypatch.setenv("MIRA_KORY_ALLOW_UNTRACED", "1")
    monkeypatch.setattr("mira.auto_review.store.SEAT_RETRY_DELAYS", (0, 0))
    pr = _pr()
    snapshot = FrozenSnapshot(
        meta=PullMeta(
            owner=OWNER,
            repo=REPO,
            number=NUMBER,
            title=pr.title,
            description=pr.description,
            state="open",
            head_sha=HEAD,
            head_ref=pr.head_branch,
            head_repo=f"{OWNER}/{REPO}",
            base_sha=BASE,
            base_ref=pr.base_branch,
            url=pr.url,
            author="contributor",
            changed_files=2,
        ),
        merge_base_sha=BASE,
        diff_text=DIFF,
        changed_paths=["app/export.py", "app/other.py"],
    )
    pack = yaml.safe_dump({**PACK, "human_decision_checks": ["reuse"] if required else []})

    async def default_branch_file(path, *, ref=None):
        return pack if path == RULE_PACK_PATH else None

    reader = SimpleNamespace(
        get_pull=AsyncMock(return_value=snapshot.meta),
        freeze=AsyncMock(return_value=snapshot),
        issue_comments=AsyncMock(return_value=[]),
        file_content=AsyncMock(return_value=""),
        default_branch_file=default_branch_file,
        tree=AsyncMock(return_value=snapshot.changed_paths),
        history=AsyncMock(return_value=[]),
    )
    seat = FakeSeat()
    seat.findings = []
    attempts = 0

    async def transport(request):
        nonlocal attempts
        body = request["body"]
        if body.get("close"):
            return {}
        prompt = body["prompt"]
        if "Never flag trivial boilerplate." not in prompt:
            return seat.respond(prompt)
        attempts += 1
        if attempts <= failed_attempts:
            raise RouterTransportError("seat busy", kind="seat_exhausted")
        comments = (
            [
                {
                    "path": "app/export.py",
                    "line": 12,
                    "category": "reuse",
                    "severity": "warning",
                    "title": "Reuse the helper",
                    "body": "Reuse the helper.",
                    "confidence": 0.9,
                    "existing_code": "new_column_order = True",
                }
            ]
            if violation
            else []
        )
        verdict = {"comments": comments, "summary": ""}
        if conversation_id := body.get("conversation_id"):
            return {
                "text": json.dumps({"tool": "submit_review", "arguments": verdict}),
                "actual_model": seat.actual_model,
                "conversation": {"id": conversation_id, "opened": True},
            }
        return {"text": json.dumps(verdict), "actual_model": seat.actual_model}

    def engine_factory(provider, _transport):
        engine = build_trial_engine(provider, transport)
        engine.llm._sleep = AsyncMock()
        return engine

    store = AutoReviewStore(db)
    store.enqueue(
        platform="github",
        owner=OWNER,
        repo=REPO,
        pr_number=NUMBER,
        head_sha=HEAD,
        base_sha=BASE,
        installation_id=1,
        role="gate",
        skill="review-gate",
    )
    job = store.claim_next("worker", lease_seconds=30, deadline_seconds=30)
    assert job is not None
    github = _GitHub()

    async def post(store, request_id, pr_info, result, head_sha):
        return await post_if_current(
            store, request_id, github, pr_info, result, head_sha, diff_text=DIFF
        )

    await execute_request(
        store, job, AsyncMock(return_value=reader), engine_factory=engine_factory, poster=post
    )

    assert attempts == min(failed_attempts + 1, 6)
    assert seat.prompts
    final = store.get(job.id)
    if required and failed_attempts == 6:
        assert final.state == "queued"
        assert final.seat_retry_count == 1
        # With no review or inline comments there is neither a gate review nor a 5/5.
        assert not github.reviews
        assert github.last_review_id == 0
    else:
        assert final.state == "posted"
        assert f"Reviewed head `{HEAD}`\nRole: gate" in github.reviews[900]
    assert github.statuses == ([(HEAD, *status)] if status else [])
    if required and failed_attempts == 6 and not statuses_enabled:
        retry = store.claim_next("worker", lease_seconds=30, deadline_seconds=30)
        assert retry is not None
        await execute_request(
            store, retry, AsyncMock(return_value=reader), engine_factory=engine_factory, poster=post
        )
        assert attempts == 7
        assert store.get(job.id).state == "posted"
        assert f"Reviewed head `{HEAD}`\nRole: gate" in github.reviews[900]
        assert not github.statuses


async def test_incomplete_gate_retry_neither_adopts_a_passing_review_nor_reuses_its_result(
    db, monkeypatch
):
    monkeypatch.setenv("MIRA_GITHUB_COMMIT_STATUS", "0")
    monkeypatch.setattr("mira.auto_review.store.SEAT_RETRY_DELAYS", (0,))
    store = AutoReviewStore(db)
    github = _GitHub()
    matching_review = render_secondary_review(_result(), HEAD, "gate").body
    github.reviews[900] = matching_review
    github.find_review_with_marker = AsyncMock(return_value=900)
    result = _result()
    result.required_check_incomplete = True

    store.enqueue(
        platform="github",
        owner=OWNER,
        repo=REPO,
        pr_number=NUMBER,
        head_sha=HEAD,
        base_sha=BASE,
        installation_id=1,
        role="gate",
        skill="review-gate",
    )
    job = store.claim_next("worker", lease_seconds=30, deadline_seconds=30)
    assert store.begin_post(job.id, result_json=dump_result(result), lease_owner=job.lease_owner)
    assert store.interrupt_expired(now=job.lease_expires_at + 1) == 1
    job = store.claim_next("worker", lease_seconds=30, deadline_seconds=30)
    assert job.retry_result_json
    assert job.verify_pending_post

    assert await post_if_current(store, job.id, github, _pr(), result, HEAD, diff_text=DIFF) is None
    job = store.claim_next("worker", lease_seconds=30, deadline_seconds=30)
    assert not job.retry_result_json
    assert not job.verify_pending_post
    assert await post_if_current(store, job.id, github, _pr(), result, HEAD, diff_text=DIFF) is None

    final = store.get(job.id)
    assert (final.state, final.error_code) == ("skipped", SEAT_RETRY_EXHAUSTED_CODE)
    github.find_review_with_marker.assert_not_awaited()
    assert github.reviews == {900: matching_review}
    assert not github.statuses


async def test_incomplete_blocker_review_can_adopt_its_own_comment(db, monkeypatch):
    monkeypatch.setenv("MIRA_GITHUB_COMMIT_STATUS", "1")
    github = _GitHub()
    result = _result(_finding())
    result.required_check_incomplete = True
    github.reviews[900] = render_secondary_review(result, HEAD, "gate", diff_text=DIFF).body
    github.find_review_with_marker = AsyncMock(
        side_effect=lambda pr, marker: 900 if marker in github.reviews[900] else None
    )

    assert await _post(AutoReviewStore(db), github, result) == 900
    assert github.last_review_id == 0
    assert github.statuses == [(HEAD, "failure", "1 blocker(s), 0 warning(s)")]


async def test_incomplete_gate_defers_a_failed_status_write_before_skipping(db, monkeypatch):
    monkeypatch.setenv("MIRA_GITHUB_COMMIT_STATUS", "1")
    monkeypatch.setattr("mira.auto_review.store.SEAT_RETRY_DELAYS", ())
    monkeypatch.setattr("mira.auto_review.poster.POST_RETRY_BASE_DELAY_SECONDS", 0)
    store = AutoReviewStore(db)
    github = _GitHub()
    result = _result()
    result.required_check_incomplete = True
    write = github.post_commit_status

    async def write_status(*args):
        current = store.get_by_head(OWNER, REPO, NUMBER, HEAD, role="gate")
        assert (current.state, current.posted_review_id) == ("running", "pending")
        if not current.post_attempts:
            raise GithubException(503, {"message": "temporarily unavailable"})
        await write(*args)

    github.post_commit_status = write_status
    with pytest.raises(ReviewPostDeferred):
        await _post(store, github, result)
    job = store.claim_next("next-worker", lease_seconds=30, deadline_seconds=30)
    assert job is not None
    resumed = load_result(job.retry_result_json)
    assert resumed is not None and resumed.required_check_incomplete
    assert (
        await post_if_current(store, job.id, github, _pr(), resumed, HEAD, diff_text=DIFF) is None
    )
    assert store.get(job.id).error_code == SEAT_RETRY_EXHAUSTED_CODE
    assert github.statuses == [
        (HEAD, "error", "Required review check incomplete: no verdict after retries")
    ]
    assert not github.reviews


async def test_t11_one_publish_route_records_each_required_finding(
    db: AppDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MIRA_GITHUB_COMMIT_STATUS", "1")
    store = AutoReviewStore(db)
    github = _GitHub()
    assert await _post(store, github, _two_required_and_a_blocker()) == 900
    rows = store.dispositions_for_head(OWNER, REPO, NUMBER, HEAD)
    assert [(r.comment_id, r.status, r.role) for r in rows] == [
        (100, rd.STATUS_NEEDS_OWNER, "gate"),
        (101, rd.STATUS_NEEDS_OWNER, "gate"),
    ]
    assert rows[0].base_sha == BASE
    assert rows[0].gate_blockers == 3
    assert _BLOCKER_BADGE in rows[0].body
    assert github.statuses == [(HEAD, "failure", "3 blocker(s), 0 warning(s)")]


@pytest.mark.parametrize("incomplete", [False, True])
@pytest.mark.parametrize("has_repository_skills", [False, True])
async def test_t6_a_live_owner_decision_resolves_that_finding_for_that_head(
    db: AppDatabase, monkeypatch: pytest.MonkeyPatch, incomplete: bool, has_repository_skills: bool
) -> None:
    monkeypatch.setenv("MIRA_GITHUB_COMMIT_STATUS", "1")
    store = AutoReviewStore(db)
    github = _GitHub()
    if not has_repository_skills:
        github.files.clear()
    result = _result(_finding())
    result.required_check_incomplete = incomplete
    if incomplete:
        result.summary = "The seat reported Confidence: 5/5 before the required check."
        result.comments[0].body += " The seat reported Confidence: 5/5 before the required check."
    await _post(store, github, result)
    assert github.statuses == [(HEAD, "failure", "1 blocker(s), 0 warning(s)")]
    if incomplete:
        assert f"Reviewed head `{HEAD}`\nRole: incomplete" in github.reviews[900]
        assert "Confidence: 5/5" not in github.reviews[900]
        assert "Confidence: 5/5" not in github.rendered.body_with_all_findings
        assert _gate_counts_it(github.rendered.inline[0].body)
        assert "Role: gate" not in github.rendered.inline[0].body
        assert "Confidence: 5/5" not in github.rendered.inline[0].body
    seat = _Seat([_approved()])
    handled = await rd.handle_thread_reply(
        store,
        github,
        _pr(),
        100,
        f"`@kory-source` {DECISION} the owner ruled on this order.",
        llm=seat,
        registry=_Registry(_record()),
    )
    assert handled
    [row] = store.dispositions_for_head(OWNER, REPO, NUMBER, HEAD)
    assert (row.status, row.decision_id) == (rd.STATUS_RESOLVED, DECISION)
    assert "the owner ruled on this order" in row.reason
    edited = github.edits[100]
    assert _BLOCKER_BADGE not in edited
    assert f"{rd.RESOLVED_BADGE} `{DECISION}`" in edited
    assert not _gate_counts_it(edited)
    assert github.replies[-1][0] == 100 and github.replies[-1][1].startswith("Accepted")
    expected = (
        ("error", "Required review check incomplete: no verdict after retries")
        if incomplete
        else ("success", "No blockers")
    )
    assert github.statuses[-1] == (HEAD, *expected)
    # The judgment looked for supplemental context at the frozen base.
    assert set(github.file_refs) == {BASE}
    assert ("Decision rules." in seat.prompts[0]) is has_repository_skills


async def test_t7_clearing_one_leaves_the_others_in_force(
    db: AppDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MIRA_GITHUB_COMMIT_STATUS", "1")
    store = AutoReviewStore(db)
    github = _GitHub()
    await _post(store, github, _two_required_and_a_blocker())
    await rd.handle_thread_reply(
        store,
        github,
        _pr(),
        100,
        f"{DECISION} the owner ruled on this order.",
        llm=_Seat([_approved()]),
        registry=_Registry(_record()),
    )
    statuses = [r.status for r in store.dispositions_for_head(OWNER, REPO, NUMBER, HEAD)]
    assert statuses == [rd.STATUS_RESOLVED, rd.STATUS_NEEDS_OWNER]
    assert 101 not in github.edits
    assert github.statuses[-1] == (HEAD, "failure", "2 blocker(s), 0 warning(s)")


@pytest.mark.parametrize(
    ("record", "rows", "text", "why"),
    [
        (_record(author_kind="agent", authority_tier="agent_authored"), None, None, "agent"),
        (_record(status="retired"), None, None, "not live"),
        (_record(kind="work"), None, None, "not a decision"),
        (None, None, None, "No visible decision"),
        (_record(), [_approved("dec_other")], None, "did not connect"),
        (
            _record(),
            [{"decision_id": DECISION, "verdict": "insufficient-evidence"}],
            None,
            "did not judge",
        ),
        (_record(), [_approved(clause="Exports keep a different order")], None, "own words"),
        (
            _record(),
            [{**_approved(), "open_part": "Whether imports keep the order too."}],
            None,
            "Still open: Whether imports keep the order too. This finding",
        ),
        (
            _record(),
            [
                _approved(),
                {
                    "decision_id": DECISION,
                    "verdict": "insufficient-evidence",
                    "open_part": "Whether imports keep the order too.",
                },
            ],
            None,
            "Still open: Whether imports keep the order too. This finding",
        ),
        (
            _record(),
            [
                {
                    "decision_id": DECISION,
                    "verdict": "insufficient-evidence",
                    "open_part": "Whether imports keep the order too.",
                },
                _approved(),
            ],
            None,
            "Still open: Whether imports keep the order too. This finding",
        ),
        (_record(), [_approved()], f"{DECISION}", "reason"),
        (_record(), [_approved()], "the owner said so", "Cite the decision id"),
    ],
)
async def test_t8_a_bad_or_unjudged_citation_leaves_the_blocker(
    db: AppDatabase,
    monkeypatch: pytest.MonkeyPatch,
    record: dict | None,
    rows: list | None,
    text: str | None,
    why: str,
) -> None:
    monkeypatch.setenv("MIRA_GITHUB_COMMIT_STATUS", "1")
    store = AutoReviewStore(db)
    github = _GitHub()
    await _post(store, github, _result(_finding()))
    before = list(github.statuses)
    await rd.handle_thread_reply(
        store,
        github,
        _pr(),
        100,
        text or f"{DECISION} the owner ruled on this order.",
        llm=_Seat(rows or [_approved()]),
        registry=_Registry(record),
    )
    [row] = store.dispositions_for_head(OWNER, REPO, NUMBER, HEAD)
    assert row.status == rd.STATUS_NEEDS_OWNER
    assert github.edits == {}
    assert github.statuses == before
    assert why in github.replies[-1][1]
    assert "stays a Blocker" in github.replies[-1][1]
    if text != "the owner said so":
        assert rd.STILL_OPEN in github.replies[-1][1]


# ── An earlier ruling settles a neighbouring case (HAI-16852) ──

NEIGHBOUR = _record(
    title="Reports keep the legacy column order",
    summary="Reports keep the legacy column order.",
    rationale="Readers load these files by column position.",
)


async def _cite_neighbour(
    db: AppDatabase, row: dict[str, Any], finding: ReviewComment | None = None
) -> tuple[Any, _GitHub, _Seat]:
    store = AutoReviewStore(db)
    github = _GitHub()
    await _post(store, github, _result(finding or _finding()))
    seat = _Seat([row])
    await rd.handle_thread_reply(
        store,
        github,
        _pr(),
        100,
        f"{DECISION} the same choice was made for reports.",
        llm=seat,
        registry=_Registry(NEIGHBOUR),
    )
    [stored] = store.dispositions_for_head(OWNER, REPO, NUMBER, HEAD)
    return stored, github, seat


@pytest.mark.parametrize(
    "clause",
    ["Reports keep the legacy column order", "Readers load these files by column position."],
    ids=["choice", "reason"],
)
async def test_a_ruling_on_a_neighbouring_case_settles_the_finding(
    db: AppDatabase, clause: str
) -> None:
    row, github, seat = await _cite_neighbour(db, _approved(clause=clause))
    assert (row.status, row.decision_id) == (rd.STATUS_RESOLVED, DECISION)
    assert github.replies[-1][1].startswith("Accepted")
    # The judge is told the rule, and reads the reason next to the choice.
    assert "the same choice for a neighbouring case" in seat.prompts[0]
    assert "Readers load these files by column position." in seat.prompts[0]


@pytest.mark.parametrize("nothing", ["", "None", "Nothing."])
def test_a_judgment_that_says_nothing_is_open_is_accepted(nothing: str) -> None:
    payload = {"registry": "ok", "rows": [{**_approved(), "open_part": nothing}]}
    assert rd.verdict_refusal(payload, DECISION, STATEMENT) == ""


@pytest.mark.parametrize("extra", [{}, {"open_part": None}, {"open_part": []}])
def test_a_judgment_that_does_not_say_what_is_open_is_refused(extra: dict) -> None:
    row = {key: value for key, value in _approved().items() if key != "open_part"}
    payload = {"registry": "ok", "rows": [{**row, **extra}]}
    assert "whether anything stays open" in rd.verdict_refusal(payload, DECISION, STATEMENT)


def test_a_judgment_with_only_a_period_in_its_open_part_is_refused() -> None:
    payload = {"registry": "ok", "rows": [{**_approved(), "open_part": "."}]}
    assert "did not judge" in rd.verdict_refusal(payload, DECISION, STATEMENT)


@pytest.mark.parametrize(
    "part",
    ["Contradicts a human decision", "**Contradicts a human decision**", "@someone", "FYI:"],
)
async def test_an_open_part_that_cleaning_removes_still_refuses(db: AppDatabase, part: str) -> None:
    row, github, _seat = await _cite_neighbour(
        db, {**_approved(clause="Reports keep the legacy column order"), "open_part": part}
    )
    assert row.status == rd.STATUS_NEEDS_OWNER
    assert github.edits == {}
    assert rd.STILL_OPEN in github.replies[-1][1]
    assert "stays a Blocker" in github.replies[-1][1]


async def test_a_neighbouring_ruling_still_needs_its_exact_quote(db: AppDatabase) -> None:
    row, github, _seat = await _cite_neighbour(db, _approved(clause="Files keep their order"))
    assert row.status == rd.STATUS_NEEDS_OWNER
    assert "own words" in github.replies[-1][1]
    assert "Still open: Owner must rule on the export column order." in github.replies[-1][1]


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("Choose the export order @someone\nfor reports.", "Choose the export order for reports."),
        ("@someone", "the whole finding."),
    ],
)
async def test_citation_refusal_cleans_the_fallback_title(
    db: AppDatabase, title: str, expected: str
) -> None:
    row, github, _seat = await _cite_neighbour(
        db, _approved(clause="Files keep their order"), _finding(title=title)
    )
    assert row.status == rd.STATUS_NEEDS_OWNER
    reply = github.replies[-1][1]
    assert f"Still open: {expected} This finding stays a Blocker." in reply
    assert "@someone" not in reply
    assert "\n" not in reply


async def test_a_ruling_on_an_unrelated_choice_is_refused_naming_the_open_part(
    db: AppDatabase,
) -> None:
    row, github, seat = await _cite_neighbour(
        db,
        {
            "decision_id": DECISION,
            "verdict": "insufficient-evidence",
            "open_part": "HUMAN ATTENTION: @someone Who may download an export.",
        },
        _finding(title="Owner must rule on who may download an export"),
    )
    assert "a decision on a different choice settles nothing here" in seat.prompts[0]
    assert row.status == rd.STATUS_NEEDS_OWNER
    assert github.edits == {}
    # The judge's sentence pings nobody and opens no line a gate would exempt.
    assert "Still open: Who may download an export. This finding stays" in github.replies[-1][1]


def _parsed(*, options: dict[str, bool] | None = None, **fields: Any) -> ReviewComment:
    raw = {
        "path": "app/export.py",
        "line": 12,
        "severity": "blocker",
        "category": "uncovered-choice",
        "title": "Choose the export order",
        "body": "Choose the order that serves the stated goal and record it.",
        "confidence": 0.9,
        **fields,
    }
    response = LLMReviewResponse(comments=[LLMComment(**raw)])
    [comment] = convert_to_review_comments(
        response, valid_paths={"app/export.py"}, **(options or {})
    )
    return comment


@pytest.fixture
def _checks_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KORY_SOURCE_DECISION_CHECKS", "on")


@pytest.mark.usefixtures("_checks_on")
def test_a_finding_whose_only_reason_is_a_missing_decision_is_a_warning() -> None:
    comment = _parsed(decision_missing=True)
    assert (comment.severity, comment.decision_required) == (Severity.WARNING, False)
    result = _result(comment)
    [posted] = finish_review(result, DIFF).inline_comments
    assert posted.severity == Severity.WARNING
    assert rd.dispositions(result, HEAD) == []
    assert not _gate_counts_it(format_comment_body(posted, "kory-source"))


def test_with_the_checks_off_a_missing_decision_is_a_note(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("KORY_SOURCE_DECISION_CHECKS", "off")
    comment = _parsed(decision_missing=True)
    assert not comment.decision_required
    assert comment.body.startswith("HUMAN ATTENTION: No decision covers this.")
    [[note], _issues] = attention_as_notes([comment], [])
    assert note.severity == Severity.NITPICK
    # A reason of its own, or a pass that does not read the mark, keeps the severity.
    assert _parsed(decision_missing=True, category="bug").severity == Severity.BLOCKER
    kept = _parsed(decision_missing=True, options={"undecided_as_note": False})
    assert kept.severity == Severity.BLOCKER


@pytest.mark.parametrize("checks", ["on", "off"])
@pytest.mark.parametrize("category", ["configuration", "performance", "other"])
def test_the_missing_mark_requires_the_uncovered_choice_category(
    monkeypatch: pytest.MonkeyPatch, checks: str, category: str
) -> None:
    monkeypatch.setenv("KORY_SOURCE_DECISION_CHECKS", checks)
    comment = _parsed(decision_missing=True, category=category)
    [[posted], _issues] = attention_as_notes([comment], [])
    assert posted.severity == Severity.BLOCKER


@pytest.mark.usefixtures("_checks_on")
@pytest.mark.parametrize(
    ("fields", "options"),
    [
        ({"decision_required": True}, {}),
        ({"category": "security"}, {}),
        ({"category": "bug"}, {}),
        ({}, {"undecided_as_note": False}),
        ({"decision_required": True}, {"undecided_as_note": False}),
        ({}, {"decisions_block": True}),
        ({"decision_required": True}, {"decisions_block": True}),
    ],
    ids=[
        "both-marks",
        "security-finding",
        "defect",
        "security-pass",
        "security-pass-both-marks",
        "repository-pass",
        "repository-pass-both-marks",
    ],
)
def test_the_missing_mark_never_weakens_another_reason(fields: dict, options: dict) -> None:
    comment = _parsed(decision_missing=True, options=options, **fields)
    assert comment.severity == Severity.BLOCKER
    assert comment.decision_required is fields.get("decision_required", False)


@pytest.mark.usefixtures("_checks_on")
def test_a_change_against_a_ruling_still_blocks() -> None:
    comment = _parsed(title="Goes against the ruling on export order", decision_required=True)
    assert comment.decision_required and comment.severity == Severity.BLOCKER
    [row] = required_comments(_review(_row("Changes the order.", DECISION)))
    assert row.severity == Severity.BLOCKER and row.decision_id == DECISION


@pytest.mark.parametrize(
    ("evidence", "submitted_head", "accepted"),
    [
        (None, HEAD, False),
        (AccessDenied(), HEAD, True),
        ({"revision_bound": True, "pr": {"base_sha": BASE, "head_sha": HEAD}}, HEAD, True),
        ({"revision_bound": True, "pr": {"base_sha": HEAD_NEXT, "head_sha": HEAD}}, HEAD, False),
        ({"revision_bound": False, "pr": {"base_sha": BASE, "head_sha": HEAD_NEXT}}, HEAD, False),
        ({"pr": {}}, HEAD, False),
        ({"revision_bound": True, "pr": {"base_sha": BASE, "head_sha": HEAD}}, HEAD_NEXT, False),
    ],
    ids=[
        "skipped-explanation",
        "access-denied",
        "frozen",
        "wrong-base",
        "wrong-evidence-head",
        "missing-head",
        "wrong-submitted-head",
    ],
)
async def test_citation_requires_checked_explanation(
    monkeypatch: pytest.MonkeyPatch,
    evidence: dict | AccessDenied | None,
    submitted_head: str,
    accepted: bool,
) -> None:
    explain = (
        AsyncMock(side_effect=evidence)
        if isinstance(evidence, AccessDenied)
        else AsyncMock(return_value=evidence)
    )
    monkeypatch.setattr("mira.registry.questions.QuestionService.explain_pr_decisions", explain)

    refusal = await rd.judge_citation(
        _Seat([_approved()], submitted_head, read_explanation=evidence is not None),
        _Registry(_record()),
        _GitHub(),
        repo=f"{OWNER}/{REPO}",
        pr_number=NUMBER,
        base=BASE,
        head=HEAD,
        finding={},
        decision_id=DECISION,
        reason="The owner ruled on this order.",
    )
    if evidence is None:
        explain.assert_not_awaited()
    else:
        explain.assert_awaited_once()
        assert explain.call_args.kwargs["expected_head_sha"] == HEAD
    assert refusal == ("" if accepted else "The decision rules gave no judgment for this head.")


async def test_citation_judge_can_continue_a_decision_search(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    explain = AsyncMock(
        return_value={
            "revision_bound": True,
            "pr": {"head_sha": HEAD, "base_sha": BASE},
        }
    )
    monkeypatch.setattr("mira.registry.questions.QuestionService.explain_pr_decisions", explain)
    registry = _Registry(_record())
    ids = [f"dec_{index:012x}" for index in range(20)] + [DECISION]
    search = MagicMock(return_value=([_record(id=oid, body=STATEMENT) for oid in ids], False))
    monkeypatch.setattr(registry, "search_page", search, raising=False)
    monkeypatch.setattr("mira.registry.review_decisions.present", lambda db, payload: payload)

    class PagingSeat(_Seat):
        async def complete_agentic(self, messages, tools):
            last_message = messages[-1]
            args = {"query": "column order"}
            if last_message.get("tool_call_id") == "page-1":
                first = json.loads(last_message["content"])
                assert [row["id"] for row in first["items"]] == ids[:20]
                assert first["has_more"]
                assert all("body" not in row for row in first["items"])
                args["cursor"] = first["next_cursor"]
                call_id = "page-2"
            elif last_message.get("tool_call_id") == "explain":
                schema = next(
                    tool["function"]
                    for tool in tools
                    if tool["function"]["name"] == "search_decisions"
                )
                assert "cursor" in schema["parameters"]["properties"]
                call_id = "page-1"
            else:
                if last_message.get("tool_call_id") == "page-2":
                    second = json.loads(last_message["content"])
                    assert [row["id"] for row in second["items"]] == [DECISION]
                    assert not second["has_more"]
                return await super().complete_agentic(messages, tools)
            return {
                "tool_calls": [
                    {
                        "id": call_id,
                        "function": {"name": "search_decisions", "arguments": json.dumps(args)},
                    }
                ]
            }

    refusal = await rd.judge_citation(
        PagingSeat([_approved()]),
        registry,
        _GitHub(),
        repo=f"{OWNER}/{REPO}",
        pr_number=NUMBER,
        base=BASE,
        head=HEAD,
        finding={},
        decision_id=DECISION,
        reason="The owner ruled on this order.",
    )
    assert refusal == ""
    assert search.call_count == 2


async def test_a_citation_answer_with_no_room_in_the_request_is_not_sent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    evidence = {
        "revision_bound": True,
        "pr": {"head_sha": HEAD, "base_sha": BASE},
        "findings": ["x" * 6_000],
    }
    explain = AsyncMock(return_value=evidence)
    monkeypatch.setattr("mira.registry.questions.QuestionService.explain_pr_decisions", explain)
    # Room for one answer in each request, not two.
    monkeypatch.setattr("mira.auto_review.store.MAX_SEAT_BODY_BYTES", 256 * 1024 + 10_000)
    seen: list[list[str]] = []

    class _TwiceSeat(_Seat):
        async def complete_agentic(self, messages, tools):
            answers = [m["content"] for m in messages if m["role"] == "tool"]
            seen.append(["Not sent" if "Not sent" in a else "sent" for a in answers])
            if len(seen) == 1:
                call = (await super().complete_agentic(messages, tools))["tool_calls"][0]
                return {"tool_calls": [call, {**call, "id": "explain-2"}]}
            return await super().complete_agentic(messages, tools)

    refusal = await rd.judge_citation(
        _TwiceSeat([_approved()]),
        _Registry(_record()),
        _GitHub(),
        repo=f"{OWNER}/{REPO}",
        pr_number=NUMBER,
        base=BASE,
        head=HEAD,
        finding={},
        decision_id=DECISION,
        reason="The owner ruled on this order.",
    )
    assert refusal == ""
    assert seen == [[], ["sent", "Not sent"]]


async def test_t8_no_seat_means_unjudged_and_still_blocked(
    db: AppDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = AutoReviewStore(db)
    github = _GitHub()
    await _post(store, github, _result(_finding()))
    monkeypatch.setattr(rd, "citation_llm", lambda: None)
    await rd.handle_thread_reply(
        store, github, _pr(), 100, f"{DECISION} ruled.", registry=_Registry(_record())
    )
    [row] = store.dispositions_for_head(OWNER, REPO, NUMBER, HEAD)
    assert row.status == rd.STATUS_NEEDS_OWNER
    assert "No review seat" in github.replies[-1][1]


@pytest.fixture
def review_seats(db: AppDatabase, monkeypatch: pytest.MonkeyPatch) -> AutoReviewStore:
    """A server that runs automatic reviews, whose configured provider has no key."""
    monkeypatch.setenv("MIRA_KORY_ALLOW_UNTRACED", "1")
    monkeypatch.delenv("LLM_OTLP_ENDPOINT", raising=False)
    store = AutoReviewStore(db)
    monkeypatch.setattr("mira.auto_review.runner._executor", SimpleNamespace(store=store))
    monkeypatch.setattr("mira.auto_review.runner.WORK_POLL_SECONDS", 0.01)
    monkeypatch.setattr(
        "mira.config.load_config", lambda: MiraConfig(llm=LLMConfig(provider="openrouter"))
    )
    for name in ("OPENROUTER_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    return store


async def test_a_citation_is_judged_on_the_review_seats_without_a_model_key(
    review_seats: AutoReviewStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, github = review_seats, _GitHub()
    await _post(store, github, _result(_finding()))
    evidence = {
        "revision_bound": True,
        "pr": {"head_sha": HEAD, "base_sha": BASE},
        "findings": ["frozen explanation evidence"],
    }
    monkeypatch.setattr(
        "mira.registry.questions.QuestionService.explain_pr_decisions",
        AsyncMock(return_value=evidence),
    )
    explain = {"repo": f"{OWNER}/{REPO}", "pr_number": NUMBER, "expected_head_sha": HEAD}
    verdict = {"mode": "review", "registry": "ok", "head": HEAD, "rows": [_approved()]}
    prompts: list[str] = []

    async def seats() -> None:
        # A different worker answers each call.
        for worker, answer in (
            ("worker-1", {"tool": "explain_pr_decisions", "arguments": explain}),
            ("worker-2", {"tool": "submit_decisions", "arguments": verdict}),
        ):
            while (work := store.claim_work(worker)) is None:
                await asyncio.sleep(0.01)
            prompts.append(work.prompt)
            assert store.answer_work(
                work.id,
                text=json.dumps(answer),
                actual_model="example/model",
                worker=worker,
                claim_id=work.claim_id,
            )

    answering = asyncio.create_task(seats())
    try:
        async with asyncio.timeout(20):
            await rd.handle_thread_reply(
                store,
                github,
                _pr(),
                100,
                f"{DECISION} the owner ruled on this order.",
                registry=_Registry(_record()),
            )
    finally:
        answering.cancel()
    [row] = store.dispositions_for_head(OWNER, REPO, NUMBER, HEAD)
    assert row.status == rd.STATUS_RESOLVED
    assert github.replies[-1][1].startswith("Accepted")
    # The second worker has no session to continue, so it gets the whole request.
    first, second = prompts
    assert STATEMENT in first
    assert "tool result for" not in first
    for part in (rd._CITATION_INSTRUCTIONS, "the owner ruled on this order.", STATEMENT):
        assert part in second
    answer = second.split("tool result for `router_call_1`", 1)[1]
    assert "frozen explanation evidence" in answer


async def test_a_citation_no_seat_picks_up_is_answered_and_still_blocks(
    review_seats: AutoReviewStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, github = review_seats, _GitHub()
    await _post(store, github, _result(_finding()))
    monkeypatch.setattr("mira.auto_review.config.CALL_TIMEOUT_SECONDS", 1)
    async with asyncio.timeout(20):
        await rd.handle_thread_reply(
            store, github, _pr(), 100, f"{DECISION} ruled.", registry=_Registry(_record())
        )
    [work] = store.work_for_request("")
    assert (work.state, work.error_code) == ("failed", "timeout")
    [row] = store.dispositions_for_head(OWNER, REPO, NUMBER, HEAD)
    assert row.status == rd.STATUS_NEEDS_OWNER
    assert "could not be judged" in github.replies[-1][1]
    assert "stays a Blocker" in github.replies[-1][1]


@pytest.mark.parametrize("automatic_reviews", [True, False])
def test_a_citation_uses_the_configured_provider_that_can_answer(
    review_seats: AutoReviewStore, monkeypatch: pytest.MonkeyPatch, automatic_reviews: bool
) -> None:
    if automatic_reviews:
        monkeypatch.setenv("OPENROUTER_API_KEY", "example-key")
    else:
        monkeypatch.setattr("mira.auto_review.runner._executor", None)
    monkeypatch.setattr("mira.dashboard.api._app_db", None)
    config = LLMConfig(provider="openrouter", model="example/base", review_model="example/review")
    monkeypatch.setattr("mira.config.load_config", lambda: MiraConfig(llm=config))
    llm = rd.citation_llm()
    assert isinstance(llm, LLMProvider)
    assert (llm.config.provider, llm.config.model) == ("openrouter", "example/review")


async def test_a_reply_on_another_comment_is_not_handled(db: AppDatabase) -> None:
    store = AutoReviewStore(db)
    github = _GitHub()
    await _post(store, github, _result(_finding()))
    assert not await rd.handle_thread_reply(store, github, _pr(), 555, f"{DECISION} why")
    assert github.replies == []


async def test_t9_a_new_head_starts_open_and_is_judged_again(
    db: AppDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MIRA_GITHUB_COMMIT_STATUS", "1")
    store = AutoReviewStore(db)
    github = _GitHub()
    await _post(store, github, _result(_finding()))
    await rd.handle_thread_reply(
        store,
        github,
        _pr(),
        100,
        f"{DECISION} the owner ruled on this order.",
        llm=_Seat([_approved()]),
        registry=_Registry(_record()),
    )
    assert store.disposition_by_comment(OWNER, REPO, NUMBER, 100).status == rd.STATUS_RESOLVED
    next_github = _GitHub()
    await _post(store, next_github, _result(_finding()), head=HEAD_NEXT)
    [row] = store.dispositions_for_head(OWNER, REPO, NUMBER, HEAD_NEXT)
    assert row.status == rd.STATUS_NEEDS_OWNER
    assert next_github.statuses[-1][1] == "failure"
    # Decision-pass findings of the old head are dropped before the new head runs.
    carried = _result(_finding(), required_comments_from_row())
    assert [c.source_pass for c in without_decision_pass(carried).comments] == ["main"]


def required_comments_from_row() -> ReviewComment:
    [comment] = required_comments(
        {
            "mode": "review",
            "registry": "ok",
            "rows": [
                {
                    "verdict": "contradicted-without-approval",
                    "decision_id": DECISION,
                    "behavior": "Changes the order.",
                    "screening": ACCESS_RULE,
                }
            ],
        }
    )
    return comment


def test_parse_citation() -> None:
    assert rd.parse_citation("@kory-source dec_ab12 the owner ruled") == (
        "dec_ab12",
        "the owner ruled",
    )
    assert rd.parse_citation("no id here") is None
    assert rd.parse_citation("predec_ab12 nope") is None


def test_clean_text_leaves_no_exempt_opening() -> None:
    text = "  **HUMAN ATTENTION:** HUMAN ATTENTION: pick one\nFYI — for the author\nok"
    cleaned = rd.clean_text(text)
    assert not any(_EXEMPT_LINE.match(line) for line in cleaned.splitlines())
    assert "FYI" not in cleaned
    assert "pick one" in cleaned


# ── Publishing an accepted resolution is recoverable and idempotent ──


async def _accept(store: AutoReviewStore, github: _GitHub, comment_id: int = 100) -> None:
    await rd.handle_thread_reply(
        store,
        github,
        _pr(),
        comment_id,
        f"{DECISION} the owner ruled on this order.",
        llm=_Seat([_approved()]),
        registry=_Registry(_record()),
    )


def _providers(github: _GitHub):
    return lambda installation_id: github


async def test_a_failed_badge_edit_keeps_blocker_and_gate_until_a_retry(
    db: AppDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MIRA_GITHUB_COMMIT_STATUS", "1")
    store = AutoReviewStore(db)
    github = _GitHub()
    await _post(store, github, _two_required_and_a_blocker())
    github.fail = {"update_review_comment"}
    await _accept(store, github)
    first, second = store.dispositions_for_head(OWNER, REPO, NUMBER, HEAD)
    # The resolution is recorded, but nothing claims it is published.
    assert (first.status, first.comment_synced) == (rd.STATUS_RESOLVED, 0)
    assert github.edits == {}
    assert {status for _, status, _ in github.statuses} == {"failure"}
    assert github.statuses[-1] == (HEAD, "failure", "3 blocker(s), 0 warning(s)")
    assert "still shows as a Blocker" in github.replies[-1][1]
    assert first.publish_retry_at > 0
    # The sweep is not due yet; once it is, it publishes in order.
    assert await rd.reconcile_resolutions(store, _providers(github)) == 0
    github.fail = set()
    assert store.unpublished_resolutions(now=first.publish_retry_at + 1)
    monkeypatch.setattr("mira.auto_review.store.time.time", lambda: first.publish_retry_at + 1)
    assert await rd.reconcile_resolutions(store, _providers(github)) == 1
    assert f"{rd.RESOLVED_BADGE} `{DECISION}`" in github.edits[100]
    assert 101 not in github.edits
    assert github.statuses[-1] == (HEAD, "failure", "2 blocker(s), 0 warning(s)")
    first, second = store.dispositions_for_head(OWNER, REPO, NUMBER, HEAD)
    assert (first.comment_synced, first.status_synced) == (1, 1)
    assert second.status == rd.STATUS_NEEDS_OWNER
    # Publishing again changes nothing.
    edits, statuses = dict(github.edits), list(github.statuses)
    assert await rd.reconcile_resolutions(store, _providers(github)) == 0
    assert (github.edits, github.statuses) == (edits, statuses)


async def test_a_failed_gate_status_is_retried_by_a_later_reply(
    db: AppDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MIRA_GITHUB_COMMIT_STATUS", "1")
    store = AutoReviewStore(db)
    github = _GitHub()
    await _post(store, github, _result(_finding()))
    github.fail = {"post_commit_status"}
    await _accept(store, github)
    [row] = store.dispositions_for_head(OWNER, REPO, NUMBER, HEAD)
    assert (row.comment_synced, row.status_synced) == (1, 0)
    assert f"{rd.RESOLVED_BADGE} `{DECISION}`" in github.edits[100]
    assert github.statuses == [(HEAD, "failure", "1 blocker(s), 0 warning(s)")]
    assert "gate status could not be refreshed" in github.replies[-1][1]
    github.fail = set()
    # A later reply on the resolved finding publishes what is missing.
    await rd.handle_thread_reply(store, github, _pr(), 100, "retry", llm=_Seat([]))
    assert github.statuses[-1] == (HEAD, "success", "No blockers")
    assert github.replies[-1][1].startswith("Accepted")
    [row] = store.dispositions_for_head(OWNER, REPO, NUMBER, HEAD)
    assert (row.comment_synced, row.status_synced) == (1, 1)


# ── Finding identity survives anchoring and storage ──


def _row(behavior: str, decision_id: str) -> dict[str, Any]:
    return {
        "verdict": "contradicted-without-approval",
        "decision_id": decision_id,
        "behavior": behavior,
        "confidence": 0.8,
        "screening": ACCESS_RULE,
    }


async def test_two_decision_findings_on_one_line_stay_distinct(
    db: AppDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MIRA_GITHUB_COMMIT_STATUS", "1")
    payload = {
        "mode": "review",
        "registry": "ok",
        "rows": [_row("Changes the order.", DECISION), _row("Drops a column.", "dec_other")],
    }
    comments = required_comments(payload)
    assert {c.title for c in comments} == {comments[0].title}
    store = AutoReviewStore(db)
    github = _GitHub()
    result = _result(*comments)
    await _post(store, github, result)
    places = {(c.path, c.line) for c in result.comments}
    assert len(places) == 1
    rows = store.dispositions_for_head(OWNER, REPO, NUMBER, HEAD)
    assert len(rows) == 2
    assert len({r.finding_key for r in rows}) == 2
    assert {r.comment_id for r in rows} == {100, 101}
    # Clearing one leaves the other.
    await _accept(store, github, 100)
    statuses = sorted(r.status for r in store.dispositions_for_head(OWNER, REPO, NUMBER, HEAD))
    assert statuses == [rd.STATUS_OPEN, rd.STATUS_RESOLVED]
    assert github.statuses[-1][1] == "failure"


@pytest.mark.parametrize("line", [12, None])
async def test_github_same_line_findings_route_citations_to_their_own_threads(
    db: AppDatabase, monkeypatch: pytest.MonkeyPatch, line: int | None
) -> None:
    monkeypatch.setenv("MIRA_GITHUB_COMMIT_STATUS", "1")
    store = AutoReviewStore(db)
    client = MagicMock()
    pull = client.get_repo.return_value.get_pull.return_value
    pull.head.sha = HEAD
    transport = GitHubProvider(token="test-token")
    monkeypatch.setattr(transport, "_make_single_post_client", lambda token: client)
    github = _GitHub()
    github.post_review = transport.post_review

    def create_review(**kwargs):
        comments = kwargs["comments"]
        posted = [
            SimpleNamespace(
                id=100 + index, line=line, original_line=None, path=item["path"], body=item["body"]
            )
            for index, item in enumerate(comments)
        ]
        pull.get_single_review_comments.return_value = list(reversed(posted))
        return SimpleNamespace(id=900)

    pull.create_review.side_effect = create_review
    result = _result(_finding(), _finding(title="Owner must rule on the added flag"))
    await _post(store, github, result)
    first, second = result.comments
    for index, finding in enumerate(result.comments):
        row = store.disposition_by_comment(OWNER, REPO, NUMBER, 100 + index)
        assert row is not None
        assert (row.finding_key, row.head_sha) == (rd.finding_key(finding), HEAD)

    monkeypatch.setattr(rd, "disposition_store", lambda: store)
    monkeypatch.setattr("mira.registry.get_registry", lambda **kwargs: _Registry(_record()))
    monkeypatch.setattr(rd, "citation_llm", lambda: _Seat([_approved()]))
    monkeypatch.setattr(webhook, "create_provider", lambda *args: github)
    app_auth = AsyncMock()
    app_auth.get_bot_identity.return_value = "example-reviewer"

    async def cite(comment_id: int, decision_id: str) -> None:
        await webhook.handle_thread_reject(
            {
                "repository": {"owner": {"login": OWNER}, "name": REPO},
                "pull_request": {"number": NUMBER, "head": {"sha": HEAD_NEXT}},
                "comment": {
                    "in_reply_to_id": comment_id,
                    "body": f"@example-reviewer {decision_id} because it covers this finding",
                },
            },
            app_auth,
            "example-reviewer",
        )

    await cite(101, "dec_unknown")
    await cite(100, DECISION)
    assert [(comment_id, body.split(":")[0]) for comment_id, body in github.replies] == [
        (101, "Not accepted"),
        (100, "Accepted"),
    ]
    rows = {
        row.finding_key: row.status
        for row in store.dispositions_for_head(OWNER, REPO, NUMBER, HEAD)
    }
    assert rows == {
        rd.finding_key(first): rd.STATUS_RESOLVED,
        rd.finding_key(second): rd.STATUS_NEEDS_OWNER,
    }
    assert set(github.edits) == {100}
    assert github.statuses[-1] == (HEAD, "failure", "1 blocker(s), 0 warning(s)")
    await cite(101, DECISION)
    assert github.replies[-1][0] == 101 and github.replies[-1][1].startswith("Accepted")
    assert set(github.edits) == {100, 101}
    assert github.statuses[-1] == (HEAD, "success", "No blockers")
    assert store.dispositions_for_head(OWNER, REPO, NUMBER, HEAD_NEXT) == []


def test_identical_findings_get_distinct_ids_that_survive_finishing() -> None:
    twin = _finding(path="docs/policy.md", line=3)
    result = _result(twin, twin)
    finish_review(result, DIFF)
    keys = [c.decision_key for c in result.comments]
    assert len(set(keys)) == 2
    finish_review(result, DIFF)
    assert [c.decision_key for c in result.comments] == keys


@pytest.mark.parametrize("duplicate", [False, True])
async def test_citation_recovers_an_inline_finding_saved_without_a_comment_id(
    db: AppDatabase, monkeypatch: pytest.MonkeyPatch, duplicate: bool
) -> None:
    monkeypatch.setenv("MIRA_GITHUB_COMMIT_STATUS", "1")
    store = AutoReviewStore(db)
    client = MagicMock()
    pull = client.get_repo.return_value.get_pull.return_value
    pull.head.sha = HEAD
    pull.create_review.return_value = SimpleNamespace(id=900)
    pull.get_single_review_comments.side_effect = RuntimeError("GitHub unavailable")
    transport = GitHubProvider(token="test-token")
    monkeypatch.setattr(transport, "_make_single_post_client", lambda token: client)
    monkeypatch.setattr(transport, "_make_client", lambda token: client)
    github = _GitHub()

    async def post_review(pr_info, rendered, **kwargs):
        ids = await transport.post_review(pr_info, rendered, **kwargs)
        github.last_review_id = transport.last_review_id
        return ids

    github.post_review = post_review
    github.find_review_comment_id = transport.find_review_comment_id
    github.update_review_comment = transport.update_review_comment
    await _post(store, github, _result(_finding()))
    [row] = store.dispositions_for_head(OWNER, REPO, NUMBER, HEAD)
    assert (row.comment_id, row.review_id) == (0, 900)
    assert github.statuses == [(HEAD, "failure", "1 blocker(s), 0 warning(s)")]

    pull.get_single_review_comments.side_effect = None
    pull.get_single_review_comments.return_value = [
        SimpleNamespace(id=101, body=row.body.replace(HEAD, HEAD_NEXT)),
        SimpleNamespace(id=100, body=row.body),
    ]
    if duplicate:
        pull.get_single_review_comments.return_value.append(SimpleNamespace(id=102, body=row.body))

    assert await rd.handle_pr_comment(
        store,
        github,
        _pr(),
        _cite(rd.finding_ref(row.finding_key, HEAD)),
        llm=_Seat([_approved()]),
        registry=_Registry(_record()),
    )
    pull.get_single_review_comments.assert_called_with(900)
    if duplicate:
        pull.get_review_comment.assert_not_called()
        assert github.statuses[-1] == (HEAD, "failure", "1 blocker(s), 0 warning(s)")
    else:
        pull.get_review_comment.assert_called_once_with(100)
        edit = pull.get_review_comment.return_value.edit
        edit.assert_called_once()
        (body,) = edit.call_args.args
        assert f"{rd.RESOLVED_BADGE} `{DECISION}`" in body
        assert _BLOCKER_BADGE not in body
        assert github.statuses[-1] == (HEAD, "success", "No blockers")


async def test_a_body_only_finding_is_recorded_and_cited_by_a_pr_comment(
    db: AppDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MIRA_GITHUB_COMMIT_STATUS", "1")
    store = AutoReviewStore(db)
    github = _GitHub()
    result = _result(_finding(path="app/gone.py", line=1))
    row, _ = store.enqueue(
        platform="github",
        owner=OWNER,
        repo=REPO,
        pr_number=NUMBER,
        head_sha=HEAD,
        base_sha=BASE,
        installation_id=1,
        role="gate",
        skill="review-gate",
    )
    job = store.claim_next("worker", lease_seconds=30, deadline_seconds=30)
    await post_if_current(store, job.id, github, _pr(), result, HEAD, diff_text=DELETIONS_ONLY)
    assert github.rendered.inline == ()
    [record] = store.dispositions_for_head(OWNER, REPO, NUMBER, HEAD)
    assert (record.comment_id, record.review_id) == (0, 900)
    assert record.body in github.reviews[900]
    key = record.finding_key
    assert f"Finding `{key}@{HEAD}`" in github.reviews[900]
    # Without a finding id, a PR comment is not a citation.
    assert not await rd.handle_pr_comment(store, github, _pr(), f"{DECISION} because")
    handled = await rd.handle_pr_comment(
        store,
        github,
        _pr(),
        f"`@kory-source` {key}@{HEAD} {DECISION} the owner ruled on this order.",
        llm=_Seat([_approved()]),
        registry=_Registry(_record()),
    )
    assert handled
    body = github.reviews[900]
    assert f"{rd.RESOLVED_BADGE} `{DECISION}`" in body
    assert _BLOCKER_BADGE not in body
    assert github.pr_comments[-1].startswith(f"Finding `{key}@{HEAD}`: Accepted")
    assert github.statuses[-1] == (HEAD, "success", "No blockers")


# ── The review API and review-gate read accepted dispositions on the exact head ──


def _job_result(result: ReviewResult) -> dict[str, Any]:
    from mira.review_api.runner import _finding as finding_json

    return {
        "findings": [finding_json(i, c) for i, c in enumerate(result.comments)],
        "required_decisions": rd.dispositions(result, HEAD),
    }


async def test_api_and_gate_read_a_resolution_on_the_exact_head(
    db: AppDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = AutoReviewStore(db)
    required = _finding()
    ordinary = ReviewComment(
        path="app/other.py",
        line=51,
        end_line=None,
        severity=Severity.BLOCKER,
        category="bug",
        title="Null dereference",
        body="Fix it.",
        confidence=0.9,
    )
    result = _result(required, ordinary)
    finish_review(result, DIFF)
    meta = type("Meta", (), {"owner": OWNER, "repo": REPO, "number": NUMBER})()
    meta.head_sha, meta.base_sha = HEAD, BASE
    assert rd.record_job(store, meta, result) == 1
    snapshot = _job_result(result)
    key = snapshot["required_decisions"][0]["key"]
    assert snapshot["findings"][0]["decision_key"] == key
    snapshot["findings"][0]["decision_ref"] = rd.finding_ref(key, HEAD)
    assert snapshot["required_decisions"][0]["ref"] == f"{key}@{HEAD}"

    def job(view: dict[str, Any]) -> dict[str, Any]:
        return {"state": "succeeded", **view}

    assert gate_client.verdict(job(snapshot)) == gate_client.BLOCK
    github = _GitHub()
    handled = await rd.handle_pr_comment(
        store,
        github,
        _pr(),
        f"{snapshot['findings'][0]['decision_ref']} {DECISION} the owner ruled on this order.",
        llm=_Seat([_approved()]),
        registry=_Registry(_record()),
    )
    assert handled
    now = rd.apply_dispositions(snapshot, store, OWNER, REPO, NUMBER, HEAD)
    assert now["findings"][0]["disposition"] == rd.STATUS_RESOLVED
    assert now["findings"][0]["decision_id"] == DECISION
    assert now["required_decisions"][0]["status"] == rd.STATUS_RESOLVED
    # The ordinary Blocker still blocks.
    assert gate_client.verdict(job(now)) == gate_client.BLOCK
    only_required = {
        "findings": now["findings"][:1],
        "required_decisions": now["required_decisions"],
    }
    assert gate_client.verdict(job(only_required)) == gate_client.PASS
    # Another head never sees it.
    other = rd.apply_dispositions(snapshot, store, OWNER, REPO, NUMBER, HEAD_NEXT)
    assert other["findings"][0]["disposition"] == rd.STATUS_NEEDS_OWNER


def test_review_gate_rereads_a_job_on_its_exact_head() -> None:
    import httpx

    view = {
        "id": "rev_1",
        "state": "succeeded",
        "reviewed_head_sha": HEAD,
        "findings": [],
        "required_decisions": [],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/reviews/rev_1"
        return httpx.Response(200, json=view)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    job = gate_client.read_job("https://kory.example", "t", "rev_1", HEAD, client=client)
    assert gate_client.verdict(job) == gate_client.PASS
    with pytest.raises(gate_client.GateError):
        gate_client.read_job("https://kory.example", "t", "rev_1", HEAD_NEXT, client=client)


# ── Confidence comes from the reviewer, never a default ──


def test_decision_row_confidence_is_the_reviewers_own() -> None:
    given, missing = required_comments(
        {
            "mode": "review",
            "registry": "ok",
            "rows": [
                {**_row("Changes the order.", DECISION), "confidence": 0.62},
                {
                    k: v
                    for k, v in _row("Drops a column.", "dec_other").items()
                    if k != "confidence"
                },
            ],
        }
    )
    assert given.confidence == 0.62
    assert missing.confidence == 0.0
    assert "reviewer confidence 62%" in format_comment_body(given, "kory-source")
    assert "reviewer confidence not given" in format_comment_body(missing, "kory-source")
    from mira.registry.review_decisions import citation_tools

    submit = citation_tools()[-1]["function"]["parameters"]
    assert set(submit["required"]) == {"head", "rows"}
    rows = submit["properties"]["rows"]
    assert rows["type"] == "array"
    assert rows["items"]["properties"]["confidence"]["maximum"] == 1.0
    assert "open_part" in rows["items"]["required"]


def test_the_reviewer_prompt_has_one_rule_for_decisions() -> None:
    from mira.llm.prompts.review import _get_template_env
    from mira.llm.tool_schemas import SUBMIT_REVIEW_TOOL

    env = _get_template_env()
    template = env.get_template("review.jinja2").render()
    assert "needs a human decision, start" not in template
    assert "Start it with `HUMAN ATTENTION:`" not in template
    assert "say `HUMAN ATTENTION`" not in template
    assert "decision_required" not in template
    assert "a missing decision stops no work and is never a Blocker" in template
    props = SUBMIT_REVIEW_TOOL["function"]["parameters"]["properties"]["comments"]["items"][
        "properties"
    ]
    assert "when a human must decide" not in props["agent_prompt"]["description"]
    assert "decision_required" not in props


def test_a_missing_ruling_is_a_warning_in_every_reviewer_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mira.llm.prompts.review import _get_template_env
    from mira.llm.tool_schemas import submit_review_tool

    monkeypatch.setenv("KORY_SOURCE_DECISION_CHECKS", "on")
    template = _get_template_env().get_template("review.jinja2").render()
    assert "set `decision_missing` to true" in template
    assert "category `uncovered-choice`" in template
    [blocks] = [line for line in template.splitlines() if "set `decision_required` to true" in line]
    assert "is missing" not in blocks and "a ruling the change departs from" in blocks
    comments = submit_review_tool()["function"]["parameters"]["properties"]["comments"]
    props = comments["items"]["properties"]
    assert "is a Warning" in props["decision_missing"]["description"]
    assert "uncovered-choice" in props["category"]["enum"]
    assert "only with category uncovered-choice" in props["decision_missing"]["description"]
    assert "missing" not in props["decision_required"]["description"]
    # A major change nobody asked for is another reason, so the mark is not for it.
    assert "or for a major change nobody asked for" in template
    assert "major change nobody asked for" in props["decision_missing"]["description"]
    instructions = " ".join(_load_package()[0].split())
    assert "the diff adds a major change far beyond the request" in instructions
    assert "A detail that the requested work leaves open is not this verdict" in instructions


def test_a_major_change_blocks_beside_a_missing_decision_warning(checks_on: None) -> None:
    major = _unrequested(MAJOR["service"], major_change="service")
    small = _unrequested(SMALLER[0], major_change="none")
    comments = [_parsed(decision_missing=True), *required_comments(_review(major, small))]
    result = _result(*comments)
    finish_review(result, DIFF)
    found = {(c.title, c.severity, c.decision_required) for c in result.comments}
    assert found == {
        ("Choose the export order", Severity.WARNING, False),
        ("New behavior nobody asked for", Severity.BLOCKER, True),
    }


# ── A citation is bound to the exact reviewed head ──


async def _post_body_only(
    store: AutoReviewStore, github: _GitHub, result: ReviewResult, head: str
) -> None:
    store.enqueue(
        platform="github",
        owner=OWNER,
        repo=REPO,
        pr_number=NUMBER,
        head_sha=head,
        base_sha=BASE,
        installation_id=1,
        role="gate",
        skill="review-gate",
    )
    job = store.claim_next("worker", lease_seconds=30, deadline_seconds=30)
    assert job is not None and job.head_sha == head
    pr = _pr()
    pr.head_sha = head
    await post_if_current(store, job.id, github, pr, result, head, diff_text=DELETIONS_ONLY)


def _cite(ref: str) -> str:
    return f"`@kory-source` {ref} {DECISION} the owner ruled on this order."


async def test_a_delayed_citation_never_moves_to_another_head(
    db: AppDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MIRA_GITHUB_COMMIT_STATUS", "1")
    store = AutoReviewStore(db)
    first, second = _GitHub(), _GitHub()
    same = _finding(path="app/gone.py", line=1)
    await _post_body_only(store, first, _result(same), HEAD)
    [old] = store.dispositions_for_head(OWNER, REPO, NUMBER, HEAD)
    await _post_body_only(store, second, _result(same), HEAD_NEXT)
    [new] = store.dispositions_for_head(OWNER, REPO, NUMBER, HEAD_NEXT)
    assert old.finding_key == new.finding_key
    seat, registry = _Seat([_approved()]), _Registry(_record())
    # The first head's finding is settled.
    await rd.handle_pr_comment(
        store, first, _pr(), _cite(f"{old.finding_key}@{HEAD}"), llm=seat, registry=registry
    )
    assert store.get_disposition(old.id).status == rd.STATUS_RESOLVED
    assert store.get_disposition(new.id).status == rd.STATUS_NEEDS_OWNER
    # A delayed citation of the first head arrives after the second head posted.
    await rd.handle_pr_comment(
        store, first, _pr(), _cite(f"{old.finding_key}@{HEAD}"), llm=seat, registry=registry
    )
    assert store.get_disposition(new.id).status == rd.STATUS_NEEDS_OWNER
    assert _BLOCKER_BADGE in second.reviews[900]
    # A bare finding id names no head, so nothing is settled.
    await rd.handle_pr_comment(
        store, second, _pr(), _cite(new.finding_key), llm=seat, registry=registry
    )
    assert "Name the finding with the head" in second.pr_comments[-1]
    assert store.get_disposition(new.id).status == rd.STATUS_NEEDS_OWNER
    # A head this finding was never reviewed on is refused.
    other = "d" * 40
    await rd.handle_pr_comment(
        store, second, _pr(), _cite(f"{new.finding_key}@{other}"), llm=seat, registry=registry
    )
    assert "No such finding was reviewed on that head" in second.pr_comments[-1]
    assert store.get_disposition(new.id).status == rd.STATUS_NEEDS_OWNER
    # Only a citation of the second head settles the second head.
    await rd.handle_pr_comment(
        store,
        second,
        _pr(),
        _cite(f"{new.finding_key}@{HEAD_NEXT}"),
        llm=_Seat([_approved()], head=HEAD_NEXT),
        registry=registry,
    )
    assert store.get_disposition(new.id).status == rd.STATUS_RESOLVED
    assert store.get_disposition(old.id).decision_id == DECISION


# ── Concurrent publication cannot clobber an accepted resolution ──


class _SlowGitHub(_GitHub):
    """Holds ``hold`` (a call name) until ``release`` is set."""

    def __init__(self, hold: str) -> None:
        super().__init__()
        self.hold = hold
        self.entered = __import__("asyncio").Event()
        self.release = __import__("asyncio").Event()

    async def _pause(self, name: str) -> None:
        # Only the first held call waits; later writers go straight through.
        if name == self.hold and not self.release.is_set() and not self.entered.is_set():
            self.entered.set()
            await self.release.wait()

    async def update_review(self, pr_info, review_id, body) -> None:
        await self._pause("update_review")
        await super().update_review(pr_info, review_id, body)

    async def post_commit_status(self, pr, sha, state, description, context, url) -> None:
        await self._pause("post_commit_status")
        await super().post_commit_status(pr, sha, state, description, context, url)


def _body_only_pair_and_a_blocker() -> ReviewResult:
    return _result(
        _finding(path="app/gone.py", line=1, title="Owner must rule on removing gone.py"),
        _finding(path="app/gone.py", line=2, title="Owner must rule on the second removal"),
        ReviewComment(
            path="app/gone.py",
            line=2,
            end_line=None,
            severity=Severity.BLOCKER,
            category="bug",
            title="Unrelated defect",
            body="Fix it.",
            confidence=0.9,
        ),
    )


async def _due_sweep(store: AutoReviewStore, github: _GitHub, monkeypatch) -> int:
    later = max(r.publish_retry_at for r in store.dispositions_for_head(OWNER, REPO, NUMBER, HEAD))
    monkeypatch.setattr("mira.auto_review.store.time.time", lambda: later + 1)
    return await rd.reconcile_resolutions(store, lambda installation_id: github)


async def test_two_writers_on_one_review_body_cannot_restore_a_blocker(
    db: AppDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    monkeypatch.setenv("MIRA_GITHUB_COMMIT_STATUS", "1")
    monkeypatch.setattr(rd, "LOCK_WAIT_SECONDS", 0.0)
    store = AutoReviewStore(db)
    github = _SlowGitHub("update_review")
    await _post_body_only(store, github, _body_only_pair_and_a_blocker(), HEAD)
    a, b = store.dispositions_for_head(OWNER, REPO, NUMBER, HEAD)
    seat, registry = _Seat([_approved()]), _Registry(_record())
    # Writer A takes the head and stops inside its review-body write.
    first = asyncio.create_task(
        rd.handle_pr_comment(
            store, github, _pr(), _cite(f"{a.finding_key}@{HEAD}"), llm=seat, registry=registry
        )
    )
    await github.entered.wait()
    # Writer B is accepted meanwhile; it may not write the shared body now.
    await rd.handle_pr_comment(
        store, github, _pr(), _cite(f"{b.finding_key}@{HEAD}"), llm=seat, registry=registry
    )
    assert store.get_disposition(b.id).status == rd.STATUS_RESOLVED
    assert not store.get_disposition(b.id).comment_synced
    assert "being published" in github.pr_comments[-1]
    github.release.set()
    await first
    # A wrote only what it held; B's Blocker is still visible and not claimed.
    body = github.reviews[900]
    assert body.count(rd.RESOLVED_BADGE) == 1
    assert store.get_disposition(a.id).comment_synced
    assert not store.get_disposition(b.id).comment_synced
    assert github.statuses[-1] == (HEAD, "failure", "2 blocker(s), 0 warning(s)")
    # The sweep publishes B from GitHub's current text: A stays resolved.
    assert await _due_sweep(store, github, monkeypatch) == 1
    body = github.reviews[900]
    assert body.count(rd.RESOLVED_BADGE) == 2
    assert _BLOCKER_BADGE in body  # the unrelated Blocker stays in force
    assert github.statuses[-1] == (HEAD, "failure", "1 blocker(s), 0 warning(s)")
    assert all(
        r.comment_synced and r.status_synced
        for r in store.dispositions_for_head(OWNER, REPO, NUMBER, HEAD)
    )


async def test_an_older_status_post_cannot_land_after_a_newer_one(
    db: AppDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    monkeypatch.setenv("MIRA_GITHUB_COMMIT_STATUS", "1")
    monkeypatch.setattr(rd, "LOCK_WAIT_SECONDS", 0.0)
    store = AutoReviewStore(db)
    github = _SlowGitHub("post_commit_status")
    github.release.set()  # the review's own first status is not held
    await _post(store, github, _result(_finding(), _finding(path="app/other.py", line=51)))
    github.release.clear()
    a, b = store.dispositions_for_head(OWNER, REPO, NUMBER, HEAD)
    # A's refresh computes "1 blocker" and stalls posting it.
    first = asyncio.create_task(_accept(store, github, a.comment_id))
    await github.entered.wait()
    # B is accepted while A holds the head: no status is posted out of order.
    await _accept(store, github, b.comment_id)
    assert store.get_disposition(b.id).status == rd.STATUS_RESOLVED
    assert not store.get_disposition(b.id).status_synced
    github.release.set()
    await first
    assert github.statuses[-1] == (HEAD, "failure", "1 blocker(s), 0 warning(s)")
    assert store.get_disposition(a.id).status_synced
    assert not store.get_disposition(b.id).status_synced
    # The next publication is computed from the latest state, and is last.
    await _due_sweep(store, github, monkeypatch)
    assert github.statuses[-1] == (HEAD, "success", "No blockers")
    assert store.get_disposition(b.id).status_synced


async def test_gate_counts_come_from_the_current_gate_review(
    db: AppDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MIRA_GITHUB_COMMIT_STATUS", "1")
    store = AutoReviewStore(db)
    github = _GitHub()
    await _post(store, github, _result(_finding()))
    # An older gate review of the same head, with other counts, is on record.
    store.record_disposition(
        owner=OWNER,
        repo=REPO,
        pr_number=NUMBER,
        head_sha=HEAD,
        base_sha=BASE,
        role="gate",
        finding_key="rdf_" + "0" * 16,
        status=rd.STATUS_NEEDS_OWNER,
        comment_id=55,
        review_id=899,
        gate_blockers=7,
    )
    await _accept(store, github)
    assert github.statuses[-1] == (HEAD, "success", "No blockers")


# ── A lapsed or cancelled hold never leaves a stale write standing ──


class _Clock:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import time as real

        self.offset = 0.0
        self._time = real.time
        monkeypatch.setattr("mira.auto_review.store.time.time", self.now)

    def now(self) -> float:
        return self._time() + self.offset


async def test_a_body_write_landing_after_its_lease_lapsed_is_repaired(
    db: AppDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    monkeypatch.setenv("MIRA_GITHUB_COMMIT_STATUS", "1")
    monkeypatch.setattr(rd, "LOCK_WAIT_SECONDS", 0.0)
    clock = _Clock(monkeypatch)
    store = AutoReviewStore(db)
    github = _SlowGitHub("update_review")
    await _post_body_only(store, github, _body_only_pair_and_a_blocker(), HEAD)
    a, b = store.dispositions_for_head(OWNER, REPO, NUMBER, HEAD)
    seat, registry = _Seat([_approved()]), _Registry(_record())
    # A computes a body with only its own finding resolved, and its write stalls.
    first = asyncio.create_task(
        rd.handle_pr_comment(
            store, github, _pr(), _cite(f"{a.finding_key}@{HEAD}"), llm=seat, registry=registry
        )
    )
    await github.entered.wait()
    # A's lease lapses while the write is in flight; B takes the head over.
    clock.offset = rd.LOCK_SECONDS + 5
    await rd.handle_pr_comment(
        store, github, _pr(), _cite(f"{b.finding_key}@{HEAD}"), llm=seat, registry=registry
    )
    assert github.reviews[900].count(rd.RESOLVED_BADGE) == 2
    # A's stale write now lands over B's correct body.
    github.release.set()
    await first
    assert github.reviews[900].count(rd.RESOLVED_BADGE) == 1
    # A saw it lost the head, so the head is marked for a full re-apply.
    assert store.dirty_publications() == [rd._lock_key(OWNER, REPO, NUMBER, HEAD)]
    await rd.reconcile_resolutions(store, lambda installation_id: github)
    body = github.reviews[900]
    assert body.count(rd.RESOLVED_BADGE) == 2
    assert _BLOCKER_BADGE in body  # the unrelated Blocker stays in force
    assert github.statuses[-1] == (HEAD, "failure", "1 blocker(s), 0 warning(s)")
    rows = store.dispositions_for_head(OWNER, REPO, NUMBER, HEAD)
    assert all(r.comment_synced and r.status_synced for r in rows)
    assert store.dirty_publications() == []


async def test_a_status_post_landing_after_its_lease_lapsed_is_repaired(
    db: AppDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    monkeypatch.setenv("MIRA_GITHUB_COMMIT_STATUS", "1")
    monkeypatch.setattr(rd, "LOCK_WAIT_SECONDS", 0.0)
    clock = _Clock(monkeypatch)
    store = AutoReviewStore(db)
    github = _SlowGitHub("post_commit_status")
    github.release.set()  # the review's own first status is not held
    await _post(store, github, _result(_finding(), _finding(path="app/other.py", line=51)))
    github.release.clear()
    a, b = store.dispositions_for_head(OWNER, REPO, NUMBER, HEAD)
    # A computes "1 blocker" and its status post stalls.
    first = asyncio.create_task(_accept(store, github, a.comment_id))
    await github.entered.wait()
    clock.offset = rd.LOCK_SECONDS + 5
    # B takes the head over and posts the newer, correct status.
    await _accept(store, github, b.comment_id)
    assert github.statuses[-1] == (HEAD, "success", "No blockers")
    github.release.set()
    await first
    # A's older post landed last; A marked the head for a re-apply.
    assert github.statuses[-1] == (HEAD, "failure", "1 blocker(s), 0 warning(s)")
    assert store.dirty_publications()
    await rd.reconcile_resolutions(store, lambda installation_id: github)
    assert github.statuses[-1] == (HEAD, "success", "No blockers")
    assert all(
        r.comment_synced and r.status_synced
        for r in store.dispositions_for_head(OWNER, REPO, NUMBER, HEAD)
    )


async def test_a_cancelled_writer_keeps_the_head_until_its_write_finishes(
    db: AppDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    monkeypatch.setenv("MIRA_GITHUB_COMMIT_STATUS", "1")
    monkeypatch.setattr(rd, "LOCK_WAIT_SECONDS", 0.0)
    store = AutoReviewStore(db)
    github = _SlowGitHub("update_review")
    await _post_body_only(store, github, _body_only_pair_and_a_blocker(), HEAD)
    a, b = store.dispositions_for_head(OWNER, REPO, NUMBER, HEAD)
    seat, registry = _Seat([_approved()]), _Registry(_record())
    first = asyncio.create_task(
        rd.handle_pr_comment(
            store, github, _pr(), _cite(f"{a.finding_key}@{HEAD}"), llm=seat, registry=registry
        )
    )
    await github.entered.wait()
    first.cancel()
    await asyncio.sleep(0)
    # The cancelled writer still holds the head while its request runs.
    await rd.handle_pr_comment(
        store, github, _pr(), _cite(f"{b.finding_key}@{HEAD}"), llm=seat, registry=registry
    )
    assert "being published" in github.pr_comments[-1]
    assert github.reviews[900].count(rd.RESOLVED_BADGE) == 0
    github.release.set()
    with pytest.raises(asyncio.CancelledError):
        await first
    # Its write landed while it held the head, so nothing needs repair...
    assert store.dirty_publications() == []
    assert github.reviews[900].count(rd.RESOLVED_BADGE) == 1
    # ...and the head is free: the sweep publishes the rest from GitHub's text.
    await _due_sweep(store, github, monkeypatch)
    body = github.reviews[900]
    assert body.count(rd.RESOLVED_BADGE) == 2
    assert _BLOCKER_BADGE in body
    assert github.statuses[-1] == (HEAD, "failure", "1 blocker(s), 0 warning(s)")


# ── A repair stays durable until GitHub confirms it ──


async def _stale_body_landed(store, github, clock, monkeypatch):
    """A's stale body write lands after B published both resolutions."""
    import asyncio

    monkeypatch.setenv("MIRA_GITHUB_COMMIT_STATUS", "1")
    monkeypatch.setattr(rd, "LOCK_WAIT_SECONDS", 0.0)
    await _post_body_only(store, github, _body_only_pair_and_a_blocker(), HEAD)
    a, b = store.dispositions_for_head(OWNER, REPO, NUMBER, HEAD)
    seat, registry = _Seat([_approved()]), _Registry(_record())
    first = asyncio.create_task(
        rd.handle_pr_comment(
            store, github, _pr(), _cite(f"{a.finding_key}@{HEAD}"), llm=seat, registry=registry
        )
    )
    await github.entered.wait()
    clock.offset = rd.LOCK_SECONDS + 5
    await rd.handle_pr_comment(
        store, github, _pr(), _cite(f"{b.finding_key}@{HEAD}"), llm=seat, registry=registry
    )
    github.release.set()
    await first
    assert github.reviews[900].count(rd.RESOLVED_BADGE) == 1
    key = rd._lock_key(OWNER, REPO, NUMBER, HEAD)
    assert store.dirty_publications() == [key]
    return key


async def test_a_failed_repair_keeps_its_work_until_a_later_sweep(
    db: AppDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = _Clock(monkeypatch)
    store = AutoReviewStore(db)
    github = _SlowGitHub("update_review")
    key = await _stale_body_landed(store, github, clock, monkeypatch)
    # The first repair fails on both the body and the gate status.
    github.fail = {"update_review", "post_commit_status"}
    await rd.reconcile_resolutions(store, lambda installation_id: github)
    assert github.reviews[900].count(rd.RESOLVED_BADGE) == 1
    # Nothing the newer writer marked hides the failure: the mark is kept, and
    # no finding counts as cleared while GitHub does not show it.
    assert store.publication_dirty_token(key)
    rows = store.dispositions_for_head(OWNER, REPO, NUMBER, HEAD)
    assert not any(r.comment_synced for r in rows)
    # Not due during its backoff; due after it.
    assert store.dirty_publications() == []
    github.fail = set()
    clock.offset += rd.RETRY_MAX_SECONDS + 1
    await rd.reconcile_resolutions(store, lambda installation_id: github)
    body = github.reviews[900]
    assert body.count(rd.RESOLVED_BADGE) == 2
    assert _BLOCKER_BADGE in body  # the unrelated Blocker stays in force
    assert github.statuses[-1] == (HEAD, "failure", "1 blocker(s), 0 warning(s)")
    rows = store.dispositions_for_head(OWNER, REPO, NUMBER, HEAD)
    assert all(r.comment_synced and r.status_synced for r in rows)
    assert store.publication_dirty_token(key) == ""


async def test_an_interrupted_repair_leaves_the_mark_for_the_next_sweep(
    db: AppDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = _Clock(monkeypatch)
    store = AutoReviewStore(db)
    github = _SlowGitHub("update_review")
    key = await _stale_body_landed(store, github, clock, monkeypatch)
    real = rd._publish_badges
    stopped = []

    async def _worker_stops(*args, **kwargs):
        if not stopped:
            stopped.append(True)
            raise RuntimeError("worker stopped after reading the mark")
        return await real(*args, **kwargs)

    monkeypatch.setattr(rd, "_publish_badges", _worker_stops)
    await rd.reconcile_resolutions(store, lambda installation_id: github)
    assert store.publication_dirty_token(key)
    await rd.reconcile_resolutions(store, lambda installation_id: github)
    assert github.reviews[900].count(rd.RESOLVED_BADGE) == 2
    assert github.statuses[-1] == (HEAD, "failure", "1 blocker(s), 0 warning(s)")
    assert store.publication_dirty_token(key) == ""


async def test_a_repair_never_clears_a_newer_mark(
    db: AppDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = _Clock(monkeypatch)
    store = AutoReviewStore(db)
    github = _SlowGitHub("update_review")
    key = await _stale_body_landed(store, github, clock, monkeypatch)
    first = store.publication_dirty_token(key)
    real = rd.refresh_gate_status

    async def _newer_mark_meanwhile(*args, **kwargs):
        # Another stale completion is reported while this repair runs.
        store.mark_publication_dirty(key)
        return await real(*args, **kwargs)

    monkeypatch.setattr(rd, "refresh_gate_status", _newer_mark_meanwhile)
    await rd.reconcile_resolutions(store, lambda installation_id: github)
    newer = store.publication_dirty_token(key)
    assert newer and newer != first
    assert store.dirty_publications() == [key]


async def test_the_sweep_uses_the_heads_stored_github_installation(
    db: AppDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = AutoReviewStore(db)
    meta = type("Meta", (), {"owner": OWNER, "repo": REPO, "number": NUMBER})()
    meta.head_sha, meta.base_sha = HEAD, BASE
    # A review-API record (no installation) is on the head first.
    rd.record_job(store, meta, _result(_finding(path="docs/a.md", title="API-only finding")))
    store.record_disposition(
        owner=OWNER,
        repo=REPO,
        pr_number=NUMBER,
        head_sha=HEAD,
        base_sha=BASE,
        role="gate",
        finding_key="rdf_" + "1" * 16,
        status=rd.STATUS_NEEDS_OWNER,
        comment_id=100,
        review_id=900,
        installation_id=42,
        body=_BLOCKER_BADGE,
    )
    store.mark_publication_dirty(rd._lock_key(OWNER, REPO, NUMBER, HEAD))
    asked: list[int] = []

    def provider_for(installation_id: int) -> _GitHub:
        asked.append(installation_id)
        return _GitHub()

    await rd.reconcile_resolutions(store, provider_for)
    assert asked == [42]


# --- Behavior nobody asked for (HAI-16633) -----------------------------------------------

# Two mechanisms a pilot added that no person's decision covers, in neutral words.
PILOT = (
    "A signed proof is checked before each step.",
    "One checkout is locked while a step runs.",
)


def _unrequested(behavior: str, **extra: object) -> dict:
    row = {
        "verdict": "extrapolates",
        "relation": "extrapolates",
        "decision_id": "dec_nearest",
        "behavior": behavior,
        "file_anchor": "app/export.py:12",
        "approval": "none",
        "requested": False,
        "confidence": 0.8,
        "chosen_by": {"kind": "agent", "model": "Example Model"},
        "closest_request": {"person": "Ada Example", "quote": "export the orders"},
    }
    return row | extra


def _review(*rows: dict) -> dict:
    return {"mode": "review", "registry": "ok", "rows": list(rows)}


@pytest.mark.parametrize("verdict", ["extrapolates", "extrapolated-without-approval"])
@pytest.mark.parametrize("behavior", PILOT)
def test_unrequested_behavior_is_a_note(behavior: str, verdict: str) -> None:
    payload = _review(_unrequested(behavior, verdict=verdict, screening=ACCESS_RULE))
    assert required_comments(payload) == []
    section, findings = format_decisions(payload)
    assert "New behavior nobody asked for (for information, does not block)" in section
    assert behavior in section and "Ada Example" in section and findings == ""


@pytest.mark.parametrize("behavior", PILOT)
@pytest.mark.parametrize(
    "approved",
    [{"requested": True}, {"approval": "human"}, {"verdict": "changed-with-approval"}],
)
def test_replay_with_a_persons_approval_does_not_block(behavior: str, approved: dict) -> None:
    assert required_comments(_review(_unrequested(behavior, **approved))) == []


# --- Only a major change far beyond the request (HAI-16861) ------------------------------


@pytest.fixture
def checks_on(_decision_checks_off, monkeypatch: pytest.MonkeyPatch) -> None:
    """The decision checks as they are by default."""
    monkeypatch.setenv("KORY_SOURCE_DECISION_CHECKS", "on")


MAJOR = {
    "service": "A new ranking service answers every search.",
    "pipeline": "Each production deploy now also changes who can read the reports.",
    "scheduled_job": "A new nightly job deletes saved drafts older than 30 days.",
    "data_store": "Every click is saved in a new events database.",
    "credential": "The build can now use the production database password.",
    "other": "Saved files are converted to a format older versions cannot open.",
}
SMALLER = (
    "A failed save shows a red notice.",
    "A send is tried again up to 100 times.",
    "The folded row shows a count of stopped items.",
)


@pytest.mark.parametrize("kind", MAJOR)
def test_a_major_change_nobody_asked_for_is_a_blocker(kind: str, checks_on: None) -> None:
    [comment] = required_comments(_review(_unrequested(MAJOR[kind], major_change=kind)))
    assert comment.severity == Severity.BLOCKER and comment.decision_required
    assert comment.title == "New behavior nobody asked for"
    # The size is for sorting only. The finding, and so its id, reads as before.
    unsized = required_comments(_review(_unrequested(MAJOR[kind])))
    assert [comment] == unsized
    assert rd.finding_key(comment) == rd.finding_key(unsized[0])


@pytest.mark.parametrize("switch", ["on", "off"])
@pytest.mark.parametrize("behavior", SMALLER)
def test_a_smaller_addition_is_no_finding(
    behavior: str, switch: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KORY_SOURCE_DECISION_CHECKS", switch)
    payload = _review(_unrequested(behavior, major_change="none"))
    assert required_comments(payload) == []
    assert format_decisions(payload) == ("## Decisions\n\nNo decision changes.", "")


def test_a_smaller_addition_hides_no_other_finding(checks_on: None) -> None:
    small = _unrequested(SMALLER[0], major_change="none")
    major = _unrequested(MAJOR["service"], major_change="service")
    # Both rows can describe one behavior: the major one still counts.
    same = _unrequested(MAJOR["service"], major_change="none")
    conflict = _row(PILOT[0], DECISION) | {"major_change": "none"}
    comments = required_comments(_review(small, same, major, conflict))
    assert [c.decision_id for c in comments] == [DECISION, ""]
    assert MAJOR["service"] in comments[1].body


@pytest.mark.parametrize("switch", ["on", "off"])
def test_a_small_change_against_a_standing_rule_is_a_blocker(
    switch: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KORY_SOURCE_DECISION_CHECKS", switch)
    small = _unrequested("Viewers can open reports by default.", major_change="none")
    conflict = _row("Viewers can open reports by default.", DECISION) | {"major_change": "none"}
    [comment] = required_comments(_review(small, conflict))
    assert comment.severity == Severity.BLOCKER and comment.decision_id == DECISION


@pytest.mark.parametrize("stated", [True, False])
def test_a_smaller_addition_never_voids_the_check(stated: bool) -> None:
    small = _unrequested(SMALLER[0], major_change="none")
    _check_verdicts(_review(small) | {"decision_changes": stated})
    major = _unrequested(MAJOR["service"], major_change="service")
    _check_verdicts(_review(small, major) | {"decision_changes": True})
    with pytest.raises(_Unchecked):
        _check_verdicts(_review(small, major) | {"decision_changes": False})


def test_an_unrequested_change_with_no_size_still_blocks(checks_on: None) -> None:
    for size in ({}, {"major_change": ""}, {"major_change": None}, {"major_change": "large"}):
        assert len(required_comments(_review(_unrequested(PILOT[0], **size)))) == 1


def test_every_kind_the_reviewer_can_name_is_explained_to_it() -> None:
    instructions, submit, _script = _load_package()
    row = submit["function"]["parameters"]["properties"]["rows"]["items"]
    kinds = row["properties"]["major_change"]["enum"]
    assert kinds == [*MAJOR, "none"]
    for kind in MAJOR:
        assert f"\n- `{kind}`: " in instructions
    # The shared review mode names the same kinds, by the same tests.
    skill = Path(".claude/skills/investigate")
    shared = (skill / "references/review-verdicts.md").read_text(encoding="utf-8")
    assert "\n## Major changes\n" in shared
    assert "review-verdicts.md#major-changes" in (skill / "SKILL.md").read_text(encoding="utf-8")
    for text in (" ".join(instructions.split()), shared):
        for kind in MAJOR:
            assert f"- `{kind}`: " in text
        assert "a new power for an existing one" in text
        assert "conversion of stored data that cannot be undone" in text
        # Size settles only this verdict. A small change can still go against a decision.
        assert "never gets an `extrapolates` row" in text
        assert "Check every change against the live decisions, however small it is" in text
        assert "no row" not in text


def test_both_reviews_tell_a_store_of_records_from_a_saved_setting() -> None:
    shared = Path(".claude/skills/investigate/references/review-verdicts.md")
    for text in (_load_package()[0], shared.read_text(encoding="utf-8")):
        [rule] = re.findall(r"^- `data_store`: .*?(?=^- `)", text, re.M | re.S)
        rule = " ".join(rule.split())
        assert (
            "A new file that the application uses as the authoritative store for records is one. "
            "For example, a live drafts file remains the store of record when it has a read-only "
            "backup." in rule
        )
        assert (
            "An ordinary setting, such as a display preference, is not one, even when it is saved "
            "in a new file." in rule
        )
        assert "main record" not in text
        assert "only copy" not in rule


@pytest.mark.parametrize("switch", ["on", "off"])
def test_a_store_of_drafts_is_a_finding_and_a_saved_setting_is_not(
    switch: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KORY_SOURCE_DECISION_CHECKS", switch)
    drafts = _unrequested(
        "Saved drafts use a new authoritative file with a read-only backup.",
        major_change="data_store",
    )
    setting = _unrequested("The chosen theme is kept in a new file.", major_change="none")
    section, _blockers = format_decisions(_review(setting, drafts))
    assert "Saved drafts" in section and "theme" not in section
    assert len(required_comments(_review(setting, drafts))) == (switch == "on")
    assert required_comments(_review(setting)) == []


def test_the_docs_give_a_small_addition_one_outcome() -> None:
    page = Path("docs/decision-checks-on.md").read_text(encoding="utf-8")
    rows = [line for line in page.splitlines() if line.startswith("| Review: ")]
    [small] = [row for row in rows if "a smaller addition nobody asked for" in row]
    assert small.endswith("| no finding | no finding |")
    assert not [row for row in rows if "a design detail that no decision covers" in row]


@pytest.mark.parametrize("steps", [LARGE, SMALL, {**ACCESS_RULE, "standing_rule": False}, None])
def test_a_departure_that_is_not_protected_or_prohibited_is_a_note(steps: dict | None) -> None:
    payload = _review({**_row("Changes the order.", DECISION), "screening": steps})
    assert required_comments(payload) == []
    section, blockers = format_decisions(payload)
    # Only a real, large one prints.
    printed = "Decision note (for information, does not block)" in section
    assert blockers == "" and printed is (steps is LARGE)


def test_a_departure_blocks_once_and_new_behavior_does_not() -> None:
    first, second = PILOT
    rows = [_unrequested(first), _row(first, DECISION), _unrequested(second)]
    [comment] = required_comments(_review(*rows))
    assert comment.decision_id == DECISION and first in comment.body
