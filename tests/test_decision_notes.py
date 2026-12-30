"""Plain-language decision notes in the Decisions section."""

from __future__ import annotations

import json
import re
import shutil
from pathlib import Path
from typing import Any

import pytest

from mira.registry import review_decisions
from mira.registry.review_decisions import (
    _add_sources,
    _load_package,
    _run_node,
    format_decisions,
    render_stdout,
    split_cli,
)
from tests.screening_steps import ACCESS_RULE, LARGE, PROHIBITION, SMALL

BREAK = "  \n"
CARRY_ON = "Next: go on with the work."
GO_ON = "Next: write it as an assumption in the pull request description and go on."
LINK = "https://tracker.example.test/ENG-12#comment-3"
PR_LINK = "https://git.example.test/acme/app/pull/7"
VERDICTS = (
    "contradicted-without-approval",
    "extrapolated-without-approval",
    "changed-with-approval",
    "implicitly-superseded",
)


def review(rows: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "mode": "review",
        "repo": "acme/app",
        "base": "a" * 40,
        "head": "b" * 40,
        "registry": "ok",
        "decision_changes": True,
        "summary": "Decision changes",
        "rows": rows,
    }


def conflict(**extra: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "decision_id": "reg_5539fa6e27f5",
        "verdict": "contradicted-without-approval",
        "relation": "narrows",
        "behavior": "Editors can no longer change apps that were made from a chat.",
        "earlier": {
            "person": "Ada Example",
            "date": "2026-11-24",
            "source": "Linear",
            "quote": "engineers can edit every app",
            "url": LINK,
        },
        "chosen_by": {"kind": "agent", "model": "Grok 4.7"},
        "human_clause": "engineers can edit every app",
        "pr_clause": "does not grant engineers edit on chat-made apps",
        "approval": "none",
        "screening": LARGE,
    }
    row.update(extra)
    return row


def addition(**extra: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "decision_id": "",
        "verdict": "extrapolates",
        "relation": "extrapolates",
        "behavior": "A failed save is reported once and the push goes ahead.",
        "chosen_by": {"kind": "agent", "model": "Grok 4.7"},
        "closest_request": {
            "person": "Ada Example",
            "date": "2026-12-01",
            "source": "a coding session",
            "quote": "never stop a push for this",
            "url": PR_LINK,
        },
        "pr_clause": "A failed write is the same. Say so in one line and continue.",
        "approval": "none",
    }
    row.update(extra)
    return row


def section(rows: list[dict[str, Any]]) -> str:
    return format_decisions(review(rows))[0]


def test_conflict_note_shape() -> None:
    assert section([conflict()]) == (
        "## Decisions\n\n"
        "ℹ️ Decision note (for information, does not block)" + BREAK + "What this PR "
        "changes: Editors can no longer change apps that were made from a chat."
        + BREAK
        + "Earlier "
        'decision: Ada Example, November 24, 2026, in Linear: "engineers can edit every app" '
        f"({LINK})"
        + BREAK
        + "Who chose this PR's version: the coding agent (Grok 4.7), not a person"
        + BREAK
        + CARRY_ON
    )


def test_conflict_note_names_the_person_who_chose_this_version() -> None:
    chosen = {"kind": "person", "person": "Bo Example", "date": "2026-12-02", "url": PR_LINK}
    text = section([conflict(chosen_by=chosen)])
    chooser = f"Who chose this PR's version: Bo Example, December 2, 2026 ({PR_LINK})"
    assert text.endswith(chooser + BREAK + CARRY_ON)


def test_new_behavior_note_shape() -> None:
    assert section([addition()]) == (
        "## Decisions\n\n"
        "ℹ️ New behavior nobody asked for (for information, does not block)"
        + BREAK
        + "What this PR adds: "
        "A failed save is reported once and the push goes ahead." + BREAK + "Chosen by: the coding "
        "agent (Grok 4.7)" + BREAK + "Closest thing a person asked for: Ada Example, December 1, "
        f'2026, a coding session: "never stop a push for this" ({PR_LINK})' + BREAK + GO_ON
    )


