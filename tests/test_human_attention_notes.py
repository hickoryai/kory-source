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


def test_ordinary_key_issue_stays_when_a_note_shares_its_line() -> None:
    plain = finding("Fix the off-by-one.", severity=Severity.WARNING)
    ordinary = KeyIssue(issue="Fix the off-by-one", path="app/store.py", line=5)
    comments, issues = attention_as_notes(
        [finding(ASK), plain],
        [ordinary, KeyIssue(issue="HUMAN ATTENTION: pick a store", path="app/store.py", line=5)],
    )
    assert issues == [ordinary]
    assert [comment.severity for comment in comments] == [Severity.NITPICK, Severity.WARNING]


def test_more_ways_of_asking_for_a_cap_are_dropped() -> None:
    for text in (
        "HUMAN ATTENTION: Should a cap be added on the reason length?",
        "HUMAN ATTENTION: Which limit should we set for rows?",
        "HUMAN ATTENTION: Decide whether to add a rate-limit to the endpoint.",
        "HUMAN ATTENTION: Consider adding a maximum to the retry loop.",
        "HUMAN ATTENTION: A ceiling must be chosen for uploads.",
        "HUMAN ATTENTION: Please pick a hard per-user cap.",
        "Context.\n**HUMAN ATTENTION:** Add a cap on rows.",
        "HUMAN ATTENTION: Should a cap on retries be added?",
        "HUMAN ATTENTION: A cap on uploads must be chosen.",
    ):
        assert attention_as_notes([finding(text)], [])[0] == [], text


def test_a_sentence_that_does_not_ask_for_a_cap_stays_a_note() -> None:
    for text in (
        "HUMAN ATTENTION: The limit set in config.py differs from the docs. Which is right?",
        "HUMAN ATTENTION: The setting max_rows is read twice. Which read should win?",
        "HUMAN ATTENTION: The author added a limit last week. Keep the new store?",
        "HUMAN ATTENTION: The chosen limit matches the old one. Ship both paths?",
        "HUMAN ATTENTION: Should access to exports be limited to admins?",
        "HUMAN ATTENTION: Should we cherry-pick the cap fix into the release branch?",
        "HUMAN ATTENTION: Should the add-on limit page move to settings?",
        "HUMAN ATTENTION: Add a test for the new max path?",
        "HUMAN ATTENTION: Add a test for max rows?",
        "HUMAN ATTENTION: Add tests for the limit handling.",
        "HUMAN ATTENTION: Should we add tests for the cap?",
        "HUMAN ATTENTION: Should tests for the cap be added?",
    ):
        comments, _ = attention_as_notes([finding(text)], [])
        assert len(comments) == 1, text
        assert comments[0].severity == Severity.NITPICK


def test_a_quoted_phrase_does_not_turn_a_blocker_into_a_note() -> None:
    blocker = finding(
        'The handler skips auth when the header says "HUMAN ATTENTION" and runs as admin.'
    )
    comments, issues = attention_as_notes(
        [blocker], [KeyIssue(issue="Restore the auth check", path="app/store.py", line=5)]
    )
    assert comments == [blocker]
    assert comments[0].severity == Severity.BLOCKER
    assert comments[0].suggestion == "new = 1"
    assert issues == [KeyIssue(issue="Restore the auth check", path="app/store.py", line=5)]
    labelled = finding("Context first.\n**HUMAN ATTENTION:** Ask which store should win.")
    assert attention_as_notes([labelled], [])[0][0].severity == Severity.NITPICK


def test_the_type_of_a_limit_is_a_decision_not_a_cap_request() -> None:
    for text in (
        "HUMAN ATTENTION: Choose the type of the limit column.",
        "HUMAN ATTENTION: Pick the form of the rate-limit response.",
        "HUMAN ATTENTION: Should we set the type of the cap field?",
        "HUMAN ATTENTION: Should the type of the limit column be set?",
    ):
        comments, _ = attention_as_notes([finding(text)], [])
        assert len(comments) == 1, text
        assert comments[0].severity == Severity.NITPICK


def test_kind_of_and_sort_of_still_name_the_cap() -> None:
    for text in (
        "HUMAN ATTENTION: Add some kind of cap on the reason length.",
        "HUMAN ATTENTION: Should some sort of limit be added?",
        "HUMAN ATTENTION: Should we set some type of maximum for rows?",
        "HUMAN ATTENTION: Introduce some form of rate-limit on the endpoint.",
        "HUMAN ATTENTION: Choose which upper bound to use.",
        "HUMAN ATTENTION: Pick what kind of cap the export gets.",
        "HUMAN ATTENTION: Let's add a cap on retries.",
        "HUMAN ATTENTION: Let’s add a cap on retries.",
    ):
        assert attention_as_notes([finding(text)], [])[0] == [], text


def test_the_verb_lets_and_an_existing_cap_keep_the_note() -> None:
    for text in (
        "HUMAN ATTENTION: The helper lets admins set a limit. Keep that path?",
        "HUMAN ATTENTION: Pick which store should keep the existing cap.",
        "HUMAN ATTENTION: Decide which store keeps the cap.",
        "HUMAN ATTENTION: Add a test for the kind of cap the docs describe.",
    ):
        comments, _ = attention_as_notes([finding(text)], [])
        assert len(comments) == 1, text
        assert comments[0].severity == Severity.NITPICK


def test_only_the_label_moves_a_key_issue_out_of_the_summary() -> None:
    quoted = KeyIssue(
        issue='Restore the auth check skipped when the header says "HUMAN ATTENTION"',
        path="app/store.py",
        line=5,
    )
    labelled = KeyIssue(issue="HUMAN ATTENTION: pick a store", path="app/store.py", line=9)
    table = format_key_issues([quoted, labelled])
    assert "Restore the auth check" in table
    assert "pick a store" not in table
    _, issues = attention_as_notes([], [quoted, labelled])
    assert issues == [quoted]
