"""Incremental reviews say the diff is a delta, and do not post completeness claims."""

from __future__ import annotations

from mira.config import MiraConfig
from mira.delta_scope import scrub_comment, scrub_walkthrough, strip_description_completeness
from mira.llm.prompts.review import (
    build_dependency_review_prompt,
    build_review_prompt,
    build_security_review_prompt,
    build_walkthrough_prompt,
)
from mira.models import (
    FileChangeType,
    FileDiff,
    HunkInfo,
    ReviewComment,
    Severity,
    WalkthroughConfidenceScore,
    WalkthroughFileEntry,
    WalkthroughResult,
)

# The follow-up review on pull request 14966 posted this sentence.
PR_14966_SENTENCE = (
    "The description promises a new text-matching module, changes to apply_ops, "
    "gateway encoding and three test suites, but the metadata shows only a 3-line "
    "edit to one endpoint file, so most of the described work and its tests are "
    "missing from this diff or were never pushed."
)

_DELTA_LINE = "only the changes since the last reviewed version"


def _file() -> FileDiff:
    return FileDiff(
        path="src/endpoint.py",
        change_type=FileChangeType.MODIFIED,
        hunks=[HunkInfo(1, 3, 1, 3, "@@ -1,3 +1,3 @@\n-old\n+new")],
        language="python",
        added_lines=1,
        deleted_lines=1,
    )


def _comment(**overrides: object) -> ReviewComment:
    fields: dict[str, object] = {
        "path": "src/endpoint.py",
        "line": 12,
        "end_line": None,
        "severity": Severity.WARNING,
        "category": "bug",
        "title": "Null check",
        "body": "Return an error when the id is empty.",
        "confidence": 0.9,
    }
    fields.update(overrides)
    return ReviewComment(**fields)  # type: ignore[arg-type]


def test_incremental_prompts_say_the_diff_is_a_delta() -> None:
    files = [_file()]
    config = MiraConfig()
    prompts = [
        build_review_prompt(files, config, incremental=True)[0]["content"],
        build_walkthrough_prompt(
            files,
            config,
            pr_title="Add matching",
            pr_description="A new text-matching module.",
            incremental=True,
        )[0]["content"],
        build_security_review_prompt(files, incremental=True)[0]["content"],
        build_dependency_review_prompt(files, incremental=True)[0]["content"],
    ]
    for prompt in prompts:
        assert _DELTA_LINE in prompt
        assert "not the whole pull request" in prompt
        assert "must not be judged as missing work" in prompt
        assert "Do not compare the pull request description to this diff" in prompt


def test_full_diff_prompts_do_not_say_the_diff_is_a_delta() -> None:
    files = [_file()]
    config = MiraConfig()
    prompts = [
        build_review_prompt(files, config)[0]["content"],
        build_walkthrough_prompt(files, config, pr_title="Add matching")[0]["content"],
        build_security_review_prompt(files)[0]["content"],
        build_dependency_review_prompt(files)[0]["content"],
    ]
    for prompt in prompts:
        assert _DELTA_LINE not in prompt


def test_guard_drops_the_pr_14966_sentence() -> None:
    assert strip_description_completeness(PR_14966_SENTENCE) == ""


def test_guard_keeps_a_defect_beside_the_pr_14966_sentence() -> None:
    defect = "Return an error when the id is empty, in src/endpoint.py line 12."
    text = f"{PR_14966_SENTENCE} {defect}"
    assert strip_description_completeness(text) == defect


def test_guard_keeps_defects_that_are_not_completeness_claims() -> None:
    kept = [
        "The null check is missing from this diff.",
        "Missing test coverage for the new endpoint.",
        "The description promises retries, but the new function returns None on failure.",
        "The pull request description is outdated, and the handler still ignores a closed socket.",
    ]
    for sentence in kept:
        assert strip_description_completeness(sentence) == sentence