def test_new_behavior_note_omits_the_closest_line_when_none() -> None:
    row = addition()
    del row["closest_request"]
    text = section([row])
    assert "Closest thing" not in text
    assert text.endswith("Chosen by: the coding agent (Grok 4.7)" + BREAK + GO_ON)


def test_closest_line_is_left_out_when_every_field_is_blank() -> None:
    blank = {"person": "", "date": "", "source": "", "quote": "", "url": ""}
    text = section([addition(closest_request=blank)])
    assert "Closest thing" not in text
    assert "someone (name not recorded)" not in text
    text = section([addition(closest_request={**blank, "quote": "keep it quiet"})])
    assert 'Closest thing a person asked for: someone (name not recorded): "keep it quiet"' in text


def test_a_conflict_row_with_no_facts_adds_no_extra_earlier_line() -> None:
    empty = {"earlier": {}, "human_clause": "", "source_url": ""}
    for rows in ([conflict(), conflict(**empty)], [conflict(**empty), conflict()]):
        text = section(rows)
        assert text.count("Earlier decision:") == 1
        assert "someone (name not recorded)" not in text
    text = section([conflict(**empty)])
    assert text.count("Earlier decision: someone (name not recorded)") == 1


def test_notes_show_no_ids_verdicts_or_approval_wording() -> None:
    rows = [
        conflict(
            behavior="reg_382fa19a37cb is now implicitly-superseded: apps lock for editors.",
            earlier={
                "person": "Ada Example",
                "date": "2026-11-24",
                "quote": "keep reg_5539fa6e27f5 open",
                "url": "https://registry.example.test/objects/reg_5539fa6e27f5",
            },
        ),
        addition(behavior="Pushes go ahead (extrapolated-without-approval)."),
        addition(verdict="extrapolated-without-approval", behavior="Saves retry once."),
    ]
    text = section(rows)
    assert "reg_" not in text
    assert not any(verdict in text for verdict in VERDICTS)
    assert "approv" not in text.lower()
    assert "registry.example.test" not in text
    assert "is now : apps lock for editors." in text
    assert "Pushes go ahead ()." in text


def test_only_a_note_that_stops_the_merge_says_so_and_none_asks_for_a_reply() -> None:
    rows = [conflict(screening=ACCESS_RULE), conflict(behavior="B.", screening=LARGE), addition()]
    text = section(rows).lower()
    assert text.count("blocks the merge until settled") == 1
    assert text.count("does not block") == 2 and text.count("block") == 3
    for phrase in ("must", "reply", "@", "reject", "ask", "kory source"):
        assert phrase not in text.replace("asked for", "")


@pytest.mark.parametrize(
    "row",
    [
        addition(requested=True),
        addition(approval="human"),
        {
            "decision_id": "reg_5539fa6e27f5",
            "verdict": "changed-with-approval",
            "behavior": "Editors lose access to chat-made apps.",
            "approval": "human",
            "approver": "Ada Example",
            "source_url": LINK,
        },
        {"decision_id": "reg_old", "verdict": "implicitly-superseded"},
    ],
    ids=["asked-for", "a-person-said-yes", "changed-by-a-person", "history"],
)
def test_what_a_person_asked_for_is_not_flagged(row: dict[str, Any]) -> None:
    assert section([row]) == "## Decisions\n\nNo decision changes."


def test_pasted_rule_text_is_never_the_change() -> None:
    row = addition(behavior="")
    text = section([row])
    assert "New behavior nobody asked for (for information, does not block)" in text
    assert "What this PR adds: The review did not describe this change in plain words." in text
    assert "A failed write is the same" not in text
    text = section([conflict(behavior="")])
    assert "What this PR changes: The review did not describe this change in plain words." in text
    assert "does not grant engineers" not in text


def pr_15016_rows() -> list[dict[str, Any]]:
    """The shape of PR 15016: many pasted skill clauses for one behavior change."""
    clauses = [
        "Do not ask a person. Do not offer keep, supersede, or defer.",
        "A failed write is the same. Say so in one line and continue.",
        "unresolved: true prints the two clauses and allows the command.",
        "A conflict is a record. It does not stop the push.",
    ]
    behavior = "A decision conflict is noted and the push goes ahead without asking anyone."
    rows = [
        addition(behavior=behavior, pr_clause=clause, requested=False, closest_request=None)
        for clause in clauses
    ]
    rows += [addition(behavior=f"  {behavior.upper()} ", pr_clause="again")]
    rows += [addition(behavior="", pr_clause=clause) for clause in clauses]
    rows += [addition(behavior="The bot no longer asks people to pick.", requested=True)]
    return rows


