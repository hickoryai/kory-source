"""A finding that needs a person's decision blocks the merge (HAI-15823).

Every fixture is synthetic. The reviewer seat is mocked.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from mira.auto_review.poster import post_if_current, publish_gate_status
from mira.auto_review.store import AutoReviewStore
from mira.core.attention import attention_as_notes
from mira.core.review_finish import finish_review
from mira.dashboard.db import AppDatabase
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
from mira.providers.formatting import format_comment_body
from mira.registry import required_decisions as rd
from mira.registry.review_decisions import UNCHECKED, required_comments, without_decision_pass
from mira.review_api import gate_client
from mira.review_publish import PublishOptions, render_review
from tests.server_db import BACKENDS, app_database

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


def test_t3_the_parser_keeps_a_required_finding_outside_the_diff() -> None:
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
    [comment] = convert_to_review_comments(response, valid_paths={"app/export.py"})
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
    """A provider that records what it would write."""

    def __init__(self) -> None:
        self.replies: list[tuple[int, str]] = []
        self.edits: dict[int, str] = {}
        self.statuses: list[tuple[str, str, str]] = []
        self.last_review_id = 0
        self.files = {
            ".claude/skills/investigate/SKILL.md": "# Investigate\n\n## Review mode\n\nRules.\n",
            ".claude/skills/review-pr/references/decisions.md": "Decision rules.\n",
        }
        self.file_refs: list[str] = []

    async def post_review(self, pr_info, rendered) -> list[int]:
        self.last_review_id = 900
        self.rendered = rendered
        return [100 + i for i in range(rendered.comment_count)]

    async def find_review_with_marker(self, pr_info, marker):
        return None

    async def reply_to_review_comment(self, pr_info, comment_id, body) -> None:
        self.replies.append((comment_id, body))

    async def update_review_comment(self, pr_info, comment_id, body) -> None:
        self.edits[comment_id] = body

    async def get_file_content(self, pr_info, path, ref) -> str:
        self.file_refs.append(ref)
        return self.files[path]

    async def post_commit_status(self, pr, sha, state, description, context, url) -> None:
        self.statuses.append((sha, state, description))


class _Seat:
    """A mocked review seat that answers with one review-mode payload."""

    def __init__(self, rows: list[dict[str, Any]], head: str = HEAD) -> None:
        self.payload = {"mode": "review", "registry": "ok", "head": head, "rows": rows}
        self.prompts: list[str] = []

    async def complete_agentic(self, messages, tools):
        self.prompts.append(messages[0]["content"])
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
    }


class _Registry:
    db = None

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


async def test_t6_a_live_owner_decision_resolves_that_finding_for_that_head(
    db: AppDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MIRA_GITHUB_COMMIT_STATUS", "1")
    store = AutoReviewStore(db)
    github = _GitHub()
    await _post(store, github, _result(_finding()))
    seat = _Seat([_approved()])
    handled = await rd.handle_citation(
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
    assert github.statuses[-1] == (HEAD, "success", "No blockers")
    # The judgment read the rules from the base, never the head.
    assert set(github.file_refs) == {BASE}
    assert "Decision rules." in seat.prompts[0]


async def test_t7_clearing_one_leaves_the_others_in_force(
    db: AppDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MIRA_GITHUB_COMMIT_STATUS", "1")
    store = AutoReviewStore(db)
    github = _GitHub()
    await _post(store, github, _two_required_and_a_blocker())
    await rd.handle_citation(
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
    await rd.handle_citation(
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


async def test_t8_no_seat_means_unjudged_and_still_blocked(
    db: AppDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = AutoReviewStore(db)
    github = _GitHub()
    await _post(store, github, _result(_finding()))
    monkeypatch.setattr(rd, "citation_llm", lambda: None)
    await rd.handle_citation(
        store, github, _pr(), 100, f"{DECISION} ruled.", registry=_Registry(_record())
    )
    [row] = store.dispositions_for_head(OWNER, REPO, NUMBER, HEAD)
    assert row.status == rd.STATUS_NEEDS_OWNER
    assert "No review seat" in github.replies[-1][1]


async def test_a_reply_on_another_comment_is_not_handled(db: AppDatabase) -> None:
    store = AutoReviewStore(db)
    github = _GitHub()
    await _post(store, github, _result(_finding()))
    assert not await rd.handle_citation(store, github, _pr(), 555, f"{DECISION} why")
    assert github.replies == []


async def test_t9_a_new_head_starts_open_and_is_judged_again(
    db: AppDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MIRA_GITHUB_COMMIT_STATUS", "1")
    store = AutoReviewStore(db)
    github = _GitHub()
    await _post(store, github, _result(_finding()))
    await rd.handle_citation(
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
