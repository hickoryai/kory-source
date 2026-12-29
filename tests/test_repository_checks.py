import json
from unittest.mock import AsyncMock

import pytest
import yaml

from mira.analysis.severity import classify_severity
from mira.config import FilterConfig
from mira.core.diff_parser import parse_diff
from mira.core.noise_filter import filter_noise
from mira.core.repository_checks import (
    RULE_PACK_PATH,
    RepositoryReviewOutcome,
    RulePack,
    repository_review_pass,
    select_lenses,
)
from mira.models import PRInfo, Severity

PACK = {
    "category": "sample-check",
    "checks": [{"id": "reuse", "title": "Reuse", "prompt": "Never flag trivial boilerplate."}],
    "lenses": [
        {"id": "scope", "title": "Scope", "focus": "Check allowed roles."},
        {"id": "ops", "title": "Operations", "focus": "Check retries."},
    ],
    "trigger": {
        "changed_files": ["golden.json"],
        "code_files": ["access.py"],
        "python_symbols": {"policy.py": ["RULE"]},
        "added_extensions": [".py"],
        "excluded_directories": ["tests"],
        "excluded_filename_pattern": "^test_.*",
        "added_patterns": [r"\bassign_role\("],
        "extra_path_pattern": "^scripts/",
        "lenses": ["scope"],
        "extra_lenses": ["ops"],
    },
}


def diff(path, body):
    return parse_diff(f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n{body}").files


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "body", "expected"),
    [
        ("policy.py", "@@ -1,2 +1 @@\n-RULE = 0\n other = 2\n", ["scope"]),
        ("policy.py", "@@ -2 +2 @@\n-other = 2\n+other = 3\n", []),
        ("access.py", "@@ -1 +1 @@\n-# change\n+# comment\n", []),
        ("golden.json", "@@ -1 +1 @@\n-old\n+new\n", ["scope"]),
        ("scripts/grant.py", "@@ -1 +1,2 @@\n x = 1\n+assign_role(person)\n", ["scope", "ops"]),
        ("scripts/tests/grant.py", "@@ -1 +1 @@\n-pass\n+assign_role(person)\n", []),
        ("app/grant.py", "@@ -1 +1 @@\n-assign_role(person)\n+pass\n", []),
    ],
)
async def test_lens_selection(path, body, expected):
    reader = AsyncMock(return_value="RULE = 0\nother = 2\n")
    selected = await select_lenses(RulePack.model_validate(PACK), diff(path, body), reader)
    assert [lens.id for lens in selected] == expected
    if path == "policy.py" and expected:
        reader.assert_awaited_once_with(False, "policy.py")