def test_one_note_per_behavior_change() -> None:
    text = section(pr_15016_rows())
    # One note for the described change, one for the undescribed pasted clauses.
    assert text.count("New behavior nobody asked for") == 2
    assert "What this PR adds: A decision conflict is noted" in text
    assert text.count("What this PR adds: The review did not describe this change") == 1
    assert "Closest thing a person asked for: Ada Example" in text
    assert "Do not ask a person" not in text
    assert "asks people to pick" not in text


def test_same_behavior_against_two_earlier_decisions_is_one_note() -> None:
    second = {"person": "Bo Example", "date": "2026-10-01", "source": "GitHub", "url": PR_LINK}
    text = section(
        [conflict(), conflict(earlier=second), addition(behavior=conflict()["behavior"])]
    )
    assert text.count("Decision note") == 1
    assert "New behavior" not in text
    assert text.count("Earlier decision:") == 2
    quote = '"engineers can edit every app"'
    assert f"Earlier decision: Bo Example, October 1, 2026, in GitHub: {quote} ({PR_LINK})" in text


def test_missing_names_and_legacy_rows_still_read_plainly() -> None:
    row = {
        "decision_id": "reg_human",
        "verdict": "contradicted-without-approval",
        "author_kind": "agent",
        "human_clause": "keep the old rule",
        "source_url": LINK,
        "screening": LARGE,
    }
    text = section([row])
    assert f'Earlier decision: someone (name not recorded): "keep the old rule" ({LINK})' in text
    assert "Who chose this PR's version: the coding agent, not a person" in text


def test_no_limit_on_notes_or_text() -> None:
    long = "Editors " + "really " * 400 + "lose access."
    rows = [conflict(behavior=f"Change {index}.") for index in range(250)]
    rows.append(addition(behavior=long))
    text = section(rows)
    assert text.count("Decision note") == 250
    assert long in text


class _Registry:
    def __init__(self, records: dict[str, Any]) -> None:
        self.records = records

    def get_visible(self, object_id: str, _access: Any) -> Any:
        if object_id not in self.records:
            raise LookupError(object_id)
        return self.records[object_id]


def test_registry_fills_the_earlier_decision() -> None:
    record = {
        "author_kind": "human",
        "author": "Ada Example",
        "source_created_at": 1795996800.0,
        "created_at": 1796000000.0,
        "source_system": "linear",
        "source_url": LINK,
    }
    agent = {"author_kind": "agent", "author": "a bot", "created_at": 0, "source_system": "x"}
    rows = [
        {"decision_id": "reg_a", "verdict": "contradicted-without-approval", "human_clause": "q"},
        {
            "decision_id": "reg_a",
            "verdict": "contradicted-without-approval",
            "earlier": {"person": "Guessed Name", "quote": "the seat's quote"},
        },
        {"decision_id": "reg_b", "verdict": "contradicted-without-approval"},
        {"decision_id": "reg_missing", "verdict": "contradicted-without-approval"},
        "not a row",
    ]
    for row in rows[:4]:
        row["screening"] = LARGE
    payload = review(rows)
    _add_sources(payload, _Registry({"reg_a": record, "reg_b": agent, "reg_missing": None}))
    assert rows[0]["earlier"] == {
        "person": "Ada Example",
        "date": 1795996800.0,
        "source": "Linear",
        "url": LINK,
    }
    assert rows[1]["earlier"]["person"] == "Ada Example"
    assert rows[1]["earlier"]["quote"] == "the seat's quote"
    assert rows[2]["earlier"] == {"person": "the coding agent, not a person"}
    assert "earlier" not in rows[3]
    text = format_decisions(payload)[0]
    assert f'Ada Example, November 30, 2026, in Linear: "q" ({LINK})' in text
    assert "reg_" not in text


