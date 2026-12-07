"""Reviews do not mention CI, status checks, or test runs."""

from __future__ import annotations

from pathlib import Path

from jinja2 import Environment, FileSystemLoader

from mira.config import MiraConfig
from mira.llm.prompts.review import (
    build_conversation_prompt,
    build_dependency_review_prompt,
    build_review_prompt,
    build_security_review_prompt,
    build_walkthrough_prompt,
)
from mira.models import (
    FileChangeType,
    FileDiff,
    HunkInfo,
    KeyIssue,
    OpenPRRef,
    OverlapFinding,
    PRFingerprint,
    PRInfo,
    ReviewComment,
    Severity,
    WalkthroughConfidenceScore,
    WalkthroughFileEntry,
    WalkthroughResult,
)
from mira.providers.formatting import format_comment_body, format_key_issues
from mira.review_text import is_ci_config_path, strip_check_status

_RULE = "This review runs before other checks and stays independent of them."
_UNCHECKED = "CI on the pull request is still unchecked."
_STAYS_RED = "CI stays red until that PR merges."
_FAILS_IN_CI = "The test fails in CI until the fixture lands."


def _files() -> list[FileDiff]:
    return [
        FileDiff(
            path="src/app.py",
            change_type=FileChangeType.MODIFIED,
            hunks=[HunkInfo(1, 2, 1, 3, "@@ -1,2 +1,3 @@\n+value = 1")],
            language="python",
            added_lines=1,
            deleted_lines=0,
        )
    ]


def _comment(path: str, title: str, body: str, suggestion: str | None = None) -> ReviewComment:
    return ReviewComment(
        path=path,
        line=4,
        end_line=None,
        severity=Severity.WARNING,
        category="bug",
        title=title,
        body=body,
        confidence=0.8,
        suggestion=suggestion,
    )


def test_ci_config_paths_keep_their_leading_dot() -> None:
    assert is_ci_config_path(".github/workflows/ci.yml")
    assert is_ci_config_path("deploy/.gitlab-ci.yml")
    assert is_ci_config_path("Jenkinsfile")
    assert not is_ci_config_path("src/ci.yml")
    assert not is_ci_config_path("src/app.py")


def test_walkthrough_prompt_forbids_weighing_checks() -> None:
    system = build_walkthrough_prompt(_files(), MiraConfig())[0]["content"]
    assert _RULE in system
    assert "Do not lower confidence because of them." in system


def test_review_prompt_keeps_config_review_and_adds_the_rule() -> None:
    system = build_review_prompt(_files(), MiraConfig())[0]["content"]
    assert _RULE in system
    assert "Do not lower confidence because of them." in system
    assert "CI configs" in system


def test_other_review_prompts_include_the_same_rule() -> None:
    security = build_security_review_prompt(_files())[0]["content"]
    dependency = build_dependency_review_prompt(_files(), existing_packages=[])[0]["content"]
    conversation = build_conversation_prompt("Why?", "+ line")[0]["content"]
    env = Environment(
        loader=FileSystemLoader(
            str(Path(__file__).resolve().parents[1] / "src/mira/llm/prompts/templates")
        ),
        trim_blocks=True,
        lstrip_blocks=True,
    )
    thread = env.get_template("thread_reply.jinja2").render(user_reply="ok", original_suggestion="")
    for system in (security, dependency, conversation, thread):
        assert _RULE in system
        assert "Do not lower confidence because of them." in system


def test_walkthrough_drops_the_real_sentences_and_keeps_the_score() -> None:
    result = WalkthroughResult(
        summary=f"Adds a helper. {_UNCHECKED}",
        confidence_score=WalkthroughConfidenceScore(
            score=2,
            label="Needs changes",
            reason=f"{_STAYS_RED} {_FAILS_IN_CI}",
        ),
    )
    markdown = result.to_markdown()
    assert "Adds a helper." in markdown
    assert _UNCHECKED not in markdown
    assert _STAYS_RED not in markdown
    assert _FAILS_IN_CI not in markdown
    assert "Confidence: 2/5" in markdown
    assert "Needs changes" in markdown


def test_comment_drops_the_real_sentences() -> None:
    body = format_comment_body(
        _comment("src/app.py", "Null id", f"Return 400 for a null id. {_UNCHECKED} {_STAYS_RED}")
    )
    assert "Return 400 for a null id." in body
    assert _UNCHECKED not in body
    assert _STAYS_RED not in body
    assert "Null id" in body


def test_status_only_comment_is_not_posted() -> None:
    body = format_comment_body(
        _comment("src/app.py", _UNCHECKED, f"{_STAYS_RED} {_FAILS_IN_CI}", suggestion=_UNCHECKED)
    )
    assert body == ""


def test_workflow_file_defect_is_kept() -> None:
    kept = (
        "The workflow omits pull_request, so CI stays red for every pull request. "
        "This step uses actions/checkout@v3 and leaves persist-credentials on."
    )
    body = format_comment_body(_comment(".github/workflows/ci.yml", "Workflow trigger", kept))
    assert "The workflow omits pull_request, so CI stays red for every pull request." in body
    assert "actions/checkout@v3" in body
    assert "persist-credentials" in body


def test_mixed_workflow_comment_drops_only_the_status_sentence() -> None:
    body = format_comment_body(
        _comment(
            ".github/workflows/ci.yml",
            "Workflow trigger",
            f"The workflow omits pull_request, so CI stays red for every pull request. {_UNCHECKED}",
        )
    )
    assert "omits pull_request" in body
    assert _UNCHECKED not in body