def finding(rule, severity, line, body):
    return {
        "path": "access.py",
        "line": line,
        "category": rule,
        "title": body,
        "body": body,
        "confidence": 0.6,
        "severity": severity,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("fired", [True, False])
async def test_review_prompt_and_advisory_severity(fired):
    provider = AsyncMock()
    provider.get_default_branch_file.return_value = yaml.safe_dump(PACK)
    provider.get_repo_tree.return_value = ["access.py"]
    llm = AsyncMock()
    llm.complete_agentic.return_value = {
        "tool_calls": [
            {
                "function": {
                    "name": "submit_review",
                    "arguments": json.dumps(
                        {
                            "comments": [
                                finding(
                                    "reuse",
                                    "blocker",
                                    1,
                                    "The equivalent helper is already present.",
                                ),
                                finding("scope", "blocker", 2, "This permits insecure access."),
                                finding("scope", "minor", 3, "A documented exception is missing."),
                            ]
                        }
                    ),
                }
            }
        ]
    }
    info = PRInfo(
        "title",
        "",
        "default",
        "untrusted-branch",
        "https://example.test/1",
        1,
        "org",
        "repo",
        "head",
    )
    files = diff("access.py", "@@ -1 +1,3 @@\n-pass\n+one()\n+two()\n+three()\n")
    findings, rules = await repository_review_pass(
        llm, provider, info, files, files if fired else [], "base", "description"
    )
    provider.get_default_branch_file.assert_awaited_once_with(info, RULE_PACK_PATH)
    prompt = llm.complete_agentic.await_args.args[0][0]["content"]
    assert "Never flag trivial boilerplate." in prompt
    assert ("Check allowed roles." in prompt) == fired
    assert "Check retries." not in prompt
    assert len(rules) == 1 + fired

    expected = (
        [Severity.WARNING, Severity.WARNING, Severity.SUGGESTION] if fired else [Severity.WARNING]
    )
    assert [comment.severity for comment in findings] == expected
    assert findings[0].confidence == 0.85
    assert all(comment.category == "sample-check" for comment in findings)
    for comment in findings:
        assert classify_severity(comment) is comment
    assert filter_noise(findings, FilterConfig(max_comments=1), review_round=3) == findings
    if fired:
        assert "authz lens: blocker" in findings[1].body
        assert "authz lens: minor" in findings[2].body


@pytest.mark.asyncio
async def test_bad_pack_logs_once_and_skips_pass(caplog):
    provider = AsyncMock()
    provider.get_default_branch_file.return_value = "invalid: rules"
    llm = AsyncMock()
    info = PRInfo(
        "title", "", "default", "head", "https://example.test/1", 1, "org", "repo", head_sha="head"
    )
    assert await repository_review_pass(llm, provider, info, [], [], "", "") == ([], [])
    llm.complete_agentic.assert_not_called()
    assert len(caplog.records) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("required", [False, True])
async def test_invalid_pack_retains_its_required_check_declaration(required):
    pack = {
        **PACK,
        "human_decision_checks": ["reuse"] if required else [],
        "trigger": {**PACK["trigger"], "lenses": ["missing"]},
    }
    provider = AsyncMock()
    provider.get_default_branch_file.return_value = yaml.safe_dump(pack)
    info = PRInfo(
        "title", "", "default", "head", "https://example.test/1", 1, "org", "repo", head_sha="head"
    )
    files = diff("access.py", "@@ -1 +1 @@\n-pass\n+one()\n")
    llm = AsyncMock()
    outcome = RepositoryReviewOutcome()

    assert await repository_review_pass(
        llm, provider, info, files, files, "", "", outcome=outcome
    ) == ([], [])
    assert outcome.required_check_incomplete is required
    llm.complete_agentic.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("on", [False, True])
@pytest.mark.parametrize("operator", [False, True])
async def test_only_the_operator_or_the_switch_requires_a_persons_decision(
    monkeypatch, on, operator
):
    if on:
        monkeypatch.setenv("KORY_SOURCE_DECISION_CHECKS", "on")
    pack = {**PACK, "human_decision_checks": ["reuse"] if operator else []}
    provider = AsyncMock()
    provider.get_default_branch_file.return_value = yaml.safe_dump(pack)
    rows = [
        {
            "path": "access.py",
            "line": line,
            "severity": "warning" if rule == "reuse" else "blocker",
            "category": rule,
            "title": rule,
            "body": "Who may do this?",
            "confidence": 0.9,
            "decision_required": True,
        }
        for line, rule in ((1, "reuse"), (2, "scope"))
    ]
    llm = AsyncMock()
    llm.complete_agentic.return_value = {
        "choices": [{"message": {"role": "assistant", "content": json.dumps({"comments": rows})}}]
    }
    llm.complete_with_tools.return_value = json.dumps({"comments": rows})
    info = PRInfo(
        "title", "", "default", "head", "https://example.test/1", 1, "org", "repo", head_sha="head"
    )
    files = diff("access.py", "@@ -1 +1,2 @@\n-pass\n+one()\n+two()\n")
    findings, _ = await repository_review_pass(llm, provider, info, files, files, "base", "")
    assert [f.decision_required for f in findings] == [on or operator, on]
    # Without it, the severity a model gave stops nothing either.
    assert [f.severity.name == "BLOCKER" for f in findings] == [on or operator, on]