def test_agent_record_never_prints_a_guessed_person() -> None:
    agent = {
        "author_kind": "agent",
        "author": "kory-code",
        "created_at": 1795996800.0,
        "source_system": "session_history",
        "source_url": LINK,
    }
    rows = [
        {
            "decision_id": "reg_agent",
            "verdict": "contradicted-without-approval",
            "behavior": "Editors lose access to every app.",
            "earlier": {"person": "Guessed Name", "quote": "keep the old rule"},
            "screening": LARGE,
        }
    ]
    payload = review(rows)
    _add_sources(payload, _Registry({"reg_agent": agent}))
    text = format_decisions(payload)[0]
    assert "Guessed Name" not in text
    assert "kory-code" not in text
    earlier = "the coding agent, not a person, November 30, 2026, in Kory Code"
    assert f'Earlier decision: {earlier}: "keep the old rule" ({LINK})' in text


def _node_stdout(payload: dict[str, Any]) -> str:
    node = shutil.which("node")
    if node is None:
        pytest.fail("node is required for the decisions summary parity test")
    return _run_node(node, _load_package()[2], payload)


# Steps that are missing or not valid never stop a merge.
BAD_STEPS: tuple[Any, ...] = (
    None,
    "yes",
    {},
    {**ACCESS_RULE, "both_hold": "false"},
    {**ACCESS_RULE, "same_subject": 1},
    {**ACCESS_RULE, "protected": "everything"},
    {**PROHIBITION, "prohibits_exact_action": "true"},
)


@pytest.mark.parametrize("steps", BAD_STEPS)
def test_a_row_without_valid_steps_never_blocks(steps: Any) -> None:
    printed, findings = format_decisions(review([conflict(screening=steps)]))
    assert "blocks the merge" not in printed and findings == ""


@pytest.mark.parametrize("steps", BAD_STEPS[:5])
def test_a_conflict_nobody_screened_is_one_line(steps: Any, monkeypatch) -> None:
    alone = review([conflict(screening=steps)])
    mixed = review([conflict(screening=steps), conflict(behavior="B."), addition()])
    small = review([conflict(screening=steps), conflict(behavior="B.", screening=SMALL)])
    line = "A possible conflict with a past decision was not screened, so it is not shown."
    text = format_decisions(small)[0]
    assert text == f"## Decisions\n\nSmaller decision changes were screened out.\n\n{line}"
    assert format_decisions(alone)[0] == f"## Decisions\n\n{line}"
    text = format_decisions(mixed)[0]
    assert text.count("Decision note") == 1 and text.endswith("\n\n" + line)
    if node := shutil.which("node"):
        script = _load_package()[2]
        for payload in (alone, mixed, small):
            assert _run_node(node, script, payload) == render_stdout(payload)
    monkeypatch.setenv("KORY_SOURCE_DECISION_CHECKS", "on")
    assert "blocks the merge until settled" in format_decisions(alone)[0]