def test_guard_drops_a_comment_that_is_only_the_pr_14966_sentence() -> None:
    comment = _comment(title="Missing work", body=PR_14966_SENTENCE, agent_prompt=PR_14966_SENTENCE)
    assert scrub_comment(comment) is None


def test_guard_drops_a_comment_whose_body_is_only_the_claim() -> None:
    comment = _comment(
        body=PR_14966_SENTENCE,
        agent_prompt="Fix the null check in src/endpoint.py line 12.",
    )
    assert scrub_comment(comment) is None


def test_guard_keeps_the_defect_inside_a_comment() -> None:
    defect = "Return an error when the id is empty."
    comment = _comment(body=f"{defect} {PR_14966_SENTENCE}")
    scrubbed = scrub_comment(comment)
    assert scrubbed is not None
    assert scrubbed.body == defect
    assert scrubbed.title == "Null check"


def test_guard_drops_the_sentence_from_a_walkthrough() -> None:
    defect = "The endpoint now rejects an empty id."
    walkthrough = WalkthroughResult(
        summary=f"{PR_14966_SENTENCE} {defect}",
        file_changes=[
            WalkthroughFileEntry(
                path="src/endpoint.py",
                change_type=FileChangeType.MODIFIED,
                description=PR_14966_SENTENCE,
            )
        ],
        confidence_score=WalkthroughConfidenceScore(
            score=2,
            label="Needs work",
            reason=PR_14966_SENTENCE,
        ),
    )
    scrubbed = scrub_walkthrough(walkthrough)
    assert scrubbed is not None
    assert scrubbed.summary == defect
    assert scrubbed.file_changes[0].description == ""
    assert scrubbed.confidence_score is not None
    assert scrubbed.confidence_score.score == 2
    assert scrubbed.confidence_score.reason == ""
    assert scrubbed.file_changes[0].path == "src/endpoint.py"


def test_guard_drops_a_claim_wrapped_across_one_newline() -> None:
    wrapped = PR_14966_SENTENCE.replace(" so most of the described", "\nso most of the described")
    assert "\n" in wrapped
    assert strip_description_completeness(wrapped) == ""


def test_guard_keeps_a_defect_after_a_wrapped_claim() -> None:
    defect = "Return an error when the id is empty."
    wrapped = PR_14966_SENTENCE.replace(" so most of the described", "\nso most of the described")
    assert strip_description_completeness(f"{wrapped}\n{defect}") == defect


def test_guard_keeps_list_items_and_fences_beside_a_claim() -> None:
    fence = "```python\nif not item_id:\n    raise ValueError(item_id)\n```"
    text = f"**Findings**\n- Return an error when the id is empty\n- {PR_14966_SENTENCE}\n{fence}"
    expected = f"**Findings**\n- Return an error when the id is empty\n{fence}"
    assert strip_description_completeness(text) == expected


def test_guard_drops_claims_that_name_the_pr_body() -> None:
    claims = [
        "The PR says the prompt templates were updated, but those files are not in this diff.",
        "The PR body lists three test suites that were never pushed.",
        "The pull request says retries are added, and they are missing from the diff.",
    ]
    for claim in claims:
        assert strip_description_completeness(claim) == ""


def test_guard_keeps_a_wrapped_defect_that_only_names_the_pr() -> None:
    defect = (
        "The PR says the handler retries, but `fetch` returns None on the first\n"
        "failure and the retry branch is missing."
    )
    assert strip_description_completeness(defect) == defect


def test_guard_keeps_an_unpunctuated_defect_line_before_a_claim() -> None:
    defect = "Return an error when the id is empty"
    claim = "The PR description lists retries that are not in this diff."
    assert strip_description_completeness(f"{defect}\n{claim}") == defect


def test_guard_drops_a_claim_wrapped_after_a_comma() -> None:
    wrapped = PR_14966_SENTENCE.replace("file, so", "file,\nSo")
    assert "\n" in wrapped
    assert strip_description_completeness(wrapped) == ""