def test_status_sentence_on_an_app_file_is_dropped_even_if_it_says_workflow() -> None:
    sentence = "The workflow omits pull_request, so CI stays red for every pull request."
    body = format_comment_body(_comment("src/app.py", "Null id", f"Return 400. {sentence}"))
    assert "Return 400." in body
    assert sentence not in body


def test_application_status_check_and_workflow_pin_stay() -> None:
    app = "The status check ignores cancelled orders."
    pin = "Updates the CI workflow to pin Python 3.12."
    path_note = "Open ci.yml and pin the image."
    body = format_comment_body(
        _comment("src/orders.py", "Cancelled orders", f"{app} {pin} {path_note}")
    )
    assert app in body
    assert pin in body
    assert path_note in body


def test_key_issue_status_row_is_omitted() -> None:
    table = format_key_issues(
        [
            KeyIssue(issue=_UNCHECKED, path="src/app.py", line=3),
            KeyIssue(issue="Reject a null id before the query.", path="src/app.py", line=4),
        ]
    )
    assert _UNCHECKED not in table
    assert "Reject a null id before the query." in table


def test_fenced_code_is_left_intact() -> None:
    text = (
        "See the pin.\n\n```yaml\n# CI stays red until that PR merges\n"
        "runs-on: ubuntu-latest\n```\n\nCI on the pull request is still unchecked."
    )
    cleaned = strip_check_status(text)
    assert "CI stays red until that PR merges" in cleaned
    assert "runs-on: ubuntu-latest" in cleaned
    assert _UNCHECKED not in cleaned


def test_strip_is_idempotent() -> None:
    text = f"Return 400 for a null id. {_FAILS_IN_CI}"
    once = strip_check_status(text)
    assert strip_check_status(once) == once
    assert _FAILS_IN_CI not in once


def test_overlap_reason_drops_check_status_and_keeps_a_workflow_defect() -> None:
    status = WalkthroughResult(summary="Adds a helper.").to_markdown(
        overlaps=[
            OverlapFinding(
                pr_number=9,
                url="https://example.test/9",
                title="other",
                kind="duplicate_effort",
                reason=f"Both add the helper. {_STAYS_RED}",
                confidence=0.9,
            )
        ]
    )
    assert "Both add the helper." in status
    assert _STAYS_RED not in status
    assert "[#9](https://example.test/9)" in status

    defect = "The workflow omits pull_request, so CI stays red for every pull request."
    kept = WalkthroughResult(summary="Adds a helper.").to_markdown(
        overlaps=[
            OverlapFinding(
                pr_number=4,
                url="",
                title="workflow",
                kind="merge_conflict",
                reason=defect,
                confidence=0.8,
                shared_files=[".github/workflows/ci.yml"],
            )
        ]
    )
    assert defect in kept


async def test_posted_summary_prompts_include_the_rule() -> None:
    from unittest.mock import AsyncMock

    from mira.core.passes import generate_pr_summary, regenerate_summary
    from mira.llm.prompts.overlap import build_overlap_prompt

    indexing = AsyncMock()
    indexing.complete = AsyncMock(return_value="- **Bug Fixes**: fixed crash")
    walkthrough = WalkthroughResult(
        summary="Adds a helper.",
        file_changes=[
            WalkthroughFileEntry(
                path="src/app.py",
                change_type=FileChangeType.MODIFIED,
                description="Helper",
            )
        ],
    )
    await generate_pr_summary(AsyncMock(), walkthrough, "title", "desc", indexing_llm=indexing)
    pr_prompt = indexing.complete.await_args.kwargs["messages"][0]["content"]
    assert _RULE in pr_prompt

    indexing.complete = AsyncMock(return_value="Fix the null check in src/app.py.")
    await regenerate_summary(
        AsyncMock(),
        [_comment("src/app.py", "Null id", "Return 400.")],
        [],
        "title",
        "desc",
        "fallback",
        indexing_llm=indexing,
    )
    review_prompt = indexing.complete.await_args.kwargs["messages"][0]["content"]
    assert _RULE in review_prompt

    pr = PRInfo(
        title="t",
        description="d",
        base_branch="main",
        head_branch="b",
        url="u",
        number=1,
        owner="o",
        repo="r",
    )
    messages = build_overlap_prompt(
        pr,
        PRFingerprint(pr_number=1, head_sha="a", title="t", body=""),
        [
            (
                OpenPRRef(number=2, title="other", body="", head_sha="b", author="a"),
                PRFingerprint(pr_number=2, head_sha="b", title="other", body=""),
                ["src/app.py"],
            )
        ],
    )
    assert _RULE in messages[0]["content"]


def test_checklist_line_is_removed() -> None:
    text = "Ship the helper.\n- [ ] CI on this pull request\nKeep the null check."
    cleaned = strip_check_status(text)
    assert "Ship the helper." in cleaned
    assert "Keep the null check." in cleaned
    assert "CI on this pull request" not in cleaned


def test_workflow_checklist_item_stays() -> None:
    text = "Ship the helper.\n- [x] Pin the CI image.\nKeep the null check."
    cleaned = strip_check_status(text)
    assert "- [x] Pin the CI image." in cleaned
    assert "Keep the null check." in cleaned