def parity_payloads() -> list[dict[str, Any]]:
    numeric = conflict(earlier={"person": "Ada Example", "date": 1795996800.0, "url": LINK})
    odd_dates = [
        conflict(behavior="A.", earlier={"date": "2026-13-40"}),
        conflict(behavior="B.", earlier={"date": "last week"}),
        conflict(behavior="C.", earlier={"date": -5}),
        conflict(behavior="D.", earlier={"date": True}),
        conflict(behavior="E.", earlier={"date": "2026-12-08T10:56:13Z"}),
    ]
    return [
        review([conflict()]),
        review([addition()]),
        review([conflict(), addition()]),
        review(pr_15016_rows()),
        review([numeric]),
        review(odd_dates),
        review([conflict(chosen_by={"kind": "person", "person": "Bo", "date": "2026-12-02"})]),
        review([conflict(chosen_by={}, author_kind="human"), addition(chosen_by="agent")]),
        review([addition(chosen_by={"kind": "robot"})]),
        review([conflict(behavior="Ünïcode\r\nbehavior  with\ttabs reg_1 implicitly-superseded")]),
        review(
            [
                conflict(
                    chosen_by={"kind": "agent"},
                    earlier={
                        "person": "Ada Example dec_test",
                        "date": "2026-02-30",
                        "url": "javascript:invalid",
                    },
                ),
                conflict(chosen_by={"kind": "agent", "model": "Example Model"}),
            ]
        ),
        review([conflict(behavior=""), conflict(behavior="", earlier={"quote": "other"})]),
        review([addition(requested=True), addition(approval="human")]),
        review([None, 3, "row", [], addition(closest_request={})]),
        review(
            [
                addition(closest_request={"person": "", "date": "", "quote": "", "url": ""}),
                addition(behavior="Q.", closest_request={"quote": "only a quote"}),
                conflict(earlier={}, human_clause="", source_url=""),
                conflict(),
                conflict(behavior="Z.", earlier={}, human_clause="", source_url=""),
            ]
        ),
        *(
            review([conflict(screening=steps), addition(screening=ACCESS_RULE)])
            for steps in (ACCESS_RULE, PROHIBITION, LARGE, SMALL, *BAD_STEPS)
        ),
        # The row that stops the merge gives a merged note its place.
        review(
            [
                conflict(file_anchor="app/a.py:1", screening=SMALL),
                conflict(file_anchor="app/b.py:2", screening=ACCESS_RULE),
            ]
        ),
        # The owner let these through. That never covers a protected rule.
        *(
            review([conflict(screening=steps, passed=True), addition(passed=True)])
            for steps in (ACCESS_RULE, PROHIBITION, LARGE)
        ),
        review([conflict(passed=True), addition(behavior=conflict()["behavior"])]),
        review([]),
        {"mode": "review", "registry": "unreachable", "rows": []},
    ]


