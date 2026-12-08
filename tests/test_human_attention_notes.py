"""A HUMAN ATTENTION finding is an information note that never blocks."""

from __future__ import annotations

from mira.core.attention import attention_as_notes
from mira.models import KeyIssue, ReviewComment, Severity
from mira.platforms.handlers import _help_message
from mira.providers.formatting import format_comment_body, format_key_issues


def finding(body: str, *, severity: Severity = Severity.BLOCKER, line: int = 5) -> ReviewComment:
    return ReviewComment(
        path="app/store.py",
        line=line,
        end_line=None,
        severity=severity,
        category="bug",
        title="Pick a behavior",
        body=body,
        confidence=0.9,
        suggestion="new = 1",
        agent_prompt="Apply the fix.",
    )


ASK = "HUMAN ATTENTION: Ask which of the two stores should win before editing."
CAP = "HUMAN ATTENTION: Ask the human to choose a maximum reason length before editing."


def test_attention_finding_is_never_a_blocker_or_key_issue() -> None:
    plain = finding("Fix the off-by-one.", line=9)
    comments, issues = attention_as_notes(
        [finding(ASK), plain],
        [
            KeyIssue(issue="Ask which store wins", path="app/store.py", line=5),
            KeyIssue(issue="HUMAN ATTENTION: pick one", path="other.py", line=1),
            KeyIssue(issue="Fix the off-by-one", path="app/store.py", line=9),
        ],
    )
    note = comments[0]
    assert note.severity == Severity.NITPICK
    assert note.suggestion is None
    assert comments[1] is plain
    assert issues == [KeyIssue(issue="Fix the off-by-one", path="app/store.py", line=9)]


def test_attention_finding_prints_as_a_note_that_does_not_block() -> None:
    body = format_comment_body(finding(ASK), bot_name="kory-source")
    first = body.splitlines()[0]
    assert first == "ℹ️ For information, does not block: Ask which of the two stores " + (
        "should win before editing."
    )
    assert "Blocker" not in body
    assert "\U0001f6d1" not in body
    assert "HUMAN ATTENTION" not in body
    table = format_key_issues([KeyIssue(issue=ASK, path="app/store.py", line=5)])
    assert table == ""


def test_no_text_tells_a_person_to_reply_to_the_bot() -> None:
    for comment in (finding(ASK), finding("Fix the off-by-one.", severity=Severity.WARNING)):
        body = format_comment_body(comment, bot_name="kory-source")
        assert "@kory-source" not in body
        assert "reject" not in body.lower()
        assert "reply" not in body.lower()
    assert "reject" not in _help_message("kory-source")


def test_a_person_is_never_asked_to_choose_a_cap_or_limit() -> None:
    for text in (
        CAP,
        "HUMAN ATTENTION: Set the limit on rows before editing.",
        "HUMAN ATTENTION: Add a cap on the reason length.",
        "HUMAN ATTENTION: Should we introduce an upper bound on retries?",
        "HUMAN ATTENTION: Choose how many characters to truncate the reason to.",
        "HUMAN ATTENTION: Should the list be capped?",
    ):
        comments, issues = attention_as_notes(
            [finding(text)], [KeyIssue(issue="pick a cap", path="app/store.py", line=5)]
        )
        assert comments == []
        assert issues == []
    plain = finding("Fix the loop bound so it reaches the last row.")
    assert attention_as_notes([plain], [])[0] == [plain]


def test_a_finding_that_only_mentions_a_limit_stays_a_note() -> None:
    for text in (
        "HUMAN ATTENTION: Should the unused db_max_connections override be removed?",
        "HUMAN ATTENTION: Decide whether the webhook is delivered at most once.",
        "HUMAN ATTENTION: The old limit was removed. Add a test for the new path?",
    ):
        comments, issues = attention_as_notes(
            [finding(text)], [KeyIssue(issue="Remove it", path="app/store.py", line=5)]
        )
        assert len(comments) == 1
        assert comments[0].severity == Severity.NITPICK
        assert comments[0].body == text
        assert issues == []
        body = format_comment_body(comments[0], bot_name="kory-source")
        assert body.startswith("ℹ️ For information, does not block:")


def test_review_prompt_forbids_caps_and_replies() -> None:
    from mira.config import MiraConfig
    from mira.llm.prompts.review import build_review_prompt
    from mira.models import FileChangeType, FileDiff, HunkInfo

    files = [
        FileDiff(
            path="src/app.py",
            change_type=FileChangeType.MODIFIED,
            hunks=[HunkInfo(1, 5, 1, 5, "content")],
            language="python",
            added_lines=1,
            deleted_lines=1,
        )
    ]
    system = build_review_prompt(files, MiraConfig())[0]["content"]
    assert "Never ask a person to choose a cap, a limit" in system
    assert "never tells anyone to reply to Kory Source" in system
