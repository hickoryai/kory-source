"""Scoped equivalence between dashboard rules and merged Git rules."""

from __future__ import annotations

from mira.registry.repo_rules import inventory as inv
from mira.registry.repo_rules import resolve as r
from mira.registry.repo_rules.resolve import Budget, TreeEntry


def ruleset(texts: dict[str, str]) -> r.RuleSet:
    tree = {p: TreeEntry(str(i)) for i, p in enumerate(sorted(texts))}
    read = dict(texts)
    return r.build("rev", tree, read)


def status(content: str, texts: dict[str, str], budget: Budget | None = None, title: str = "T"):
    rule = inv.DashboardRule("repo", 1, title, content)
    (match,) = inv.check([rule], ruleset(texts), budget or Budget()).matches
    return match


def test_equal_sentences_with_different_markup_and_case_are_verified():
    m = status(
        "Never leave print statements. Use the logger.",
        {"AGENTS.md": "## Logging\n\n- **Never** leave `print` statements.\n- use the LOGGER\n"},
    )
    assert m.status == inv.VERIFIED
    assert [(loc.path, loc.line, loc.section) for loc in m.locations] == [
        ("AGENTS.md", 3, "Logging"),
        ("AGENTS.md", 4, "Logging"),
    ]


def test_containment_is_not_equivalence():
    m = status("Use print statements.", {"AGENTS.md": "- Do not use print statements.\n"})
    assert m.status == inv.MISSING
    assert m.missing == ["use print statements"]


def test_partial_coverage_lists_the_missing_sentences():
    m = status(
        "Every change needs a test. Tests run offline.",
        {"AGENTS.md": "- Every change needs a test.\n"},
    )
    assert m.status == inv.PARTIAL and m.missing == ["tests run offline"]


def test_nested_scope_is_a_scope_mismatch():
    m = status(
        "Validate every request body.",
        {"AGENTS.md": "- Other.\n", "api/AGENTS.md": "- Validate every request body.\n"},
    )
    assert m.status == inv.SCOPE_MISMATCH
    assert m.locations[0].path == "api/AGENTS.md" and m.locations[0].scopes == ("api",)


def test_whole_repository_rules_pulled_in_by_an_instruction_link_count():
    m = status(
        "Write every decision down.",
        {
            "AGENTS.md": "- Full rule: [registry](docs/registry.md).\n",
            "docs/registry.md": "# Registry\n\nWrite every decision down.\n",
        },
    )
    assert m.status == inv.VERIFIED and m.locations[0].path == "docs/registry.md"


def test_an_illustrative_link_does_not_count():
    m = status(
        "Write every decision down.",
        {
            "AGENTS.md": "- See the [registry](docs/registry.md).\n",
            "docs/registry.md": "# Registry\n\nWrite every decision down.\n",
        },
    )
    assert m.status == inv.MISSING


def test_text_past_the_rule_budget_is_not_shown_so_does_not_count():
    texts = {"AGENTS.md": "- " + "padding " * 200 + "\n\n- Keep functions small.\n"}
    m = status("Keep functions small.", texts, Budget(rule_files=600, linked_documents=0))
    assert m.status == inv.BEYOND_BUDGET
    assert status("Keep functions small.", texts).status == inv.VERIFIED


def test_a_title_only_rule_is_matched_on_its_title():
    m = status("", {"AGENTS.md": "- Keep functions small.\n"}, title="Keep functions small")
    assert m.status == inv.VERIFIED


def test_report_round_trips_and_counts_unmatched():
    rs = ruleset({"AGENTS.md": "- A rule.\n"})
    report = inv.check(
        [inv.DashboardRule("global", 1, "A", "A rule."), inv.DashboardRule("repo", 2, "B", "B.")],
        rs,
        Budget(),
    )
    data = report.to_json()
    assert data["parity"] is False and data["unmatched"] == 1
    back = inv.from_json(data)
    assert back is not None and back.to_json() == data


def test_a_rule_split_between_the_root_and_a_folder_is_partial():
    texts = {
        "AGENTS.md": "- Every change needs a test.\n",
        "api/AGENTS.md": "- Validate every request body.\n",
    }
    m = status("Every change needs a test. Validate every request body.", texts)
    assert m.status == inv.PARTIAL
    assert [loc.path for loc in m.locations] == ["AGENTS.md"]
    assert m.missing == ["validate every request body"]
    only_nested = status("Validate every request body.", texts)
    assert only_nested.status == inv.SCOPE_MISMATCH