@pytest.mark.parametrize("switch", ["", "on", "off"])
@pytest.mark.parametrize("payload", parity_payloads())
def test_printer_matches_packaged_node(
    payload: dict[str, Any], switch: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KORY_SOURCE_DECISION_CHECKS", switch)
    stdout = _node_stdout(payload)
    assert stdout == render_stdout(payload)
    assert split_cli(stdout) == format_decisions(payload)


def test_dates_are_calendar_dates() -> None:
    text = section(parity_payloads()[5]["rows"])
    assert re.search(r"\bDecember 8, 2026\b", text)
    assert "2026-13-40" in text
    assert "last week" in text


def test_review_prompt_keeps_decision_mechanics_out_of_human_attention() -> None:
    from mira.config import MiraConfig
    from mira.llm.prompts.review import build_review_prompt
    from mira.llm.tool_schemas import SUBMIT_REVIEW_TOOL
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
    assert "Never use `HUMAN ATTENTION:` about how the reviewer itself sorts or prints" in system
    schema = json.dumps(SUBMIT_REVIEW_TOOL)
    assert "Never use it about how the reviewer sorts or" in schema
    # A model has no way to stop a merge for a missing decision.
    assert "decision_required" not in schema + system


@pytest.mark.parametrize("node", [False, True], ids=["python", "node"])
def test_only_a_change_that_stops_the_merge_prints_as_a_blocker(node: bool) -> None:
    stops = conflict(file_anchor="app/edit.py", screening=ACCESS_RULE)
    payload = review([stops, conflict(behavior="B.", screening=LARGE), addition(), addition()])
    if node and not shutil.which("node"):
        pytest.skip("needs node")
    out = _run_node("node", _load_package()[2], payload) if node else render_stdout(payload)
    printed, findings = split_cli(out)
    assert printed.count("does not block") == 2 and "🛑" not in printed
    assert findings.count("🛑") == 1 and "New behavior" not in findings
    assert findings.startswith(
        "🛑 Blocker — must fix before merge\napp/edit.py\n"
        "This change departs from an earlier decision\n\n"
    )
    assert "Ada Example" in findings
    assert "dec_" not in out and "reg_" not in out


@pytest.mark.parametrize("extra", [{"requested": True}, {"approval": "human"}])
def test_a_change_a_person_asked_for_prints_no_blocker(extra: dict[str, Any]) -> None:
    printed = format_decisions(review([addition(**extra)]))
    assert printed == ("## Decisions\n\nNo decision changes.", "")


@pytest.mark.parametrize(
    ("steps", "shown"),
    [
        (LARGE, True),
        (PROHIBITION, True),
        (ACCESS_RULE, True),
        (SMALL, False),
        ({**ACCESS_RULE, "same_subject": False}, False),
        ({**LARGE, "standing_rule": False}, False),
        ({**LARGE, "both_hold": True}, False),
    ],
)
def test_only_a_real_and_large_conflict_prints(steps, shown) -> None:
    row = conflict(screening=steps)
    text = section([row])
    assert ("Decision note" in text) is shown
    assert ("Smaller ones were screened out." in text) is not shown
    if node := shutil.which("node"):
        script = _load_package()[2]
        assert _run_node(node, script, review([row])) == render_stdout(review([row]))


@pytest.mark.parametrize(("value", "blocks"), [(None, True), ("", True), ("off", False)])
def test_new_behavior_blocks_unless_the_switch_is_off(monkeypatch, value, blocks) -> None:
    if value is None:
        monkeypatch.delenv("KORY_SOURCE_DECISION_CHECKS")
    else:
        monkeypatch.setenv("KORY_SOURCE_DECISION_CHECKS", value)
    payload = review([addition()])
    assert ("🛑" in render_stdout(payload)) is blocks
    if shutil.which("node"):
        assert ("🛑" in _node_stdout(payload)) is blocks


@pytest.mark.parametrize("passed", [True, False])
def test_a_settled_conflict_hides_no_new_behavior_that_blocks(monkeypatch, passed) -> None:
    monkeypatch.delenv("KORY_SOURCE_DECISION_CHECKS")
    same = {"behavior": "Backups go after one day."}
    old = conflict(file_anchor="app/old.py", passed=passed, **same)
    payload = review([old, addition(file_anchor="app/new.py", **same)])
    printed = [render_stdout(payload)]
    if shutil.which("node"):
        printed.append(_node_stdout(payload))
    place = "app/new.py" if passed else "app/old.py"
    for text in printed:
        assert text.count("\u2139") == 1 and text.count("🛑") == 1 and f"\n{place}\n" in text
    [found] = review_decisions.required_comments(payload)
    assert ("New behavior" in found.title) is passed


@pytest.mark.parametrize("switch", ["on", "off"])
@pytest.mark.parametrize("steps", [ACCESS_RULE, PROHIBITION])
def test_a_small_change_that_breaks_a_protected_rule_or_a_prohibition_blocks(
    monkeypatch, steps, switch
) -> None:
    monkeypatch.setenv("KORY_SOURCE_DECISION_CHECKS", switch)
    payload = review([conflict(screening={**steps, "stakes": []})])
    assert "🛑" in render_stdout(payload)
    if shutil.which("node"):
        assert "🛑" in _node_stdout(payload)


def test_missing_screening_hides_only_a_contradiction_when_the_checks_are_off(monkeypatch) -> None:
    monkeypatch.setenv("KORY_SOURCE_DECISION_CHECKS", "off")
    assert "screening" not in addition()
    assert "New behavior nobody asked for" in section([addition()])
    line = "A possible conflict with a past decision was not screened, so it is not shown."
    assert section([conflict(screening=None)]) == f"## Decisions\n\n{line}"
    root = Path(__file__).resolve().parents[1] / ".claude" / "skills"
    text = (root / "review-pr/references/decisions.md").read_text(encoding="utf-8")
    assert "A `contradicted-without-approval` row with missing or incomplete `screening`" in text


@pytest.mark.parametrize(
    "path",
    [
        "investigate/SKILL.md",
        "investigate/references/review-verdicts.md",
        "review-pr/references/decisions.md",
    ],
)
def test_the_skills_keep_a_contradiction_that_an_ask_does_not_resolve(path) -> None:
    root = Path(__file__).resolve().parents[1] / ".claude" / "skills"
    text = (root / path).read_text(encoding="utf-8")
    assert "only when the evidence shows that the ask came after the decision" in text
    assert "whose order cannot be shown, resolves nothing" in text
    assert "only when it shows that a person ruled on the earlier decision or its rule" in text
    assert "A ticket or a record that only repeats the request is still an ask." in text
    assert "`extrapolates` or `contradicted-without-approval` for that person's ask" not in text
